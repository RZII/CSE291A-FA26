"""Export shareable numeric results for the four-arm development GPU pilot.

Reads completed attempts only; never sends requests or reads task datasets.
Output uses fixed arm labels, numeric measurements, hashes and error codes.
It deliberately excludes raw answers, prompts, log text and filesystem paths.
"""

import argparse
import hashlib
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from scripts.phase2_cache_profile import distribution, numeric, profile_run, rows
from scripts.phase2_plan import digest, read_json as read


ARMS = ("fifo-k1", "shared-growth-k1", "fifo-k1-retain", "shared-growth-k1-retain")
RAW_FILES = ("events.jsonl", "scheduler.jsonl", "task_events.jsonl", "llama.log", "experiment.json")
ENV_FIELDS = ("resource", "agent_config", "pins", "data_sha256", "environment")


def value(mapping, *keys):
    for key in keys:
        if not isinstance(mapping, dict):
            return None
        mapping = mapping.get(key)
    return mapping


def peak_requests(scheduler):
    boundaries = []
    for row in scheduler:
        start, duration = row.get("model_started_unix_s"), row.get("model_request_ms")
        if numeric(start) and numeric(duration):
            boundaries.extend(((start, 1), (start + duration / 1000, -1)))
    active = peak = 0
    for _, delta in sorted(boundaries):
        active += delta
        peak = max(peak, active)
    return peak if boundaries else None


def working_set(lifecycle, budget):
    if not numeric(budget):
        return {"working_set_peak_tokens": None, "working_set_over_budget_s": None,
                "working_set_over_budget_updates": None}
    epoch = next((row.get("ts") for row in lifecycle if row.get("event") == "run_start"), None)
    observations = []
    finish = 0
    for row in lifecycle:
        stamp = row.get("elapsed_s")
        if not numeric(stamp) and numeric(epoch) and numeric(row.get("ts")):
            stamp = row["ts"] - epoch
        if not numeric(stamp):
            continue
        finish = max(finish, stamp)
        total = row.get("total_working_set_tokens")
        if numeric(total):
            observations.append((stamp, total))
    observations.sort(key=lambda row: row[0])
    duration = 0.
    for index, (stamp, total) in enumerate(observations):
        end = observations[index + 1][0] if index + 1 < len(observations) else finish
        if total > budget:
            duration += max(0., end - stamp)
    return {"working_set_peak_tokens": max((total for _, total in observations), default=None),
            "working_set_over_budget_s": duration if observations else None,
            "working_set_over_budget_updates": sum(total > budget for _, total in observations)}


def environment_fingerprint(effective, experiment):
    comparison = effective.get("comparison", {})
    if any(key not in comparison for key in ENV_FIELDS):
        raise ValueError("missing_environment_evidence")
    shared = {key: comparison[key] for key in ENV_FIELDS}
    shared["resource"] = {key: val for key, val in shared["resource"].items() if key != "retain_idle_slots"}
    runtime = {key: experiment.get(key) for key in (
        "model_sha256", "llama_version", "gpu", "python_version", "os_platform", "source_base_commit", "source_sha256")}
    if not runtime["model_sha256"] or not isinstance(experiment.get("runtime_verified"), dict):
        raise ValueError("missing_runtime_evidence")
    runtime["runtime_verified"] = {key: val for key, val in experiment["runtime_verified"].items()
                                   if key not in {"retain_idle_slots", "cache_idle_slots"}}
    runtime["llama_cmd"] = [item for item in experiment.get("llama_cmd", []) if item != "--no-cache-idle-slots"]
    return digest({"comparison": shared, "runtime": runtime})


