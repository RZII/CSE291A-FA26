"""Offline cache/latency profile from the published development replay archive.

Keep this separate from the historical metrics: prompt_save lines outside an
"updating prompt cache" block are counted here too. Their elapsed time to the
immediately following timestamped line is a wall-time proxy, not DMA duration.
Blank sanitized lines retain useful timestamps and must not be skipped.
"""

import argparse
import bisect
import hashlib
import json
import math
import re
import statistics
import tarfile
from collections import Counter, defaultdict
from pathlib import Path

from scripts.cache_transfers import SAVE, TOOK, TS, parse, seconds


def numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def distribution(values):
    values = sorted(value for value in values if numeric(value))
    if not values:
        return {"n": 0, "sum": None, "mean": None, "p95": None, "max": None}
    position = (len(values) - 1) * .95
    lo, hi = math.floor(position), math.ceil(position)
    return {"n": len(values), "sum": sum(values), "mean": statistics.mean(values),
            "p95": values[lo] + (values[hi] - values[lo]) * (position - lo), "max": max(values)}


def save_intervals(lines):
    """Count every save; preserve the nearest following sanitized timestamp."""
    stamped = [(number, seconds(line + " "), line) for number, line in enumerate(lines, 1)
               if seconds(line + " ") is not None]
    inside = False
    saves = []
    for index, (number, stamp, line) in enumerate(stamped):
        if "updating prompt cache" in line:
            inside = True
        match = SAVE.search(line)
        if match:
            following = stamped[index + 1] if index + 1 < len(stamped) else None
            elapsed = (following[1] - stamp) * 1000 if following else None
            saves.append({
                "line": number, "t": stamp, "tokens": int(match[1]), "mib": float(match[2]),
                "inside_update_block": inside,
                "next_timestamp_line": following[0] if following else None,
                "next_timestamp_t": following[1] if following else None,
                "next_line_sanitized_blank": bool(following and not TS.sub("", following[2] + " ").strip()),
                "elapsed_proxy_ms": elapsed,
            })
        if TOOK.search(line):
            inside = False
    return saves


def correlation(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if numeric(x) and numeric(y)]
    if len(pairs) < 2:
        return None
    left, right = zip(*pairs)
    if statistics.pvariance(left) == 0 or statistics.pvariance(right) == 0:
        return None
    return statistics.correlation(left, right)


def rows(raw):
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def infer_log_anchor(service_rows, updates, outside, started, tolerance=.002):
    """Fit one clock offset using interval containment, never latency residuals.

    The first HTTP dispatch can have extra startup latency. Search within 100ms
    of its naive anchor and maximize the number of whole cache intervals lying
    in any serial service interval. Record the fit so this remains an inferred
    association rather than a claim of native request identities.
    """
    initial = service_rows[0]["model_start_ts"] - updates[0]["t"] - started
    events = []
    operations = [(row["t"], row["t"] + row["total_ms"] / 1000)
                  for row in updates if numeric(row.get("total_ms"))]
    operations += [(row["t"], row["next_timestamp_t"]) for row in outside
                   if numeric(row.get("next_timestamp_t"))]
    for begin, end in operations:
        intervals = []
        for request in service_rows:
            lo = max(initial - .1, request["model_start_ts"] - started - tolerance - begin)
            hi = min(initial + .1, request["model_end_ts"] - started + tolerance - end)
            if lo < hi:
                intervals.append((lo, hi))
        merged = []
        for lo, hi in sorted(intervals):
            if merged and lo <= merged[-1][1]:
                merged[-1] = merged[-1][0], max(merged[-1][1], hi)
            else:
                merged.append((lo, hi))
        for lo, hi in merged:
            events.extend(((lo, 1), (hi, -1)))
    deltas = defaultdict(int)
    for position, delta in events:
        deltas[position] += delta
    points, active, choices = sorted(deltas), 0, []
    for index, position in enumerate(points[:-1]):
        active += deltas[position]
        midpoint = (position + points[index + 1]) / 2
        choices.append((active, -abs(midpoint - initial), midpoint))
    if not choices:
        return started + initial, {"matched_intervals": 0, "intervals": len(operations)}
    matched, _, offset = max(choices)
    return started + offset, {"matched_intervals": matched, "intervals": len(operations),
                              "initial_offset_s": initial, "fitted_offset_s": offset,
                              "search_half_width_s": .1}


