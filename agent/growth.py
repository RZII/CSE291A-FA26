"""Development-only context growth estimates; runtime lookups never read traces.

Repeated runs contribute one conservative maximum per task and step. Only
complete answered trajectories with usable input counts enter the estimates.
These are scheduling estimates, not measurements of resident KV or free memory.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path


SCHEMA_VERSION = 1
QUANTILE = 0.9
DEFAULT_FALLBACK_TOKENS = 32768
REQUEST_EVENTS = {"request_prepared", "request_sent", "request_end", "request_error"}


def _tokens(value):
    return type(value) is int and value >= 0


def _canonical_sha256(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def nearest_rank(values, quantile=QUANTILE):
    """Nearest-rank quantile across independent task identities, never repeats."""
    if not values or not 0 < quantile <= 1:
        raise ValueError("quantile requires nonempty values and 0 < quantile <= 1")
    ordered = sorted(values)
    return ordered[math.ceil(quantile * len(ordered)) - 1]


def _manifest_tasks(manifest, allow_unfrozen):
    if manifest.get("partition") != "development":
        raise ValueError("growth fitting requires partition=development")
    if manifest.get("frozen") is not True and not allow_unfrozen:
        raise ValueError("development manifest is not frozen; explicitly allow an unfrozen pilot")
    rows = manifest.get("tasks")
    if not isinstance(rows, list) or not rows:
        raise ValueError("development manifest needs a nonempty task allowlist")
    tasks = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid development task row")
        task_id, task_type = row.get("task_id"), row.get("task_type")
        if not isinstance(task_id, str) or not task_id or not isinstance(task_type, str) or not task_type:
            raise ValueError("development tasks require task_id and task_type")
        if task_id in tasks:
            raise ValueError(f"duplicate development task identity: {task_id}")
        tasks[task_id] = task_type
    return tasks


def _estimate(values, minimum_samples, fallback):
    values = list(values)
    observed = nearest_rank(values) if values else None
    sufficient = len(values) >= minimum_samples
    return {
        "tokens": observed if sufficient else max([fallback, *values]),
        "observed_p90_tokens": observed,
        "sample_count": len(values),
        "source": "development_p90" if sufficient else "conservative_fallback",
        "reason": "sufficient_unique_tasks" if sufficient else "insufficient_unique_tasks",
    }


def _request_identity_problem(rows):
    """Do not stitch different or duplicated requests into a complete step.

    Older development traces can omit request IDs entirely. Once a step has an
    ID, every recorded request event for that step must carry the same nonempty
    ID, and another step must not reuse it.
    """
    steps = defaultdict(list)
    for row in rows:
        if row.get("event") in REQUEST_EVENTS and _tokens(row.get("step")) and row["step"] > 0:
            steps[row["step"]].append(row)
    prior_ids = set()
    for events in steps.values():
        if any(count > 1 for count in Counter(row["event"] for row in events).values()):
            return "duplicate_request_events"
        identities = [row.get("request_id") for row in events]
        if all(value is None for value in identities):
            continue
        if any(not isinstance(value, str) or not value for value in identities):
            return "invalid_request_identity"
        if len(set(identities)) != 1 or identities[0] in prior_ids:
            return "request_identity_mismatch"
        prior_ids.add(identities[0])
    return None


def build_growth_table(manifest, event_sources, *, minimum_samples=5,
                       fallback_initial_tokens=DEFAULT_FALLBACK_TOKENS,
                       fallback_growth_tokens=DEFAULT_FALLBACK_TOKENS,
                       allow_unfrozen=False, manifest_sha256=None, source_sha256=None):
    """Fit an auditable table from explicit event files and a development allowlist.

    ``event_sources`` maps file labels to parsed JSONL rows. No directories or
    task datasets are searched. Unknown task IDs or conflicting types fail the
    whole fit before any estimates are produced. Raw prompts are never emitted.
    """
    if type(minimum_samples) is not int or minimum_samples < 1:
        raise ValueError("minimum_samples must be a positive integer")
    if not _tokens(fallback_initial_tokens) or not _tokens(fallback_growth_tokens):
        raise ValueError("fallback token counts must be nonnegative integers")
    tasks = _manifest_tasks(manifest, allow_unfrozen)
    if not isinstance(event_sources, dict) or not event_sources:
        raise ValueError("supply explicit development event sources")
    grouped = defaultdict(list)
    source_counts = {}
    missing_count_events = 0
    for source, rows in event_sources.items():
        if not isinstance(source, str) or not isinstance(rows, list):
            raise ValueError("event_sources must map names to lists of events")
        source_counts[source] = len(rows)
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"non-object event in {source}")
            task_id = row.get("task_id")
            if task_id is None:
                if row.get("event") in REQUEST_EVENTS | {"task_start", "task_end"}:
                    raise ValueError(f"task event lacks identity in {source}")
                continue
            if task_id not in tasks:
                raise ValueError(f"task outside development allowlist: {task_id}")
            if row.get("task_type") is not None and row["task_type"] != tasks[task_id]:
                raise ValueError(f"task type conflicts with development manifest: {task_id}")
            run_id = row.get("run_id", "")
            if not isinstance(run_id, str):
                raise ValueError(f"invalid run_id in {source}")
            grouped[(source, run_id, task_id)].append(row)

    initials = defaultdict(dict)
    growth = defaultdict(lambda: defaultdict(dict))
    exclusions = Counter()
    usable_executions = 0
    observed_tasks = set()
    eligible_tasks = set()
    eligible_runs = set()
    terminal_statuses = Counter()
    decode_limit_fallback_steps = 0
    executions_with_decode_limit_fallback = 0
    for (source_name, run_name, task_id), rows in grouped.items():
        observed_tasks.add(task_id)
        terminals = [row for row in rows if row.get("event") == "task_end"]
        starts = [row for row in rows if row.get("event") == "task_start"]
        if len(terminals) != 1 or len(starts) != 1:
            exclusions["missing_or_duplicate_task_boundaries"] += 1
            continue
        terminal = terminals[0]
        terminal_statuses[str(terminal.get("status", "unknown"))] += 1
        if terminal.get("status") != "answered":
            exclusions[f"terminal_{terminal.get('status', 'unknown')}"] += 1
            continue
        if any(row.get("event") == "request_error" for row in rows):
            exclusions["request_error"] += 1
            continue
        identity_problem = _request_identity_problem(rows)
        if identity_problem:
            exclusions[identity_problem] += 1
            continue
        prepared, ended, generated, output_limits = {}, {}, {}, {}
        expected, completed_steps = set(), set()
        for row in rows:
            name, step = row.get("event"), row.get("step")
            if name not in REQUEST_EVENTS:
                continue
            if type(step) is not int or step < 1:
                expected.add(None)
                continue
            expected.add(step)
            if _tokens(row.get("output_token_limit")):
                output_limits[step] = max(output_limits.get(step, 0), row["output_token_limit"])
            if name == "request_end":
                completed_steps.add(step)
                timing = row.get("timings")
                decoded = row.get("predicted_n")
                if not _tokens(decoded) and isinstance(timing, dict):
                    decoded = timing.get("predicted_n")
                if _tokens(decoded):
                    generated[step] = max(generated.get(step, 0), decoded)
            count = None
            if name == "request_prepared":
                if _tokens(row.get("input_tokens")):
                    count = row["input_tokens"]
                else:
                    missing_count_events += 1
            elif name == "request_end":
                timing = row.get("timings")
                if (isinstance(timing, dict) and _tokens(timing.get("cache_n"))
                        and _tokens(timing.get("prompt_n"))):
                    count = timing["cache_n"] + timing["prompt_n"]
                else:
                    missing_count_events += 1
            if count is not None:
                destination = prepared if name == "request_prepared" else ended
                destination[step] = max(destination.get(step, 0), count)
        counts = {step: prepared.get(step, ended.get(step)) for step in expected}
        declared_steps = terminal.get("steps")
        if (not expected or None in expected or completed_steps != expected
                or any(value is None for value in counts.values())
                or expected != set(range(1, max(expected) + 1))
                or (declared_steps is not None and declared_steps != len(expected))):
            exclusions["incomplete_input_counts"] += 1
            continue
        missing_decode = expected - generated.keys()
        if any(step not in output_limits for step in missing_decode):
            exclusions["incomplete_decode_counts"] += 1
            continue
        if missing_decode:
            decode_limit_fallback_steps += len(missing_decode)
            executions_with_decode_limit_fallback += 1
            for step in missing_decode:
                generated[step] = output_limits[step]
        usable_executions += 1
        eligible_tasks.add(task_id)
        eligible_runs.add((source_name, run_name))
        task_type = tasks[task_id]
        initials[task_type][task_id] = max(initials[task_type].get(task_id, 0), counts[1])
        steps = sorted(counts)
        future_peak = 0
        for step in reversed(steps):
            # The final response is part of the task's context even when no
            # subsequent request sends it. A recorded output cap is the
            # conservative replacement for a missing actual decode counter.
            future_peak = max(future_peak, counts[step] + generated[step])
            remaining = max(0, future_peak - counts[step])
            prior = growth[task_type][step].get(task_id, 0)
            growth[task_type][step][task_id] = max(prior, remaining)

    estimates = {}
    for task_type in sorted(set(tasks.values())):
        estimates[task_type] = {
            "initial": _estimate(initials[task_type].values(), minimum_samples, fallback_initial_tokens),
            "steps": {str(step): _estimate(values.values(), minimum_samples, fallback_growth_tokens)
                      for step, values in sorted(growth[task_type].items())},
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "development-context-growth",
        "partition": "development",
        "manifest_frozen": manifest.get("frozen") is True,
        "pilot_only": manifest.get("frozen") is not True,
        "quantile": QUANTILE,
        "quantile_method": "nearest_rank_ceil",
        "growth_metric": "peak_observed_or_output_bounded_context_minus_current_input",
        "decode_count_method": "request_end_predicted_n_else_timings_predicted_n_else_recorded_output_limit",
        "repeat_aggregation": "maximum_per_unique_task_and_step_before_quantile",
        "minimum_samples": minimum_samples,
        "fallback_initial_tokens": fallback_initial_tokens,
        "fallback_growth_tokens": fallback_growth_tokens,
        "fallback_rationale": (
            "Explicit conservative scheduling reserve for unknown types/steps or insufficient "
            "unique completed development tasks; raised to any larger observed value. "
            "It is not a bound on future growth or allocator free memory."
        ),
        "manifest_sha256": manifest_sha256 or _canonical_sha256(manifest),
        "source_sha256": {name: (source_sha256 or {}).get(name, _canonical_sha256(rows))
                          for name, rows in event_sources.items()},
        "source_event_counts": source_counts,
        "coverage": {
            "allowlisted_unique_tasks": len(tasks),
            "observed_unique_tasks": len(observed_tasks),
            "eligible_unique_tasks": len(eligible_tasks),
            "observed_executions": len(grouped),
            "eligible_executions": usable_executions,
            "excluded_executions": len(grouped) - usable_executions,
            "observed_runs": len({(source, run) for source, run, _ in grouped}),
            "eligible_runs": len(eligible_runs),
            "eligible_task_ids_sha256": _canonical_sha256(sorted(eligible_tasks)),
            "terminal_status_counts": dict(sorted(terminal_statuses.items())),
            "eligible_unique_tasks_by_type": {
                kind: sum(tasks[task_id] == kind for task_id in eligible_tasks)
                for kind in sorted(set(tasks.values()))
            },
            "exclusion_reasons": dict(sorted(exclusions.items())),
            "missing_or_invalid_count_events": missing_count_events,
            "decode_output_limit_fallback_steps": decode_limit_fallback_steps,
            "executions_with_decode_output_limit_fallback": executions_with_decode_limit_fallback,
        },
        "estimates": estimates,
    }


class GrowthEstimator:
    """Runtime adapter backed solely by a precomputed development table."""

    def __init__(self, table):
        if (not isinstance(table, dict) or table.get("schema_version") != SCHEMA_VERSION
                or table.get("kind") != "development-context-growth"
                or table.get("partition") != "development"):
            raise ValueError("unsupported development growth table")
        for key in ("fallback_initial_tokens", "fallback_growth_tokens"):
            if not _tokens(table.get(key)):
                raise ValueError(f"invalid {key}")
        if type(table.get("minimum_samples")) is not int or table["minimum_samples"] < 1:
            raise ValueError("invalid minimum_samples")
        if not isinstance(table.get("estimates"), dict):
            raise ValueError("invalid growth estimates")
        for task_type, values in table["estimates"].items():
            if (not isinstance(task_type, str) or not task_type or not isinstance(values, dict)
                    or not isinstance(values.get("steps"), dict)):
                raise ValueError("invalid task-type estimates")
            for step in values["steps"]:
                if not isinstance(step, str) or not step.isdecimal() or int(step) < 1 or str(int(step)) != step:
                    raise ValueError("invalid growth step key")
            for estimate in [values.get("initial"), *values["steps"].values()]:
                if (not isinstance(estimate, dict) or not _tokens(estimate.get("tokens"))
                        or not _tokens(estimate.get("sample_count"))
                        or not isinstance(estimate.get("reason"), str) or not estimate["reason"]
                        or estimate.get("source") not in {"development_p90", "conservative_fallback"}):
                    raise ValueError("invalid context estimate")
                if (estimate["source"] == "development_p90"
                        and estimate["sample_count"] < table["minimum_samples"]):
                    raise ValueError("p90 estimate lacks minimum unique-task support")
        # Detach from the caller's mutable object. No raw events are retained.
        self.table = json.loads(json.dumps(table))

    @classmethod
    def load(cls, path):
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def lookup(self, task_type, step=1, current_context_tokens=None):
        if type(step) is not int or step < 1:
            raise ValueError("step must be a positive integer")
        if current_context_tokens is not None and not _tokens(current_context_tokens):
            raise ValueError("current_context_tokens must be a nonnegative integer or None")
        values = self.table["estimates"].get(task_type, {})
        initial = values.get("initial", {
            "tokens": self.table["fallback_initial_tokens"], "sample_count": 0,
            "source": "conservative_fallback", "reason": "unknown_task_type",
        })
        growth = values.get("steps", {}).get(str(step), {
            "tokens": self.table["fallback_growth_tokens"], "sample_count": 0,
            "source": "conservative_fallback",
            "reason": "unknown_step" if values else "unknown_task_type",
        })
        context = initial["tokens"] if current_context_tokens is None else current_context_tokens
        return {
            "task_type": task_type, "step": step,
            "initial_tokens": initial["tokens"], "growth_tokens": growth["tokens"],
            "initial_source": initial["source"], "growth_source": growth["source"],
            "initial_reason": initial["reason"], "growth_reason": growth["reason"],
            "initial_sample_count": initial["sample_count"], "sample_count": growth["sample_count"],
            "current_context_tokens": current_context_tokens,
            "estimated_working_set_tokens": context + growth["tokens"],
            "pilot_only": self.table.get("pilot_only", False),
        }