def export_round(attempt, job, design_sha, planned_trace):
    effective, summary, status = (read(attempt / filename) for filename in
                                  ("effective.json", "summary.json", "status.json"))
    if status.get("state") != "completed" or value(summary, "audit", "valid") is not True:
        raise ValueError("attempt_not_valid_completed")
    if effective.get("mode") != "gpu" or value(effective, "comparison", "partition") != "development":
        raise ValueError("not_development_gpu_evidence")
    for key in ("job_id", "profile", "group", "trace", "replicate", "k", "parameters"):
        if effective.get(key) != job.get(key):
            raise ValueError("effective_job_mismatch")
    if effective.get("matrix_sha256") != design_sha or value(summary, "run", "matrix_sha256") != design_sha:
        raise ValueError("attempt_plan_mismatch")
    if value(summary, "run", "job_id") != job["job_id"]:
        raise ValueError("summary_job_mismatch")
    actual_trace = read(attempt / "trace.json")
    trace_sha = actual_trace.get("trace_sha256")
    if (actual_trace != planned_trace or trace_sha != digest({key: val for key, val in actual_trace.items() if key != "trace_sha256"})
            or value(effective, "comparison", "trace_sha256") != trace_sha):
        raise ValueError("actual_trace_differs_from_plan")
    files = {filename: (attempt / filename).read_text(encoding="utf-8") for filename in RAW_FILES}
    experiment = json.loads(files["experiment.json"])
    arm, params = job["profile"], job["parameters"]
    if type(job.get("replicate")) is not int or job["replicate"] < 0:
        raise ValueError("invalid_repeat_index")
    retain, shared = arm.endswith("-retain"), arm.startswith("shared-growth")
    command = experiment.get("llama_cmd", [])
    if (not isinstance(command, list) or command.count("--no-cache-idle-slots") != int(retain)
            or "--cache-idle-slots" in command):
        raise ValueError("actual_idle_flag_mismatch")
    eager = "idle slots will be saved to prompt cache" in files["llama.log"]
    if eager == retain:
        raise ValueError("idle_slot_startup_evidence_mismatch")
    if not re.search(r"llama_kv_cache: size = 9216\.00 MiB \(\s*65536 cells,.*K \(f16\):.*V \(f16\):",
                     files["llama.log"]):
        raise ValueError("missing_kv_precision_evidence")
    if (job["k"] != 1 or (params.get("retain_idle_slots") is True) != retain
            or (params.get("shared_growth") is True) != shared
            or job.get("group") != ("agentgate" if shared else "fifo")):
        raise ValueError("profile_mechanism_mismatch")
    if shared and any(params.get(key) != expected for key, expected in
                      (("min_k", 1), ("max_k", 1), ("working_set_budget", 65536),
                       ("backfill_window", 2), ("backfill_max_skips", 2))):
        raise ValueError("shared_growth_controls_mismatch")
    rate = job.get("arrival_rate")
    if rate != "queued":
        raise ValueError("unknown_arrival_rate")
    profile = profile_run(job["job_id"], files)
    scheduler, lifecycle = rows(files["scheduler.jsonl"]), rows(files["task_events.jsonl"])
    if not scheduler:
        raise ValueError("missing_scheduler_requests")
    if any(row.get("policy_controller_error") for row in scheduler):
        raise ValueError("controller_error_observed")
    peak = peak_requests(scheduler)
    if peak != 1:
        raise ValueError("actual_concurrency_exceeds_k1")
    for row in scheduler:
        current = row.get("policy_k_at_admit", row.get("k"))
        if current is not None and current != 1:
            raise ValueError("observed_k_differs_from_k1")
        if row.get("policy_k_current") not in {None, 1}:
            raise ValueError("observed_k_differs_from_k1")
        if shared and row.get("policy_reason") != "within_budget":
            raise ValueError("request_budget_fallback_or_missing")
        if row.get("policy_reason") == "within_budget":
            reserved, budget = row.get("policy_active_tokens_at_admit"), row.get("policy_budget_tokens")
            if (not numeric(reserved) or not numeric(budget) or not 0 <= reserved <= budget
                    or shared and budget != math.floor(params["kv_budget"] * params["kv_headroom"])):
                raise ValueError("request_admission_budget_violation")
    requests = profile["requests"]
    if any(not numeric(r["runtime_prompt_ms"]) or not numeric(r["runtime_decode_ms"]) for r in requests):
        raise ValueError("missing_model_timings")
    long_requests = [row for row in requests if row.get("task_type") == "longqa"]
    continuations = [row for row in long_requests if int(row["step"]) > 1
                     and numeric(row["cache_n"]) and numeric(row["prompt_n"])]
    total_input = sum(row["cache_n"] + row["prompt_n"] for row in continuations)
    cold = [r for r in continuations if r["cache_n"] == 0 and r["prompt_n"] >= 8192]
    means = {key: distribution(row.get(key) for row in requests)["mean"] for key in (
        "model_service_ms", "runtime_prompt_ms", "runtime_decode_ms", "service_minus_prompt_decode_ms",
        "request_ttft_ms", "ttft_minus_scheduler_queue_ms", "scheduler_queue_ms",
        "agent_input_count_ms", "scheduler_estimate_ms")}
    stamps = sorted((row for row in requests if "model_end_ts" in row), key=lambda row: row["model_start_ts"])
    gaps = [(nxt["model_start_ts"] - previous["model_end_ts"]) * 1000
            for previous, nxt in zip(stamps, stamps[1:])
            if numeric(nxt["received_ts"]) and nxt["received_ts"] <= previous["model_end_ts"]]
    all_counts = value(summary, "tasks", "all", "counts") or {}
    offered, correct = all_counts.get("offered"), all_counts.get("correct")
    makespan = value(summary, "throughput", "makespan_s")
    if not all(numeric(item) for item in (offered, correct, makespan)) or offered <= 0 or makespan <= 0:
        raise ValueError("missing_task_quality_or_time")
    metrics = {
        "goodput_correct_per_min": correct * 60 / makespan, "accuracy": correct / offered,
        "makespan_s": makespan, "offered": offered, "correct": correct,
        "answered": all_counts.get("answered"), "failed": all_counts.get("failed"),
        "task_rejected": all_counts.get("rejected"),
        "short_entry_mean_s": value(summary, "tasks", "short", "latency", "all", "admission_wait_s", "mean"),
        "short_success_p95_s": value(summary, "tasks", "short", "latency", "success", "end_to_end_s", "p95"),
        "short_timeout": value(summary, "tasks", "short", "counts", "timeout"),
        "long_timeout": value(summary, "tasks", "long", "counts", "timeout"),
        **{f"{kind}_correct": value(summary, "tasks", kind, "counts", "correct")
           for kind in ("short", "long", "gsm8k", "hotpotqa", "longqa")},
        "k_initial": job["k"], "active_request_peak": peak,
        "k_changes": value(summary, "policy", "k_changes"),
        "working_set_budget_tokens": params.get("working_set_budget"),
        "request_soft_budget_tokens": math.floor(params["kv_budget"] * params["kv_headroom"]) if shared else None,
        "request_reservation_peak_tokens": value(summary, "policy", "active_request_reservation_peak_tokens"),
        "request_rejected": sum(row.get("http_status") in {429, 503} for row in scheduler),
        "task_refusal_events": sum(row.get("event") == "task_admission_decision" and row.get("allowed") is False
                                   for row in lifecycle),
        "request_count": len(requests),
        "long_request_count": len(long_requests),
        "long_model_service_ms_mean": distribution(r["model_service_ms"] for r in long_requests)["mean"],
        "long_continuation_reuse": sum(r["cache_n"] for r in continuations) / total_input if total_input else None,
        "long_continuations_measured": len(continuations),
        "context_overflow_requests": value(summary, "policy", "context_overflow_requests"),
        "prefix_peak_tokens": value(summary, "policy", "shared_prefix_peak_tokens"),
        "forced_slot_purges": files["llama.log"].count("purging slot "),
        "kv_allocation_retries": files["llama.log"].count("failed to find free space in the KV cache"),
        "uncached_long_continuations_8k": len(cold),
        "uncached_long_continuations_8k_prompt_s": sum(r["runtime_prompt_ms"] for r in cold) / 1000,
        "prompt_s_total": sum(r["runtime_prompt_ms"] for r in requests) / 1000,
        "decode_s_total": sum(r["runtime_decode_ms"] for r in requests) / 1000,
        "sampled_idle_slot_tokens_peak": value(summary, "resources", "idle_slot_tokens_peak"),
        "sampled_total_slot_tokens_peak": value(summary, "resources", "slot_tokens_peak"),
        "gpu_peak_mib": value(summary, "resources", "gpu_peak_mib"),
        "audit_warning_count": len(summary["audit"].get("warnings", [])),
        **{key + "_mean": val for key, val in means.items()},
        "request_ttft_p95_ms": distribution(row["request_ttft_ms"] for row in requests)["p95"],
        "backlogged_dispatch_gap_ms_mean": distribution(gaps)["mean"],
        "backlogged_dispatch_gap_s_sum": sum(gaps) / 1000,
        "cache_save_count": profile["cache"]["all_save_lines"],
        "cache_outside_save_count": profile["cache"]["outside_update_save_lines"],
        "cache_save_mib_sum": profile["cache"]["all_save_mib"],
        "cache_update_reported_s": profile["cache"]["updates_reported_ms"] / 1000,
        "cache_outside_save_proxy_s": profile["cache"]["outside_save_elapsed_proxy_ms"] / 1000,
        **working_set(lifecycle, params.get("working_set_budget")),
    }
    if retain and profile["cache"]["outside_update_save_lines"]:
        raise ValueError("outside_idle_saves_persist_with_retention_flag")
    if not isinstance(trace_sha, str) or len(trace_sha) != 64 or any(char not in "0123456789abcdef" for char in trace_sha):
        raise ValueError("missing_trace_hash")
    metrics = {key: val if numeric(val) else None for key, val in metrics.items()}
    return {
        "arm": arm, "repeat": job["replicate"], "rate": rate, "trace_sha256": trace_sha,
        "environment_fingerprint": environment_fingerprint(effective, experiment),
        "idle_retention_flag_verified": True, "existing_summary_audit_valid": True,
        "metrics": metrics,
        "file_sha256": {filename: hashlib.sha256(raw.encode()).hexdigest() for filename, raw in files.items()},
        "summary_sha256": digest(summary), "effective_sha256": digest(effective),
    }