def profile_run(name, files):
    """Profile one immutable run, associating cache events only for serial K1."""
    scheduler = rows(files["scheduler.jsonl"])
    events = rows(files["events.jsonl"])
    lifecycle = rows(files["task_events.jsonl"])
    experiment = json.loads(files["experiment.json"])
    params = experiment["condition"]["params"]
    match = re.search(r"--(fifo|kv|shared-growth)-k(\d+)(?:-b(\d+))?", name)
    if match is None:
        raise ValueError(f"unrecognized development job: {name}")
    policy, k, budget = match.groups()
    k = int(k)
    budget = int(budget) if budget else params.get("kv_budget") if policy == "shared-growth" else None
    rate = "queued" if "mixed-queued" in name else "light"
    group = f"{policy}-k{k}-b{budget or 'none'}-{rate}"
    by_request = defaultdict(dict)
    tool_starts, tool_times = {}, defaultdict(float)
    for event in events:
        if event.get("request_id"):
            by_request[event["request_id"]][event["event"]] = event
        key = event.get("task_id"), event.get("step"), event.get("call_id")
        if event.get("event") == "tool_start":
            tool_starts[key] = event.get("ts")
        elif event.get("event") == "tool_end" and numeric(tool_starts.get(key)) and numeric(event.get("ts")):
            tool_times[event["task_id"]] += event["ts"] - tool_starts[key]
    requests, warnings = [], []
    for record in scheduler:
        identity = record.get("request_id")
        observed = by_request.get(identity, {})
        end = observed.get("request_end", {})
        timing = end.get("timings") or {}
        service = record.get("model_request_ms")
        prompt, decode = timing.get("prompt_ms"), timing.get("predicted_ms")
        sent, first = observed.get("request_sent", {}).get("ts"), observed.get("first_token", {}).get("ts")
        ttft = (first - sent) * 1000 if numeric(first) and numeric(sent) else None
        queue = record.get("queue_ms")
        residual = service - prompt - decode if all(numeric(value) for value in (service, prompt, decode)) else None
        request = {
            "request_id": identity, "task_id": record.get("task_id"), "task_type": record.get("task_type"),
            "step": record.get("step"), "received_ts": record.get("timestamp_unix_s"),
            "model_start_ts": record.get("model_started_unix_s"),
            "model_service_ms": service, "scheduler_queue_ms": queue,
            "request_ttft_ms": ttft,
            "ttft_minus_scheduler_queue_ms": ttft - queue if numeric(ttft) and numeric(queue) else None,
            "runtime_prompt_ms": prompt, "runtime_decode_ms": decode,
            "service_minus_prompt_decode_ms": residual,
            "agent_input_count_ms": observed.get("request_prepared", {}).get("count_ms"),
            "scheduler_estimate_ms": record.get("policy_estimate_ms"),
            "scheduler_decision_ms": record.get("policy_decision_ms"),
            "controller_feedback_ms": record.get("policy_feedback_ms"),
            "cache_n": timing.get("cache_n"), "prompt_n": timing.get("prompt_n"),
            "generated_tokens": timing.get("predicted_n"),
            "cache_update_reported_ms": None, "outside_save_proxy_ms": None,
        }
        if numeric(request["model_start_ts"]) and numeric(service):
            request["model_end_ts"] = request["model_start_ts"] + service / 1000
        requests.append(request)
    service_rows = sorted((row for row in requests if "model_end_ts" in row), key=lambda row: row["model_start_ts"])
    overlaps = sum(next_row["model_start_ts"] < previous["model_end_ts"] - .002
                   for previous, next_row in zip(service_rows, service_rows[1:]))
    lines = files["llama.log"].splitlines()
    updates = parse(lines)
    saves = save_intervals(lines)
    outside = [save for save in saves if not save["inside_update_block"]]
    aligned = k == 1 and overlaps == 0 and bool(service_rows and updates)
    unmatched = Counter()
    anchor, clock_fit = (infer_log_anchor(service_rows, updates, outside, experiment["started"])
                         if aligned else (None, None))
    if k == 1 and not aligned:
        warnings.append("serial request/cache alignment unavailable or overlapping")
    if aligned:
        starts = [row["model_start_ts"] for row in service_rows]
        for row in service_rows:
            row.update(cache_update_reported_ms=0., outside_save_proxy_ms=0., outside_save_count=0)

        def assign(stamp, finish, kind):
            absolute = anchor + stamp
            index = bisect.bisect_right(starts, absolute + .002) - 1
            if index < 0 or absolute > service_rows[index]["model_end_ts"] + .002:
                unmatched[kind] += 1
                return None
            if finish is not None and anchor + finish > service_rows[index]["model_end_ts"] + .002:
                unmatched[kind + "_extends_service"] += 1
                return None
            return service_rows[index]

        for update in updates:
            duration = update.get("total_ms")
            target = assign(update["t"], update["t"] + duration / 1000 if numeric(duration) else None, "update")
            if target is not None and numeric(duration):
                target["cache_update_reported_ms"] += duration
                update["aligned_request_id"] = target["request_id"]
        for save in outside:
            target = assign(save["t"], save["next_timestamp_t"], "outside_save")
            if target is not None and numeric(save["elapsed_proxy_ms"]):
                target["outside_save_proxy_ms"] += save["elapsed_proxy_ms"]
                target["outside_save_count"] += 1
                save["aligned_request_id"] = target["request_id"]
        for previous, next_row in zip(service_rows, service_rows[1:]):
            if numeric(next_row["received_ts"]) and next_row["received_ts"] <= previous["model_end_ts"]:
                next_row["backlogged_dispatch_gap_ms"] = (next_row["model_start_ts"] - previous["model_end_ts"]) * 1000
        for row in service_rows:
            if numeric(row["service_minus_prompt_decode_ms"]):
                row["residual_minus_cache_report_and_save_proxy_ms"] = (
                    row["service_minus_prompt_decode_ms"] - row["cache_update_reported_ms"] - row["outside_save_proxy_ms"])
    task_starts = {row["task_id"]: row for row in lifecycle if row.get("event") == "task_start"}
    tasks = []
    for terminal in lifecycle:
        if terminal.get("event") != "task_terminal":
            continue
        started = task_starts.get(terminal["task_id"], {})
        tasks.append({"task_id": terminal["task_id"], "task_type": terminal.get("task_type"),
                      "status": terminal.get("status"), "correct": terminal.get("correct"),
                      "end_to_end_s": terminal["elapsed_s"] - terminal["arrival_s"],
                      "entry_wait_s": started.get("elapsed_s", terminal["elapsed_s"]) - terminal["arrival_s"],
                      "tool_wait_s": tool_times.get(terminal["task_id"], 0)})
    all_terminal = [row for row in lifecycle if row.get("event") == "task_terminal"]
    makespan = (max(row["elapsed_s"] for row in all_terminal) - min(row["arrival_s"] for row in all_terminal)
                if all_terminal else None)
    residual_sum = sum(row["service_minus_prompt_decode_ms"] for row in requests
                       if numeric(row["service_minus_prompt_decode_ms"]))
    proxy_sum = sum(row["elapsed_proxy_ms"] for row in outside if numeric(row["elapsed_proxy_ms"]))
    update_sum = sum(row["total_ms"] for row in updates if numeric(row["total_ms"]))
    return {
        "job": name, "group": group, "policy": policy, "k": k, "budget": budget, "rate": rate,
        "makespan_s": makespan, "correct": sum(row["correct"] is True for row in tasks),
        "params": params, "requests": requests, "tasks": tasks,
        "cache": {
            "update_blocks": len(updates), "updates_reported_ms": update_sum,
            "all_save_lines": len(saves), "inside_update_save_lines": len(saves) - len(outside),
            "outside_update_save_lines": len(outside),
            "all_save_mib": sum(row["mib"] for row in saves),
            "outside_save_mib": sum(row["mib"] for row in outside),
            "outside_save_elapsed_proxy_ms": proxy_sum,
            "outside_save_next_line_blank": sum(row["next_line_sanitized_blank"] for row in outside),
            "outside_save_missing_next_timestamp": sum(row["elapsed_proxy_ms"] is None for row in outside),
            "save_intervals": saves, "update_intervals": updates,
            "combined_cache_report_plus_proxy_fraction_of_residual": ((proxy_sum + update_sum) / residual_sum
                                                                     if aligned and residual_sum > 0 else None),
        },
        "alignment": {"serial_k1": aligned, "observed_service_overlaps": overlaps,
                      "inferred_server_log_unix_anchor": anchor,
                      "anchor_minus_experiment_started_s": anchor - experiment["started"] if aligned else None,
                      "method": "single clock offset fitted by interval containment near first dispatch; 2ms tolerance",
                      "clock_fit": clock_fit,
                      "unmatched_operations": dict(unmatched)},
        "errors": dict(Counter(record[key] for record in scheduler
                               for key in ("policy_estimate_error", "policy_observation_error", "policy_controller_error")
                               if record.get(key))),
        "warnings": warnings,
        "source_sha256": {key: hashlib.sha256(value.encode()).hexdigest() for key, value in files.items()},
    }


