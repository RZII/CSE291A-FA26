"""Summarize audited development artifacts without model execution or regrading."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import fmean


def read(path):
    return json.loads(path.read_text())


def rows(path):
    with path.open() as stream:
        return [json.loads(line) for line in stream]


def collect(root):
    state = read(root / "matrix-state.json")["jobs"]
    for job in state.values():
        if job["state"] != "completed":
            continue
        attempt = root / job["attempt"]
        summary = read(attempt / "summary.json")
        if not summary["audit"]["valid"]:
            raise ValueError(f"invalid saved audit: {attempt}")
        yield attempt, summary


def summarize(runs, growth_fallback):
    times, counts, changes, windows, gate = (Counter() for _ in range(5))
    short, cache, memory_peaks, gate_peaks, quality = [], Counter(), [], [], []
    for attempt, s in runs:
        task_events = rows(attempt / "task_events.jsonl")
        requests = s["request_rows"]
        previous = s["run"]["k"]
        near = s["throughput"]["makespan_s"]
        last = 0.0
        if s["run"]["group"] == "agentgate":
            decisions = rows(attempt / "scheduler.jsonl")
            for row in s["timeline"]:
                if row["event"] not in {"request_feedback", "context_overflow_signal"}:
                    continue
                recent = row.get("k_current")
                if row.get("feedback_window_valid") is not None:
                    windows[row.get("decision_reason") or "missing"] += 1
                if recent is None or recent == previous:
                    continue
                offset = min(near, max(last, row["elapsed_s"]))
                times[previous] += offset - last
                last, previous = offset, recent
                changes[row["decision_reason"]] += 1
            changes["changes_with_zero_long_samples"] += sum(
                row.get("policy_k_current") != row.get("policy_k_previous")
                and (row.get("policy_feedback_window") or {}).get("valid_long_samples") == 0
                for row in decisions
            )
        times[previous] += near - last
        counts.update(r["k_current"] for r in requests if r["model_started_unix_s"] is not None)
        for r in requests:
            if r["task_type"] != "longqa" or int(r["step"]) < 2:
                continue
            if r["cache_n"] is not None and r["prompt_n"] is not None:
                cache["continuation_requests"] += 1
                cache["cached_tokens"] += r["cache_n"]
                cache["prompt_tokens"] += r["prompt_n"]
        for key in ("cache_saves", "cache_loads", "cache_update_ms"):
            cache[key] += (s["cache"]["cache_transfers"] or {}).get(key, 0) or 0
        memory_peaks.append(s["resources"]["gpu_peak_mib"])
        quality.append({
            "correct": s["tasks"]["all"]["counts"]["correct"],
            "correct_per_s": s["throughput"]["correct_per_s"],
            "short_success_p95_s": s["tasks"]["short"]["latency"]["success"]["end_to_end_s"]["p95"],
        })
        if s["policy"]["working_set_peak_tokens"] is not None:
            gate_peaks.append(s["policy"]["working_set_peak_tokens"])
        active, fallback, queued = {}, set(), {}
        long_head_block, fallback_block = {}, {}
        denied_tasks, denied_short, with_long, removable_short = set(), set(), set(), set()
        budget = s["run"]["parameters"].get("working_set_budget")
        for e in task_events:
            event, task = e["event"], e.get("task_id")
            if event == "task_arrival":
                queued[task] = None
            elif event in {"task_start", "task_terminal"}:
                queued.pop(task, None)
            elif event == "task_backfill":
                gate["backfills"] += 1
            elif event == "task_backfill_limit":
                gate["backfill_limit_hits"] += 1
            elif event == "task_admission_decision":
                if e["allowed"]:
                    active[task] = e["task_type"]
                else:
                    denied_tasks.add(task)
                    gate["denied_decisions"] += 1
                    if e["task_type"] == "longqa" and task == next(iter(queued), None):
                        long_head_block.setdefault(task, e["elapsed_s"])
                        if fallback and (e["total_working_set_tokens"] + e["working_set_tokens"]
                                         - len(fallback) * growth_fallback <= budget):
                            fallback_block.setdefault(task, e["elapsed_s"])
                    if e["task_type"] != "longqa":
                        denied_short.add(task)
                        if "longqa" in active.values():
                            with_long.add(task)
                        if fallback and (e["total_working_set_tokens"] + e["working_set_tokens"]
                                         - len(fallback) * growth_fallback <= budget):
                            removable_short.add(task)
            elif event == "working_set_update":
                if e["source"] == "task_terminal":
                    active.pop(task, None)
                    fallback.discard(task)
                elif e["source"] == "request_prepared":
                    if e["reason"] == "request_prepared:conservative_fallback":
                        fallback.add(task)
                        gate["fallback_updates"] += 1
                    else:
                        fallback.discard(task)
        started = {task["task_id"]: task["started_s"] for task in s["task_rows"]}
        gate["denied_long_heads_with_fallback_fit_once"] += len(fallback_block)
        for key, values in (("denied_task_executions", denied_tasks), ("denied_short_executions", denied_short),
                            ("denied_short_with_active_long", with_long),
                            ("denied_short_where_subtracting_fallback_fits_once", removable_short)):
            gate[key] += len(values)
        for task in s["task_rows"]:
            if task["task_type"] == "longqa" or task["status"] != "completed":
                continue
            parts = {key: task[key] or 0 for key in
                     ("admission_wait_s", "request_queue_s", "model_service_s", "tool_wait_s")}
            parts["end_to_end_s"] = task["end_to_end_s"]
            parts["residual_s"] = task["end_to_end_s"] - sum(parts[k] for k in parts if k != "end_to_end_s")
            parts["long_head_denial_overlap_s"] = sum(
                max(0, min(task["started_s"], started[head]) - max(task["arrived_s"], first_denied))
                for head, first_denied in long_head_block.items() if started[head] is not None
            )
            short.append(parts)
    return {"runs": len(runs), "k_seconds": times, "k_admitted_requests": counts, "changes": +changes,
            "closed_windows": windows, "gate": gate, "cache": cache,
            "short_mean_s": {key: fmean(row[key] for row in short) for key in short[0]} if short else None,
            "quality_mean": {key: fmean(row[key] for row in quality)
                             if all(row[key] is not None for row in quality) else None
                             for key in quality[0]},
            "gpu_peak_mib_range": [min(memory_peaks), max(memory_peaks)],
            "working_set_peak_range": [min(gate_peaks), max(gate_peaks)] if gate_peaks else None}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--development", type=Path, required=True)
    cli.add_argument("--tuning", type=Path, required=True)
    cli.add_argument("--baseline", type=Path, required=True)
    cli.add_argument("--evidence", type=Path, required=True)
    cli.add_argument("--growth", type=Path, required=True)
    cli.add_argument("--fixed-k1", type=Path, help="completed first-phase six-run diagnostic")
    cli.add_argument("--backfill", type=Path, help="completed six-run experiment matched to --fixed-k1")
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    if args.backfill and not args.fixed_k1:
        cli.error("--backfill requires the strict --fixed-k1 results")
    evidence = read(args.evidence)
    if evidence["status"] != "no-eligible-candidate":
        raise ValueError("diagnosis expects the original no-selection evidence")
    ranked = sorted(evidence["candidates"], key=lambda key: (-fmean(
        fmean(row["correct_per_s"] for row in group)
        for group in evidence["candidates"][key]["rates"].values()), key))
    reference = ranked[0]
    baseline = read(args.baseline)
    dev, tuning = list(collect(args.development)), list(collect(args.tuning))
    if (len(dev), len(tuning)) != (54, 36):
        raise ValueError("expected exactly 54 development and 36 tuning runs")
    selected = {key: [pair for pair in dev if pair[1]["run"]["profile"] == baseline[key]["profile"]]
                for key in ("fifo", "kv")}
    selected["reference"] = [pair for pair in tuning if pair[1]["run"]["profile"] == reference]
    for name in ranked:
        selected[name] = [pair for pair in tuning if pair[1]["run"]["profile"] == name]
    selected["all_tuning"] = tuning
    if args.fixed_k1:
        supplement = list(collect(args.fixed_k1))
        actual = {(s["run"]["arrival_rate"], s["run"]["replicate"], s["run"]["trace_sha256"])
                  for _, s in supplement}
        expected = {(s["run"]["arrival_rate"], s["run"]["replicate"], s["run"]["trace_sha256"])
                    for _, s in selected["reference"]}
        if (len(supplement) != 6 or actual != expected or
                any(s["run"]["stage"] != "k-diagnostic" or s["run"]["k"] != 1
                    or s["run"]["parameters"] != (selected["reference"][0][1]["run"]["parameters"] | {"max_k": 1})
                    for _, s in supplement)):
            raise ValueError("first phase must contain the exact matched fixed-K=1 cohort")
        selected["fixed_k1"] = supplement
        if args.backfill:
            optimized = list(collect(args.backfill))
            actual = {(s["run"]["arrival_rate"], s["run"]["replicate"], s["run"]["trace_sha256"])
                      for _, s in optimized}
            strict_sha = supplement[0][1]["run"]["matrix_sha256"]
            expected_params = supplement[0][1]["run"]["parameters"]
            if (len(optimized) != 6 or actual != expected
                    or any(s["run"]["stage"] != "k-diagnostic" or s["run"]["k"] != 1
                           or s["run"].get("strict_backfill_control_sha256") != strict_sha
                           or not s["run"]["parameters"].get("backfill_window")
                           or {k: v for k, v in s["run"]["parameters"].items()
                               if k not in {"backfill_window", "backfill_max_skips"}} != expected_params
                           for _, s in optimized)):
                raise ValueError("backfill results do not match the six strict K=1 controls")
            selected["backfill"] = optimized
    fixed = {s["run"]["replicate"]: (path, s) for path, s in selected["fifo"]
             if s["run"]["arrival_rate"] == "queued"}
    flips = defaultdict(Counter)
    flip_traces = []
    for path, s in selected["reference"]:
        if s["run"]["arrival_rate"] != "queued":
            continue
        old_path, before = fixed[s["run"]["replicate"]]
        if before["run"]["trace_sha256"] != s["run"]["trace_sha256"]:
            raise ValueError("unmatched reference and FIFO traces")
        original = {t["task_id"]: t for t in before["task_rows"]}
        for t in s["task_rows"]:
            old = original[t["task_id"]]
            if old["correct"] != t["correct"]:
                flips[t["task_id"]]["losses" if old["correct"] else "gains"] += 1
                task_id = t["task_id"]
                def trace(p):
                    relevant = [e for e in rows(p / "events.jsonl") if e.get("task_id") == task_id]
                    return {"request_count": sum(e["event"] == "request_end" for e in relevant),
                            "tool_sequence": [e["tool"] for e in relevant if e["event"] == "tool_start"]}
                flip_traces.append({"task_id": task_id, "replicate": s["run"]["replicate"],
                                    "fifo_correct": old["correct"], "agentgate_correct": t["correct"],
                                    "fifo": trace(old_path), "agentgate": trace(path)})
    groups = {key: {rate: summarize([pair for pair in runs if pair[1]["run"]["arrival_rate"] == rate],
                                      read(args.growth)["fallback_growth_tokens"])
                    for rate in ("light", "queued")} for key, runs in selected.items()}
    result = {"reference": reference, "ranking": ranked, "groups": groups,
              "paired_queued_flips": flips, "flip_traces": flip_traces}
    with args.output.open("x") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
