#!/usr/bin/env python3
"""Read-only deterministic replay and development-growth audit of a Part B run.

The output is engineering evidence, not a performance comparison. This tool
does not fit growth estimates, run a model, or modify any input artifact.
"""

import argparse
import hashlib
import json
import math
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import adaptive_k
from agent.adaptive_k import AdaptiveKController
from agent.growth import GrowthEstimator


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_json(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def read_rows(path):
    rows = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("expected a JSON object")
        except ValueError as error:
            raise ValueError(f"{path}:{number}: {error}") from error
        rows.append(row)
    return rows


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def tokens(value):
    return type(value) is int and value >= 0


def development_tasks(manifest, allow_unfrozen):
    if manifest.get("partition") != "development":
        raise ValueError("audit requires an explicit development partition")
    if manifest.get("frozen") is not True and not allow_unfrozen:
        raise ValueError("unfrozen pilot manifest requires --allow-unfrozen")
    tasks = {}
    if not isinstance(manifest.get("tasks"), list) or not manifest["tasks"]:
        raise ValueError("development manifest requires a nonempty task allowlist")
    for row in manifest["tasks"]:
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) and row[key]
                                              for key in ("task_id", "task_type")):
            raise ValueError("invalid development task row")
        if row["task_id"] in tasks:
            raise ValueError("duplicate development task identity")
        tasks[row["task_id"]] = row["task_type"]
    return tasks