REQUEST_METRICS = (
    "model_service_ms", "scheduler_queue_ms", "request_ttft_ms", "ttft_minus_scheduler_queue_ms",
    "runtime_prompt_ms", "runtime_decode_ms", "service_minus_prompt_decode_ms",
    "agent_input_count_ms", "scheduler_estimate_ms", "scheduler_decision_ms", "controller_feedback_ms",
    "generated_tokens", "cache_n", "prompt_n", "backlogged_dispatch_gap_ms",
    "cache_update_reported_ms", "outside_save_proxy_ms", "residual_minus_cache_report_and_save_proxy_ms",
)


def summarize_runs(runs):
    groups = defaultdict(list)
    for run in runs:
        groups[run["group"]].append(run)
    result = {}
    for group, members in sorted(groups.items()):
        requests = [row for run in members for row in run["requests"]]
        tasks = [row for run in members for row in run["tasks"]]
        result[group] = {
            "rounds": len(members),
            "makespan_s": distribution(run["makespan_s"] for run in members),
            "correct_per_min": distribution(run["correct"] * 60 / run["makespan_s"] for run in members
                                            if run["makespan_s"]),
            "request_metrics": {key: distribution(row.get(key) for row in requests) for key in REQUEST_METRICS},
            "task_metrics": {kind: {
                "offered": sum(row["task_type"] == kind for row in tasks),
                "correct": sum(row["task_type"] == kind and row["correct"] is True for row in tasks),
                **{key: distribution(row[key] for row in tasks if row["task_type"] == kind)
                   for key in ("end_to_end_s", "entry_wait_s", "tool_wait_s")},
            } for kind in ("gsm8k", "hotpotqa", "longqa")},
            "cache": {key: distribution(run["cache"][key] for run in members) for key in (
                "all_save_lines", "inside_update_save_lines", "outside_update_save_lines", "all_save_mib",
                "outside_save_mib", "updates_reported_ms", "outside_save_elapsed_proxy_ms",
                "combined_cache_report_plus_proxy_fraction_of_residual")},
            "outside_save_vs_residual_correlation": correlation(
                [row.get("outside_save_proxy_ms") for row in requests],
                [row.get("service_minus_prompt_decode_ms") for row in requests]),
        }
    return result