def metric_means(items):
    names = set().union(*(row["metrics"] for row in items)) if items else set()
    output = {}
    for name in sorted(names):
        observed = [row["metrics"].get(name) for row in items if numeric(row["metrics"].get(name))]
        output[name] = {"n": len(observed), "mean": statistics.mean(observed) if observed else None,
                        "sample_sd": statistics.stdev(observed) if len(observed) > 1 else None}
    return output


def export_results(directory):
    directory = Path(directory).resolve()
    plan, state = read(directory / "plan.json"), read(directory / "matrix-state.json")
    design, sha = plan["design"], plan["design_sha256"]
    errors, exported = [], []
    if digest(design) != sha or state.get("design_sha256") != sha:
        errors.append("plan_or_state_hash_mismatch")
    if (design.get("mode") != "gpu" or design.get("stage") != "pilot" or design.get("profile_pilot") is not True
            or design.get("partition") != "development"):
        errors.append("not_four_arm_development_gpu_plan")
    planned = defaultdict(list)
    for job in design["jobs"]:
        if job.get("profile") not in ARMS:
            errors.append("unknown_planned_arm")
            continue
        planned[(job.get("trace"), job.get("replicate"))].append(job["profile"])
        record = state.get("jobs", {}).get(job["job_id"], {})
        if record.get("state") != "completed":
            errors.append("matrix_attempt_incomplete")
            continue
        try:
            attempt = (directory / record["attempt"]).resolve()
            if not attempt.is_relative_to(directory) or attempt == directory:
                raise ValueError("attempt_path_outside_results")
            exported.append(export_round(attempt, job, sha, design["traces"][job["trace"]]))
        except (OSError, KeyError, TypeError, ValueError) as error:
            safe = str(error) if isinstance(error, ValueError) and re_safe_code(str(error)) else "attempt_read_or_format_error"
            errors.append(safe)
    if not planned or any(Counter(arms) != Counter(ARMS) for arms in planned.values()):
        errors.append("four_arms_not_planned_exactly_once_per_trace")
    if len(exported) != len(design["jobs"]):
        errors.append("four_arm_matrix_not_fully_valid")
    environments = {row["environment_fingerprint"] for row in exported}
    if len(environments) != 1:
        errors.append("environment_mismatch_or_unavailable")
    paired_sets = defaultdict(dict)
    for row in exported:
        key = row["repeat"], row["rate"]
        if row["arm"] in paired_sets[key]:
            errors.append("duplicate_arm_for_repeat")
        paired_sets[key][row["arm"]] = row
    pairs = []
    comparisons = (("shared-growth-k1", "fifo-k1"), ("fifo-k1-retain", "fifo-k1"),
                   ("shared-growth-k1-retain", "fifo-k1-retain"), ("shared-growth-k1-retain", "shared-growth-k1"))
    for (repeat, rate), arms in sorted(paired_sets.items()):
        if set(arms) != set(ARMS) or len({row["trace_sha256"] for row in arms.values()}) != 1:
            errors.append("paired_trace_or_arm_mismatch")
            continue
        for candidate, reference in comparisons:
            left, right = arms[candidate]["metrics"], arms[reference]["metrics"]
            pairs.append({"candidate": candidate, "reference": reference, "repeat": repeat, "rate": rate,
                          "metrics": {key: left[key] - right[key] if numeric(left[key]) and numeric(right.get(key)) else None
                                      for key in left}})
    return {
        "schema_version": 1, "kind": "shareable-four-arm-development-profile", "valid": not errors,
        "error_counts": dict(Counter(errors)), "design_sha256": digest(design),
        "planned_rounds": len(design["jobs"]), "valid_rounds": len(exported),
        "four_arms_complete": bool(paired_sets) and len(exported) == len(design["jobs"]) and all(set(value) == set(ARMS) for value in paired_sets.values()),
        "same_environment": len(environments) == 1,
        "rounds": sorted(exported, key=lambda row: (row["repeat"], row["rate"], row["arm"])),
        "arms": {arm: {"rounds": sum(row["arm"] == arm for row in exported),
                       "means": metric_means([row for row in exported if row["arm"] == arm])} for arm in ARMS},
        "paired_differences": pairs,
        "paired_means": [{"candidate": left, "reference": right,
                          "means": metric_means([row for row in pairs if row["candidate"] == left and row["reference"] == right])}
                         for left, right in comparisons],
        "limits": ["Development engineering comparison; no held-out or statistical superiority claim.",
                   "Cache save intervals are timestamp wall-time proxies, not exact DMA duration or guaranteed savings.",
                   "Relies on completed attempt summary audits plus direct flag/concurrency/budget checks; does not regrade task text.",
                   "Metric means report available counts; null measurements are never converted to zero."],
    }


def re_safe_code(text):
    return bool(text) and all(char in "abcdefghijklmnopqrstuvwxyz_" for char in text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = export_results(args.results)
    except (OSError, ValueError, KeyError, TypeError):
        result = {"valid": False, "error_counts": {"results_read_or_format_error": 1}}
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