def audit_run(run, growth_table, development_manifest, *, allow_unfrozen=False,
              require_feedback_windows=0, require_k_changes=0, check_metrics=False):
    """Return (audit, lookups, replay), retaining every malformed row diagnostic."""
    run, growth_table, development_manifest = map(Path, (run, growth_table, development_manifest))
    if not all(tokens(value) for value in (require_feedback_windows, require_k_changes)):
        raise ValueError("required window/change counts must be nonnegative integers")
    errors = []
    manifest = read_json(development_manifest)
    allowlist = development_tasks(manifest, allow_unfrozen)
    estimator = GrowthEstimator.load(growth_table)
    if estimator.table.get("manifest_sha256") != file_hash(development_manifest):
        errors.append("growth table manifest SHA256 differs from the supplied development manifest")
    events = read_rows(run / "events.jsonl")
    scheduler = read_rows(run / "scheduler.jsonl")
    effective = read_json(run / "effective.json")
    source = Path(adaptive_k.__file__).resolve()
    source_sha = file_hash(source)
    component = effective.get("components", {}).get("adaptive_k", {})
    if (component.get("factory") != "agent.adaptive_k:AdaptiveKController"
            or component.get("kind") != "production"):
        errors.append("effective.json does not pin the production Part B controller")
    if component.get("sha256") != source_sha:
        errors.append("recorded controller SHA256 differs from the current replay source")
    observed_tasks = set()

    def check_task(row, label):
        task_id = row.get("task_id")
        if task_id is None:
            if str(row.get("event", "")).startswith(("task_", "request_", "tool_")):
                errors.append(f"{label}: task event has no task_id")
            return
        observed_tasks.add(task_id)
        if task_id not in allowlist:
            errors.append(f"{label}: task outside development allowlist: {task_id}")
        elif row.get("task_type") is not None and row["task_type"] != allowlist[task_id]:
            errors.append(f"{label}: task type differs from development allowlist: {task_id}")

    input_paths = [run / "events.jsonl", run / "scheduler.jsonl", run / "effective.json",
                   growth_table, development_manifest, source]
    for label, rows in (("events.jsonl", events), ("scheduler.jsonl", scheduler)):
        for row in rows:
            check_task(row, label)
    for filename in ("task_events.jsonl", "trace.json", "experiment.json", "drain.json"):
        path = run / filename
        if not path.exists():
            continue
        input_paths.append(path)
        if filename == "task_events.jsonl":
            for row in read_rows(path):
                check_task(row, filename)
        elif filename == "trace.json":
            for row in read_json(path).get("tasks", []):
                check_task(row, filename)

    lookups = []
    for number, event in enumerate(events, 1):
        if event.get("event") != "request_prepared":
            continue
        step = event.get("step_id", event.get("step"))
        current = event.get("input_tokens")
        row = {key: event.get(key) for key in ("run_id", "task_id", "request_id", "ts")}
        row.update(event_line=number, observed_input_tokens=current,
                   count_error=event.get("count_error"), future_events_used=False)
        try:
            if current is not None and not tokens(current):
                raise ValueError("invalid observed input token count")
            row["estimate"] = estimator.lookup(allowlist.get(event.get("task_id")), step, current)
            row["lookup_error"] = None
        except ValueError as error:
            row.update(estimate=None, lookup_error=str(error))
            errors.append(f"events.jsonl:{number}: growth lookup failed: {error}")
        lookups.append(row)

    replay = []
    sortable = []
    config = None
    reason_counts, excluded, changes = Counter(), Counter(), []
    admission_reasons = Counter()
    active_peak = budget_peak = 0
    normal_admissions = 0
    for number, row in enumerate(scheduler, 1):
        if row.get("policy_controller_error"):
            errors.append(f"scheduler.jsonl:{number}: controller error: {row['policy_controller_error']}")
        reason = row.get("policy_reason")
        admission_reasons[str(reason)] += 1
        if reason in {"within_budget", "oversize_single", "estimate_error_single"}:
            active = row.get("policy_active_requests_at_admit")
            reserved = row.get("policy_active_tokens_at_admit")
            budget = row.get("policy_budget_tokens")
            k_at_admit = row.get("policy_k_at_admit")
            if not (tokens(active) and active > 0 and tokens(k_at_admit) and active <= k_at_admit):
                errors.append(f"scheduler.jsonl:{number}: invalid concurrency at admission")
            if tokens(active):
                active_peak = max(active_peak, active)
            if tokens(reserved):
                budget_peak = max(budget_peak, reserved)
            if reason == "within_budget":
                normal_admissions += 1
                if not (tokens(reserved) and tokens(budget) and reserved <= budget):
                    errors.append(f"scheduler.jsonl:{number}: normal request reservation exceeds/omits budget")
            elif active != 1:
                errors.append(f"scheduler.jsonl:{number}: solo fallback was not alone")
        signal = row.get("policy_overflow_signal")
        if signal is not None:
            if (not isinstance(signal, dict) or not isinstance(signal.get("feedback"), dict)
                    or not isinstance(signal.get("decision"), dict)
                    or not isinstance(signal["decision"].get("feedback_window"), dict)
                    or not isinstance(signal["decision"]["feedback_window"].get("config"), dict)
                    or not finite(signal["feedback"].get("ts"))):
                errors.append(f"scheduler.jsonl:{number}: malformed immediate overflow signal")
                replay.append({"scheduler_line": number, "kind": "overflow_signal", "replayed": False,
                               "reason": "invalid_overflow_signal"})
            else:
                sortable.append((signal["feedback"]["ts"], number, "overflow_signal", row))
        feedback = row.get("policy_feedback")
        evidence = row.get("policy_feedback_window")
        if not isinstance(feedback, dict) or not isinstance(evidence, dict):
            errors.append(f"scheduler.jsonl:{number}: missing feedback or decision evidence")
            replay.append({"scheduler_line": number, "replayed": False, "reason": "missing_feedback_or_evidence"})
            continue
        if not finite(feedback.get("ts")):
            errors.append(f"scheduler.jsonl:{number}: missing/invalid feedback timestamp")
            replay.append({"scheduler_line": number, "replayed": False, "reason": "invalid_timestamp"})
            continue
        if not isinstance(evidence.get("config"), dict):
            errors.append(f"scheduler.jsonl:{number}: missing controller configuration")
            replay.append({"scheduler_line": number, "replayed": False, "reason": "missing_config"})
            continue
        sortable.append((feedback["ts"], number, "terminal", row))
    policy = None
    seen_ids, seen_ts = set(), set()
    for stamp, number, kind, row in sorted(sortable):
        signal = row.get("policy_overflow_signal") if kind == "overflow_signal" else None
        feedback = signal["feedback"] if signal else row["policy_feedback"]
        evidence = signal["decision"]["feedback_window"] if signal else row["policy_feedback_window"]
        key = (row.get("run_id"), row.get("request_id"))
        if not key[1] or (kind == "terminal" and key in seen_ids):
            errors.append(f"scheduler.jsonl:{number}: missing or duplicate request identity")
        if kind == "terminal":
            seen_ids.add(key)
        if stamp in seen_ts:
            errors.append("ambiguous duplicate controller feedback timestamp")
        seen_ts.add(stamp)
        if policy is None:
            config = evidence["config"]
            policy = AdaptiveKController(**config)
            pinned_config = component.get("config", {})
            if not isinstance(pinned_config, dict) or any(config.get(key) != value for key, value in pinned_config.items()):
                errors.append("recorded feedback config differs from pinned production component config")
        if evidence["config"] != config:
            errors.append(f"scheduler.jsonl:{number}: controller configuration changed")
        for name in ("run_id", "task_id", "task_type", "request_id", "step"):
            if feedback.get(name) != row.get(name):
                errors.append(f"scheduler.jsonl:{number}: feedback {name} differs from scheduler row")
        if kind == "terminal" and (feedback.get("status") != row.get("http_status") or feedback.get("error") != row.get("error")):
            errors.append(f"scheduler.jsonl:{number}: feedback terminal differs from scheduler row")
        if kind == "terminal" and row.get("policy_feedback_ts") != stamp:
            errors.append(f"scheduler.jsonl:{number}: feedback timestamp differs from scheduler row")
        if feedback.get("dispatched") != finite(row.get("model_started_unix_s")):
            errors.append(f"scheduler.jsonl:{number}: dispatched flag differs from recorded model start")
        for name in (() if signal else ("cache_n", "prompt_n", "predicted_n", "context_overflow")):
            if feedback.get(name) != row.get(f"policy_{name}"):
                errors.append(f"scheduler.jsonl:{number}: feedback {name} differs from logged runtime counter")
        try:
            previous = policy.k_current
            decision = (policy.on_context_overflow(feedback) if signal else policy.on_request_end(feedback))
            expected = {
                "policy_k_previous": previous, "policy_k_current": decision["k_current"],
                "policy_adjustment_reason": decision["reason"],
                "policy_feedback_window_valid": decision["feedback_window_valid"],
                "policy_feedback_window": decision["feedback_window"],
            }
            if signal:
                mismatches = [] if signal["decision"] == decision else ["policy_overflow_signal.decision"]
            else:
                mismatches = [name for name, value in expected.items() if name not in row or row[name] != value]
            if mismatches:
                errors.append(f"scheduler.jsonl:{number}: replay mismatch: {', '.join(mismatches)}")
            reason_counts[decision["reason"]] += 1
            if kind == "terminal" and not decision["feedback_window"]["counted"]:
                excluded[str(decision["feedback_window"]["excluded_reason"])] += 1
            if previous != decision["k_current"]:
                changes.append({"ts": stamp, "request_id": row.get("request_id"),
                                "previous": previous, "current": decision["k_current"],
                                "reason": decision["reason"], "kind": kind})
            replay.append({"scheduler_line": number, "request_id": row.get("request_id"),
                           "ts": stamp, "kind": kind, "replayed": True, "matches": not mismatches, "decision": decision})
        except (ValueError, TypeError, KeyError) as error:
            errors.append(f"scheduler.jsonl:{number}: controller replay failed: {error}")
            replay.append({"scheduler_line": number, "kind": kind, "replayed": False, "reason": str(error)})
    if not scheduler:
        errors.append("no scheduler feedback rows")
    decisions = [row["decision"] for row in replay if row.get("replayed")]
    terminal_decisions = [row["decision"] for row in replay if row.get("replayed") and row.get("kind") == "terminal"]
    closed = [row for row in decisions if row["feedback_window"]["closed"]]
    valid = sum(row["feedback_window_valid"] is True for row in closed)
    if valid < require_feedback_windows:
        errors.append(f"observed {valid} valid closed windows; require {require_feedback_windows}")
    if len(changes) < require_k_changes:
        errors.append(f"observed {len(changes)} K changes; require {require_k_changes}")
    metrics_audit = None
    if check_metrics:
        from scripts.phase2_metrics import analyze_run
        metrics_audit = analyze_run(run)["audit"]
        if not metrics_audit["valid"]:
            errors.append("Phase 2 cross-log metrics audit failed")
    audit = {
        "schema_version": 1, "kind": "part-b-development-engineering-audit",
        "valid": not errors, "errors": errors, "run": str(run.resolve()),
        "performance_claim": False,
        "development": {"manifest_frozen": manifest.get("frozen") is True,
                        "pilot_only": manifest.get("frozen") is not True,
                        "allowlisted_tasks": len(allowlist), "observed_tasks": len(observed_tasks)},
        "controller_source": {"path": str(source), "sha256": source_sha,
                              "recorded_component": component},
        "controller_config": config,
        "coverage": {"scheduler_rows": len(scheduler), "replayed_rows": len(decisions),
                     "replayed_terminal_rows": len(terminal_decisions),
                     "immediate_overflow_signals": len(decisions) - len(terminal_decisions),
                     "counted_terminals": sum(row["feedback_window"]["counted"] for row in terminal_decisions),
                     "excluded_callbacks": dict(excluded), "closed_windows": len(closed),
                     "valid_closed_windows": valid, "k_changes": len(changes),
                     "request_prepared_events": len(lookups),
                     "missing_input_counts": sum(row["observed_input_tokens"] is None for row in lookups)},
        "requirements": {"valid_closed_windows": require_feedback_windows, "k_changes": require_k_changes},
        "k_changes": changes, "decision_reasons": dict(reason_counts),
        "admissions": {"reasons": dict(admission_reasons), "normal_admissions_checked": normal_admissions,
                       "active_requests_peak": active_peak, "reserved_tokens_peak": budget_peak},
        "growth_table": {"pilot_only": estimator.table.get("pilot_only"),
                         "manifest_sha256": estimator.table.get("manifest_sha256"),
                         "source_sha256": estimator.table.get("source_sha256"),
                         "coverage": estimator.table.get("coverage"),
                         "fit_performed": False, "future_runtime_events_used": False},
        "cross_log_metrics_audit": metrics_audit,
        "sha256": {str(path.resolve()): file_hash(path) for path in input_paths},
    }
    return audit, lookups, replay


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--growth-table", type=Path, required=True)
    parser.add_argument("--development-manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--allow-unfrozen", action="store_true")
    parser.add_argument("--require-feedback-windows", type=int, default=0)
    parser.add_argument("--require-k-changes", type=int, default=0)
    parser.add_argument("--check-metrics", action="store_true")
    args = parser.parse_args(argv)
    try:
        audit, lookups, replay = audit_run(
            args.run, args.growth_table, args.development_manifest,
            allow_unfrozen=args.allow_unfrozen, require_feedback_windows=args.require_feedback_windows,
            require_k_changes=args.require_k_changes, check_metrics=args.check_metrics,
        )
        args.output.mkdir(parents=True, exist_ok=False)
        (args.output / "audit.json").write_text(json.dumps(audit, indent=2, sort_keys=True, allow_nan=False) + "\n")
        for name, rows in (("growth-lookups.jsonl", lookups), ("controller-replay.jsonl", replay)):
            (args.output / name).write_text("".join(json.dumps(row, sort_keys=True, allow_nan=False) + "\n" for row in rows))
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.error(str(error))
    print(json.dumps({"valid": audit["valid"], "coverage": audit["coverage"], "errors": audit["errors"],
                      "output": str(args.output)}, indent=2))
    return 0 if audit["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