def profile_archive(path):
    runs = []
    needed = ("events.jsonl", "scheduler.jsonl", "task_events.jsonl", "llama.log", "experiment.json")
    with tarfile.open(path) as archive:
        members = {row.name: row for row in archive.getmembers() if row.isfile()}
        for name in sorted(members):
            if not name.endswith("/scheduler.jsonl"):
                continue
            prefix = name[:-len("scheduler.jsonl")]
            files = {filename: archive.extractfile(members[prefix + filename]).read().decode("utf-8")
                     for filename in needed}
            runs.append(profile_run(prefix.split("/")[-3], files))
    return {
        "schema_version": 1, "kind": "development-cache-latency-profile",
        "archive_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        "scope": "published development replay only; no held-out tasks or GPU actions",
        "limitations": [
            "Outside-save elapsed is the interval to the immediately next timestamped line, including sanitized blank lines.",
            "These wall-time proxies include serialization, synchronization, allocation and logging; they are not exact DMA timings.",
            "Serial K1 alignment fits one common log epoch by interval containment within 100ms of the first dispatch; request identity remains inferred.",
            "For K>1 only run-level cache totals are supported; service durations overlap and cannot be added to makespan.",
            "Service minus runtime prompt/decode is a residual, not an identified causal mechanism or a guaranteed speedup.",
            "Cumulative MiB counts repeated save operations; they are not resident memory or unique contexts.",
        ],
        "rounds": len(runs), "groups": summarize_runs(runs), "runs": runs,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary-only", action="store_true",
                        help="save group averages without request IDs, log lines, or timestamps")
    args = parser.parse_args(argv)
    result = profile_archive(args.archive)
    if args.summary_only:
        runs = result.pop("runs")
        serial = [run for run in runs if run["alignment"]["serial_k1"]]
        result["serial_runs_aligned"] = len(serial)
        result["unmatched_operations"] = sum(sum(run["alignment"]["unmatched_operations"].values())
                                             for run in serial)
        for group in result["groups"].values():
            group["requests"] = group["request_metrics"]["model_service_ms"]["n"]
            for key in ("makespan_s", "correct_per_min"):
                group[key] = group[key]["mean"]
            for key in ("cache", "request_metrics"):
                group[key] = {name: dist["mean"] for name, dist in group[key].items()}
            del group["task_metrics"]
        result["aggregation"] = "per-request means for request_metrics, per-run means for cache, makespan and goodput"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
    print(json.dumps({"output": str(args.output), "rounds": result["rounds"],
                      "groups": list(result["groups"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
