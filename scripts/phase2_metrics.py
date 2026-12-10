"""Rebuild Phase 2 measurements and check completeness from run artifacts."""

import argparse
import csv
import hashlib
import json
import math
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace

from scripts import cache_transfers
from scripts.phase2_plan import ELASTIC_GATE, SHARED_GROWTH_GATE

STATUSES = {"completed", "failed", "timeout", "rejected", "cancelled"}
REQUEST_TERMINALS = {"request_end", "request_error", "request_cancel", "request_cancelled"}
TASK_TYPES = {"gsm8k", "hotpotqa", "longqa"}
TASK_LIFECYCLE = {"task_arrival", "task_start", "task_terminal", "open_loop_run_start",
                  "open_loop_task_arrival", "open_loop_task_start", "open_loop_task_terminal",
                  "open_loop_run_end", "run_start", "run_end"}
METRICS = {
    "memory.jsonl": {"rss_mb": "host_rss_peak_mib", "footprint_mb": "host_footprint_peak_mib",
                     "sys_available_mb": "host_available_min_mib", "kv_tokens": "slot_tokens_peak",
                     "active_slot_tokens": "active_slot_tokens_peak", "idle_slot_tokens": "idle_slot_tokens_peak",
                     "slots_busy": "slots_busy_peak", "requests_processing": "backend_processing_peak",
                     "requests_deferred": "backend_deferred_peak", "n_tokens_max": "sequence_tokens_high_watermark"},
    "gpu.jsonl": {"gpu_mem_used_mb": "gpu_peak_mib", "proc_gpu_mem_mb": "server_gpu_peak_mib",
                  "gpu_mem_total_mb": "gpu_capacity_mib", "gpu_util": "gpu_utilization_peak_pct"},
}
CLOCK_TOLERANCE_S = 0.02  # Different processes using wall time for request joins.


def number(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def nonnegative(value):
    return number(value) and value >= 0


def mapping(value):
    return value if isinstance(value, dict) else {}


def digest(obj):
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def read_object(path, errors, *, required=True):
    try:
        with path.open(encoding="utf-8") as stream:
            obj = json.load(stream)
        if not isinstance(obj, dict):
            raise ValueError("expected a JSON object")
        return obj
    except (OSError, ValueError) as error:
        if required or path.exists():
            errors.append(f"{path.name}: {error}")
        return {}


def read_rows(path, errors, *, required=True):
    rows = []
    if not path.exists() and not required:
        return rows
    try:
        with path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("expected a JSON object")
                    rows.append(row)
                except ValueError as error:
                    errors.append(f"{path.name}:{line_number}: {error}")
    except (OSError, UnicodeError) as error:
        errors.append(f"{path.name}: {error}")
    return rows


def distribution(values):
    values = sorted(value for value in values if number(value))
    if not values:
        return dict(n=0, mean=None, p50=None, p95=None, max=None)
    index = (len(values) - 1) * 0.95
    lo = math.floor(index)
    hi = math.ceil(index)
    return dict(n=len(values), mean=statistics.mean(values), p50=statistics.median(values),
                p95=values[lo] + (values[hi] - values[lo]) * (index - lo), max=values[-1])


def duration(end, start):
    if number(start) and number(end) and end >= start:
        return end - start
    return None


def validate_trace(trace, effective, errors):
    tasks = {}
    if trace.get("version") != 1 or type(trace.get("seed")) is not int:
        errors.append("trace.json: expected version 1 and an integer seed")
    records = trace.get("tasks")
    if not isinstance(records, list) or not records:
        errors.append("trace.json: tasks must be a nonempty list")
        return tasks
    try:
        hash_value = digest({key: value for key, value in trace.items() if key != "trace_sha256"})
    except (TypeError, ValueError):
        hash_value = None
    if not hash_value or trace.get("trace_sha256") != hash_value:
        errors.append("trace.json: stable hash does not match its contents")
    comparison = effective.get("comparison")
    if not isinstance(comparison, dict) or not hash_value or comparison.get("trace_sha256") != hash_value:
        errors.append("effective.json: comparison.trace_sha256 does not match the actual trace")
    previous = -1
    for row in records:
        if not isinstance(row, dict):
            errors.append("trace.json: invalid task entry")
            continue
        task_id = row.get("task_id")
        arrival_s = row.get("arrival_s")
        if (not isinstance(task_id, str) or not task_id or not isinstance(row.get("task_type"), str)
                or row["task_type"] not in TASK_TYPES or not nonnegative(arrival_s)):
            errors.append(f"trace.json: invalid scheduled task {task_id!r}")
            continue
        if task_id in tasks:
            errors.append(f"trace.json: duplicate task ID {task_id}")
            continue
        if arrival_s < previous:
            errors.append(f"trace.json: task {task_id} is out of arrival order")
        previous = arrival_s
        tasks[task_id] = row
    return tasks


def task_lifecycle(events, planned, errors):
    runs = defaultdict(list)
    observations = defaultdict(lambda: defaultdict(list))
    for e in events:
        event = e.get("event")
        if event not in TASK_LIFECYCLE or not number(e.get("elapsed_s")):
            continue  # The original run_task task_start event uses wall time only.
        event = event.removeprefix("open_loop_")
        if event in {"run_start", "run_end"}:
            runs[event].append(e)
            continue
        task_id = e.get("task_id")
        if not isinstance(task_id, str) or task_id not in planned:
            errors.append(f"events.jsonl: undeclared task in {event}: {task_id!r}")
            continue
        observations[task_id][event].append(e)
    for name in ("run_start", "run_end"):
        if len(runs[name]) != 1:
            errors.append(f"events.jsonl: expected exactly one {name}")
    start_event = (runs["run_start"] or [{}])[0]
    end_event = (runs["run_end"] or [{}])[0]
    if end_event.get("interrupted") or end_event.get("cancelled") or end_event.get("aborted"):
        errors.append("runner reported interruption before normal completion")
    if (number(start_event.get("elapsed_s")) and number(end_event.get("elapsed_s"))
            and end_event["elapsed_s"] < start_event["elapsed_s"]):
        errors.append("run_end precedes run_start")
    rows = []
    for task_id, plan in planned.items():
        obs = observations[task_id]
        row = {**plan, "status": None, "answered": None, "correct": None, "agent_id": None,
               "arrived_s": None, "started_s": None, "terminal_s": None,
               "end_to_end_s": None, "admission_wait_s": None, "waiting_until_exit_s": None}
        for name, field in (("task_arrival", "arrived_s"), ("task_start", "started_s"),
                            ("task_terminal", "terminal_s")):
            records = obs[name]
            min_records = int(name != "task_start")
            if not min_records <= len(records) <= 1:
                errors.append(f"{task_id}: expected {'zero or one' if not min_records else 'one'} {name}, got {len(records)}")
            if not records:
                continue
            e = records[0]
            row[field] = e.get("elapsed_s")
            if (e.get("task_type") != plan["task_type"] or not number(e.get("arrival_s"))
                    or not math.isclose(e["arrival_s"], plan["arrival_s"], abs_tol=1e-9, rel_tol=0)):
                errors.append(f"{task_id}: {name} changes the planned type or arrival time")
            if number(row[field]) and row[field] < plan["arrival_s"] - 1e-6:
                errors.append(f"{task_id}: {name} precedes planned arrival")
            if number(end_event.get("elapsed_s")) and row[field] > end_event["elapsed_s"] + 1e-6:
                errors.append(f"{task_id}: {name} follows run_end")
            if name == "task_start":
                row["agent_id"] = e.get("agent_id")
                if not row["agent_id"]:
                    errors.append(f"{task_id}: task_start lacks agent_id")
            if name == "task_terminal":
                status, answered, correct = (e.get(key) for key in ("status", "answered", "correct"))
                row.update(status=status, answered=answered, correct=correct,
                           agent_status=e.get("agent_status"), reason=e.get("reason"))
                if (not isinstance(status, str) or status not in STATUSES or type(answered) is not bool
                        or correct is not None and type(correct) is not bool or correct is True and not answered):
                    errors.append(f"{task_id}: invalid task terminal state or scoring")
                if row["agent_id"] != e.get("agent_id"):
                    errors.append(f"{task_id}: started and terminal agent IDs differ")
        timestamps = [row[field] for field in ("arrived_s", "started_s", "terminal_s") if number(row[field])]
        if timestamps != sorted(timestamps):
            errors.append(f"{task_id}: task lifecycle timestamps out of order")
        if not row["agent_id"] and (row["status"] in ("completed", "failed") or row["answered"] is True):
            errors.append(f"{task_id}: terminal outcome requires a task start")
        if row["agent_id"] and row["status"] == "rejected":
            errors.append(f"{task_id}: rejected task had already started")
        row["end_to_end_s"] = duration(row["terminal_s"], row["arrival_s"])
        row["admission_wait_s"] = duration(row["started_s"], row["arrival_s"])
        exit_s = row["started_s"] if row["started_s"] is not None else row["terminal_s"]
        row["waiting_until_exit_s"] = duration(exit_s, row["arrival_s"])
        rows.append(row)
    return rows, start_event, end_event


def verify_grades(events, tasks, errors):
    original = defaultdict(list)
    for e in events:
        if e.get("event") == "task_end" and isinstance(e.get("task_id"), str):
            original[e["task_id"]].append(e)
    for row in tasks:
        task_id = row["task_id"]
        evidence = original[task_id]
        if len(evidence) > 1:
            errors.append(f"{task_id}: multiple original task_end records")
        if row["answered"] is True:
            if len(evidence) != 1:
                errors.append(f"{task_id}: answered task has no unique original scoring record")
            elif type(row["correct"]) is not bool or evidence[0].get("correct") is not row["correct"]:
                errors.append(f"{task_id}: original grade differs from terminal grade")
        elif (len(evidence) == 1 and evidence[0].get("correct") is True
              and not (row["status"] == "timeout" and row.get("reason") == "task_deadline")):
            errors.append(f"{task_id}: original grade reports an unaccounted correct answer")


def verify_runtime_and_scoring(run_dir, effective, trace, tasks, errors):
    real = effective.get("mode") == "gpu"
    recorded = read_object(run_dir / "config.json", errors, required=real)
    experiment = read_object(run_dir / "experiment.json", errors, required=real)
    comparison = mapping(effective.get("comparison"))
    if recorded:
        actual = {key: recorded.get(key) for key in ("llm", "agent", "tools", "tasks")}
        if isinstance(actual["llm"], dict):
            actual["llm"] = {k: v for k, v in actual["llm"].items() if k != "base_url"}
        if (actual != comparison.get("agent_config") or recorded.get("trace_sha256") != trace.get("trace_sha256")
                or recorded.get("seed") != trace.get("seed")):
            errors.append("config.json: actual runner settings or trace differ from effective configuration")
        resource = mapping(comparison.get("resource"))
        if "agents" in mapping(effective.get("parameters")):
            resource = resource | {"agents": effective["parameters"]["agents"]}
        for config_key, resource_key in (("max_active_tasks", "agents"), ("task_queue_capacity", "task_queue_capacity")):
            if resource_key in resource and recorded.get(config_key) != resource[resource_key]:
                errors.append(f"config.json: actual {config_key} differs from configured limit")
        task_gate_component = mapping(mapping(effective.get("components")).get("task_gate"))
        gate_factory = (task_gate_component.get("factory")
                        if effective.get("group") in ("working-set", "agentgate") else None)
        if recorded.get("task_gate") != gate_factory:
            errors.append("config.json: active task gate differs from effective group")
        if gate_factory and mapping(recorded.get("task_gate_config")).get("working_set_budget") != (
                mapping(effective.get("parameters")).get("working_set_budget")):
            errors.append("config.json: task working-set budget differs")
        for key in ("backfill_window", "backfill_max_skips"):
            if recorded.get(key, 0) != mapping(effective.get("parameters")).get(key, 0):
                errors.append(f"config.json: task admission {key} differs")
    if experiment:
        if experiment.get("runner_exit_code") != 0 or not number(experiment.get("finished")):
            errors.append("experiment.json: finished, successful runner required")
        params = mapping(mapping(experiment.get("condition")).get("params"))
        for key in ("k", "policy"):
            if params.get(key) != effective.get(key):
                errors.append(f"experiment.json: scheduler {key} differs from effective policy")
        if ("--adaptive-k" in (experiment.get("scheduler_cmd") or [])) != (
                effective.get("group") in {"agentgate", "adaptive-k"}):
            errors.append("experiment.json: adaptive request controller differs from effective group")
        for key, value in mapping(effective.get("parameters")).items():
            if params.get(key) != value:
                errors.append(f"experiment.json: actual policy parameter {key} differs")
        retain = mapping(effective.get("parameters")).get("retain_idle_slots", False)
        if type(retain) is not bool or (experiment.get("llama_cmd") or []).count("--no-cache-idle-slots") != int(retain):
            errors.append("experiment.json: retain_idle_slots differs from the runtime launch flag")
        unified = mapping(effective.get("parameters")).get("kv_unified", True)
        if type(unified) is not bool or ("-no-kvu" in (experiment.get("llama_cmd") or [])) == unified:
            errors.append("experiment.json: kv_unified differs from the runtime launch flag")
    if real:
        runtime = mapping(effective.get("runtime"))
        pins = mapping(comparison.get("pins"))
        verified = mapping(runtime.get("runtime_verified"))
        # 一个组可以在自己的参数里改写 slot 数和 KV 总量（slot_pilot 的独立 slot 组）。
        chosen = mapping(comparison.get("resource")) | {
            key: value for key, value in mapping(effective.get("parameters")).items() if key in ("np", "ctx")}
        for key in ("model_sha256", "llama_version", "props", "runtime_verified", "source_base_commit",
                    "gpu", "python_version", "os_platform"):
            if not runtime.get(key) or runtime[key] != experiment.get(key):
                errors.append(f"effective.json: missing or mismatched actual runtime.{key}")
        if (runtime.get("model_sha256") != pins.get("model_sha256")
                or runtime.get("source_base_commit") != pins.get("project_commit")):
            errors.append("effective.json: actual model or project commit differs from pins")
        if (verified.get("shared_kv_context_tokens") != chosen.get("ctx")
                or verified.get("slots") != chosen.get("np")
                or verified.get("cache_ram_mib") != chosen.get("cache_ram")
                or verified.get("gguf_file_type") != "Q8_0" or not verified.get("chat_template_example_sha256")):
            errors.append("effective.json: incomplete or mismatched loaded GPU/KV/cache/template configuration")
    answered = [row for row in tasks if row.get("answered") is True]
    if not recorded or not answered:
        return
    try:
        from agent.arrival_trace import ArrivalTrace
        from agent.tasks import grade

        originals = ArrivalTrace.load(run_dir / "trace.json").resolve_tasks()
        for row in answered:
            task_id = row["task_id"]
            evidence = read_object(run_dir / "trajectories" / f"{task_id}.json", errors)
            if not evidence:
                continue
            answer = evidence.get("final_answer")
            if (evidence.get("task_id") != task_id or evidence.get("agent_id") != row["agent_id"]
                    or evidence.get("status") != "answered" or not isinstance(answer, str) or not answer.strip()):
                errors.append(f"{task_id}: missing or invalid final answer in trajectory")
                continue
            scored = grade(originals[task_id], SimpleNamespace(status="answered", final_answer=answer))
            if scored["correct"] is not row["correct"] or scored != evidence.get("grade"):
                errors.append(f"{task_id}: independent grading disagrees with recorded answer outcome")
    except (OSError, KeyError, TypeError, ValueError) as error:
        errors.append(f"cannot independently rescore original tasks: {error}")


def audit_requests(events, scheduler, tasks, drain, effective, errors, warnings):
    agent_rows = defaultdict(lambda: defaultdict(list))
    scheduler_rows = {}
    for e in events:
        name = e.get("event")
        if name in REQUEST_TERMINALS or name in {"request_sent", "request_prepared", "first_token", "request_start"}:
            request_id = e.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                errors.append(f"events.jsonl: {name} lacks request_id")
                continue
            agent_rows[request_id][name].append(e)
    for row in scheduler:
        request_id = row.get("request_id")
        if not isinstance(request_id, str) or not request_id or request_id in scheduler_rows:
            errors.append(f"scheduler.jsonl: missing or duplicate request ID {request_id!r}")
            continue
        expected_policy = effective.get("policy")
        if expected_policy and (row.get("policy") is not None or effective.get("mode") == "gpu"):
            if row.get("policy") != expected_policy or row.get("k") != effective.get("k"):
                errors.append(f"{request_id}: scheduler log reports a different policy or initial K")
        scheduler_rows[request_id] = row
    unaccepted = drain.get("unmatched_cancelled_request_ids") or []
    if not isinstance(unaccepted, list) or any(not isinstance(rid, str) for rid in unaccepted):
        errors.append("drain.json: invalid unmatched_cancelled_request_ids")
        unaccepted = []
    task_by_id = {task["task_id"]: task for task in tasks}
    result = []
    for rid in sorted(agent_rows.keys() | scheduler_rows.keys()):
        inputs = agent_rows[rid]
        sched = scheduler_rows.get(rid)
        sent = inputs["request_sent"]
        terminals = [event for kind in REQUEST_TERMINALS for event in inputs[kind]]
        identity = ((sent or terminals or [sched or {}])[0])
        task_id = identity.get("task_id")
        task = task_by_id.get(task_id) if isinstance(task_id, str) else None
        if not task or not task["agent_id"]:
            errors.append(f"{rid}: request task_id {task_id!r} does not identify a started task")
        cancelled = len(terminals) == 1 and terminals[0]["event"] in {"request_cancel", "request_cancelled"}
        if len(sent) != 1:
            errors.append(f"{rid}: expected a unique request_sent")
        if len(terminals) != 1:
            errors.append(f"{rid}: expected a unique client request terminal, got {len(terminals)}")
        if signaled_without_acceptance := (rid in unaccepted and cancelled):
            if sched is not None:
                errors.append(f"{rid}: cancellation was classified as unaccepted despite a scheduler record")
        if sched is None and not signaled_without_acceptance:
            if cancelled and (drain.get("verified_idle") is True or drain.get("idle") is True):
                warnings.append(f"{rid}: cancelled before a scheduler record could be confirmed; backend drained")
            elif cancelled and effective.get("mode") == "fixture":
                warnings.append(f"{rid}: fixture cancellation did not have a scheduler record")
            else:
                errors.append(f"{rid}: request lacks a correlated scheduler record")
        terminal = terminals[0] if terminals else {}
        sent_row = sent[0] if sent else {}
        for event in [event for values in inputs.values() for event in values] + ([sched] if sched else []):
            if any(str(event.get(key)) != str(identity.get(key)) for key in ("run_id", "task_id", "agent_id", "step")):
                errors.append(f"{rid}: inconsistent request identity")
                break
        if task and identity.get("agent_id") != task["agent_id"]:
            errors.append(f"{rid}: request agent_id differs from task admission")
        if sent_row and terminal and duration(terminal.get("ts"), sent_row.get("ts")) is None:
            errors.append(f"{rid}: missing or incompatible client timestamps")
        prepared = inputs["request_prepared"]
        first = inputs["first_token"]
        for part in (prepared, first, inputs["request_start"]):
            if len(part) > 1:
                errors.append(f"{rid}: duplicate {part[0]['event']}")
        if sched:
            backend_start = sched.get("model_started_unix_s")
            sched_received = sched.get("timestamp_unix_s")
            if number(sched_received) and number(sent_row.get("ts")) and sched_received + CLOCK_TOLERANCE_S < sent_row["ts"]:
                errors.append(f"{rid}: scheduler receive precedes client send")
            if (number(backend_start) and number(sched_received)
                    and backend_start + CLOCK_TOLERANCE_S < sched_received):
                errors.append(f"{rid}: backend start precedes scheduler receive")
            for field in ("queue_ms", "model_request_ms", "total_ms"):
                if sched.get(field) is not None and not nonnegative(sched[field]):
                    errors.append(f"{rid}: invalid scheduler {field}")
        sched = sched or {}
        timing = terminal.get("timings") if isinstance(terminal.get("timings"), dict) else {}
        config = effective.get("comparison", {})
        agent_config = config.get("agent_config", {}) if isinstance(config, dict) else {}
        llm_config = agent_config.get("llm", {}) if isinstance(agent_config, dict) else {}
        limit = llm_config.get("max_tokens") if isinstance(llm_config, dict) else None
        request_limit = sent_row.get("max_output_tokens")
        if request_limit is None and prepared:
            request_limit = prepared[0].get("output_token_limit", prepared[0].get("max_output_tokens"))
        if request_limit is None:
            request_limit = sched.get("policy_output_reservation_tokens")
        if limit is not None and (request_limit is not None or effective.get("mode") == "gpu") and request_limit != limit:
            errors.append(f"{rid}: observed output limit {request_limit} differs from effective config {limit}")
        row = {"request_id": rid, "task_id": task_id, "task_type": task["task_type"] if task else None,
               "step": identity.get("step"), "terminal_event": terminal.get("event"),
               "kind": terminal.get("kind"), "finish_reason": terminal.get("finish_reason"),
               "sent_unix_s": sent_row.get("ts"), "end_unix_s": terminal.get("ts"),
               "model_started_unix_s": sched.get("model_started_unix_s"),
               "k_current": sched.get("policy_k_at_admit", sched.get("k_current", sched.get("k"))),
               "input_tokens": (prepared or [{}])[0].get("input_tokens", sched.get("policy_prompt_tokens")),
               "count_input_ms": (prepared or [{}])[0].get("count_ms"), "output_token_limit": request_limit,
               "queue_s": sched["queue_ms"] / 1000 if nonnegative(sched.get("queue_ms")) else None,
               "model_service_s": sched["model_request_ms"] / 1000 if nonnegative(sched.get("model_request_ms")) else None,
               "client_request_s": duration(terminal.get("ts"), sent_row.get("ts")),
               "first_token_s": duration((first or [{}])[0].get("ts"), sent_row.get("ts")),
               "request_reservation_tokens": sched.get("policy_reservation_tokens"),
               "active_request_tokens": sched.get("policy_active_tokens_at_admit"),
               "policy_estimate_ms": sched.get("policy_estimate_ms"), "policy_wait_ms": sched.get("policy_wait_ms"),
               "policy_decision_ms": sched.get("policy_decision_ms"),
               "decision_reason": sched.get("policy_reason"), "http_status": sched.get("http_status"),
               "scheduler_error": sched.get("error")}
        for count in ("cache_n", "prompt_n", "predicted_n", "prompt_ms", "predicted_ms"):
            value = timing.get(count, terminal.get(count))
            row[count] = value if nonnegative(value) else None
        result.append(row)
    return result


def attach_tool_times(events, tasks, errors):
    tools = defaultdict(dict)
    by_id = {task["task_id"]: task for task in tasks}
    for e in events:
        name = e.get("event")
        if name not in {"tool_start", "tool_end", "tool_cancel", "tool_cancelled"}:
            continue
        task_id, step, call_id = (e.get(key) for key in ("task_id", "step", "call_id"))
        if not isinstance(task_id, str) or task_id not in by_id or not by_id[task_id]["agent_id"]:
            errors.append(f"tool {name} refers to an unknown or unstarted task: {task_id!r}")
            continue
        if (not isinstance(step, (int, str)) or not isinstance(call_id, str) or not call_id
                or not number(e.get("ts"))):
            errors.append(f"{task_id}: tool {name} lacks call_id, step or timestamp")
            continue
        role = "start" if name == "tool_start" else "end"
        call = tools[(task_id, step, call_id)]
        if role in call:
            errors.append(f"{task_id}: duplicate tool {name} for {call_id}")
        call[role] = e
    observed = defaultdict(list)
    all_started = Counter()
    for (task_id, _, call_id), call in tools.items():
        if "start" not in call:
            errors.append(f"{task_id}: tool call {call_id} has an end without start")
            continue
        all_started[task_id] += 1
        if "end" not in call:
            if by_id[task_id]["status"] not in {"timeout", "cancelled"}:
                errors.append(f"{task_id}: tool call {call_id} missing terminal")
            continue
        wait = duration(call["end"]["ts"], call["start"]["ts"])
        if wait is None:
            errors.append(f"{task_id}: tool call {call_id} ends before it starts")
        elif call["end"]["event"] == "tool_end":
            observed[task_id].append(wait)
    for task in tasks:
        task_id = task["task_id"]
        task["tool_wait_s"] = sum(observed[task_id]) if observed[task_id] else None
        task["tool_calls_observed"] = all_started[task_id]
        task["tool_calls_complete"] = len(observed[task_id])


def task_summary(tasks):
    n = len(tasks)
    statuses = Counter(row["status"] for row in tasks if isinstance(row["status"], str))
    answered = sum(row["answered"] is True for row in tasks)
    correct = sum(row["correct"] is True for row in tasks)
    incorrect = sum(row["answered"] is True and row["correct"] is False for row in tasks)
    started = sum(number(row["started_s"]) for row in tasks)
    counts = {status: statuses[status] for status in sorted(STATUSES)}
    counts.update(offered=n, arrived=sum(number(row["arrived_s"]) for row in tasks),
                  started=started, answered=answered, correct=correct, incorrect=incorrect,
                  missing_terminal=sum(row["status"] not in STATUSES for row in tasks
                                       if isinstance(row["status"], str)) + sum(not isinstance(row["status"], str) for row in tasks))
    counts["completed_without_answer"] = counts["completed"] - answered
    counts["unfinished_or_censored"] = n - counts["completed"]
    counts["noncompletion"] = n - counts["completed"] - counts["missing_terminal"]
    rates = {key: counts[field] / n if n else None for key, field in (
        ("correctness", "correct"), ("completion", "completed"), ("failure", "failed"),
        ("timeout", "timeout"), ("rejection", "rejected"), ("cancellation", "cancelled"),
        ("noncompletion", "noncompletion"), ("answer", "answered"),
    )}
    rates["correct_among_answered"] = correct / answered if answered else None
    latency_fields = ("end_to_end_s", "admission_wait_s", "waiting_until_exit_s", "tool_wait_s",
                      "request_queue_s", "model_service_s")
    latency = {
        label: {key: distribution(row.get(key) for row in eligible) for key in latency_fields}
        for label, eligible in (
            ("all", tasks), ("success", [row for row in tasks if row["status"] == "completed"]),
        )
    }
    return {"counts": counts, "rates": rates, "latency": latency}


def read_resources(run_dir, effective, wall_zero, first_arrival, last_terminal, errors, warnings):
    real = effective.get("mode") == "gpu"
    resources = {}
    for filename, fields in METRICS.items():
        required = real
        rows = read_rows(run_dir / filename, errors, required=required)
        wall_times = [row["ts"] for row in rows if number(row.get("ts"))]
        if len(wall_times) != len(rows):
            errors.append(f"{filename}: sample lacks a finite wall clock timestamp")
        if wall_times != sorted(wall_times):
            errors.append(f"{filename}: samples are out of timestamp order")
        start_s = wall_zero + first_arrival if number(wall_zero) and number(first_arrival) else None
        end_s = wall_zero + last_terminal if number(wall_zero) and number(last_terminal) else None
        measured = [r for r in rows if number(r.get("ts")) and number(start_s) and number(end_s)
                    and start_s <= r["ts"] <= end_s]
        count = len(measured)
        key = filename.removesuffix(".jsonl")
        resources[key + "_samples"] = count
        resources[key + "_total_samples"] = len(rows)
        resources[key + "_sample_interval_s"] = distribution(
            end - start for start, end in zip(wall_times, wall_times[1:]))
        resources[key + "_first_elapsed_s"] = measured[0]["ts"] - wall_zero if measured else None
        resources[key + "_last_elapsed_s"] = measured[-1]["ts"] - wall_zero if measured else None
        if required and not count:
            errors.append(f"{filename}: no resource sample falls within the workload interval")
        for original, renamed in fields.items():
            values = [row[original] for row in measured if nonnegative(row.get(original))]
            aggregate = min if renamed.endswith("_min_mib") else max
            resources[renamed] = aggregate(values) if values else None
            resources[renamed + "_samples"] = len(values)
        if required and count:
            required_field = "host_rss_peak_mib" if key == "memory" else "gpu_peak_mib"
            if resources[required_field] is None:
                errors.append(f"{filename}: {required_field} is unobservable")
            elif resources[required_field + "_samples"] < count:
                warnings.append(f"{filename}: {required_field} has missing values")
            comparison = effective.get("comparison")
            resource_cfg = comparison.get("resource") if isinstance(comparison, dict) else None
            interval = resource_cfg.get("memory_interval_s", resource_cfg.get("sample_interval_s")) if isinstance(resource_cfg, dict) else None
            if number(interval) and interval > 0:
                workload_times = [start_s, *(row["ts"] for row in measured), end_s]
                gap = max(b - a for a, b in zip(workload_times, workload_times[1:]))
                if gap > 3 * interval:
                    warnings.append(f"{filename}: in-run sampling gap {gap:.3f}s exceeds three configured intervals")
        if key == "memory":
            versions = {str(row["kv_tokens_estimator"]) for row in measured if row.get("kv_tokens_estimator") is not None}
            resources["slot_token_estimator"] = ", ".join(sorted(versions)) or None
            if len(versions) > 1:
                errors.append(f"{filename}: slot token estimators changed during one run")
    return resources


def cache_metrics(run_dir, requests):
    long_steps = [r for r in requests if r["task_type"] == "longqa" and str(r["step"]).isdigit()
                  and int(r["step"]) >= 2]
    measured = [r for r in long_steps if number(r["cache_n"]) and number(r["prompt_n"])
                and r["cache_n"] + r["prompt_n"] > 0]
    denominator = sum(r["cache_n"] + r["prompt_n"] for r in measured)
    stats = {key: distribution(r[key] for r in requests) for key in
             ("cache_n", "prompt_n", "predicted_n", "prompt_ms", "predicted_ms")}
    stats.update(long_continuation_requests=len(long_steps), long_continuation_cache_samples=len(measured),
                 long_continuation_weighted_reuse=(sum(r["cache_n"] for r in measured) / denominator
                                                   if denominator else None),
                 switched_or_recomputed_prompt_tokens_unavailable=True)
    server_log = run_dir / "llama.log"
    stats["cache_transfers"] = None
    if server_log.exists():
        with server_log.open(encoding="utf-8", errors="replace") as stream:
            updates = cache_transfers.parse(stream)
        if updates:
            stats["cache_transfers"] = cache_transfers.summarize(updates)
            stats["cache_transfers"]["parsed_update_blocks"] = len(updates)
    return stats


def make_timeline(lifecycle, events, tasks, scheduler, effective, wall_zero):
    rows = []
    unfinished = 0
    task_ids = {row["task_id"] for row in tasks}
    for event in lifecycle:
        name = str(event.get("event")).removeprefix("open_loop_")
        task_id = event.get("task_id")
        if name == "run_start" and number(event.get("elapsed_s")):
            rows.append({"elapsed_s": event["elapsed_s"], "event": name, "unfinished_agents": 0})
        if not isinstance(task_id, str) or task_id not in task_ids or not number(event.get("elapsed_s")):
            continue
        if name == "task_start":
            unfinished += 1
        elif name == "task_terminal" and event.get("agent_id"):
            unfinished -= 1
        else:
            continue
        rows.append({"elapsed_s": event["elapsed_s"], "event": name, "task_id": task_id,
                     "unfinished_agents": unfinished})
    if number(effective.get("k")):
        rows.append({"elapsed_s": 0, "event": "initial_k", "k_current": effective["k"]})
    for event in events:
        aggregate = next((event[key] for key in ("total_working_set_tokens", "active_working_set_tokens")
                          if nonnegative(event.get(key))), None)
        per_task = next((event[key] for key in ("working_set_tokens", "working_set_estimate_tokens",
                                              "working_set_estimate") if nonnegative(event.get(key))), None)
        if aggregate is None and per_task is None:
            continue
        elapsed = event.get("elapsed_s")
        if not number(elapsed) and number(wall_zero) and number(event.get("ts")):
            elapsed = event["ts"] - wall_zero
        if number(elapsed):
            rows.append({"elapsed_s": elapsed, "event": event.get("event"), "task_id": event.get("task_id"),
                         "working_set_tokens": aggregate, "task_working_set_tokens": per_task,
                         "decision_reason": event.get("reason")})
    for request in scheduler:
        signal = mapping(request.get("policy_overflow_signal"))
        signal_feedback = mapping(signal.get("feedback"))
        signal_decision = mapping(signal.get("decision"))
        if number(signal_feedback.get("ts")) and number(wall_zero):
            rows.append({"elapsed_s": signal_feedback["ts"] - wall_zero, "event": "context_overflow_signal",
                         "request_id": request.get("request_id"), "k_current": signal_decision.get("k_current"),
                         "decision_reason": signal_decision.get("reason"), "feedback_window_valid": None})
        reason = request.get("policy_adjustment_reason")
        window = request.get("policy_feedback_window_valid")
        k = request.get("policy_k_current", request.get("k_current"))
        ts = request.get("policy_feedback_ts", request.get("request_finished_unix_s"))
        if not number(ts) and number(request.get("timestamp_unix_s")) and nonnegative(request.get("total_ms")):
            ts = request["timestamp_unix_s"] + request["total_ms"] / 1000
        if number(ts) and number(wall_zero) and (window is not None or reason or number(k)):
            rows.append({"elapsed_s": ts - wall_zero, "event": "request_feedback",
                         "request_id": request.get("request_id"), "k_current": k,
                         "decision_reason": reason, "feedback_window_valid": window})
    return sorted(rows, key=lambda row: row["elapsed_s"])


def policy_metrics(scheduler, requests, timeline, effective, events):
    ks = [row["k_current"] for row in timeline if number(row.get("k_current"))]
    window_values = [row["policy_feedback_window_valid"] for row in scheduler
                     if type(row.get("policy_feedback_window_valid")) is bool]
    adjustment_values = [row["policy_adjustment_reason"] for row in scheduler
                         if isinstance(row.get("policy_adjustment_reason"), str)]
    adjustment_values += [signal["decision"]["reason"] for row in scheduler
                          if (signal := mapping(row.get("policy_overflow_signal")))
                          and isinstance(mapping(signal.get("decision")).get("reason"), str)]
    overflow_ids = {row["request_id"] for row in scheduler if row.get("policy_context_overflow") is True
                    and isinstance(row.get("request_id"), str)}
    overflow_ids.update(row["request_id"] for row in requests if row["kind"] == "context_overflow")
    detectable = any(row["terminal_event"] == "request_end" or isinstance(row["kind"], str)
                     for row in requests) or any(type(row.get("policy_context_overflow")) is bool for row in scheduler)
    state_overheads = [row["decision_ms"] for row in events if "decision_ms" in row and nonnegative(row["decision_ms"])]
    return {
        "k_current": distribution(ks),
        "k_changes": sum(a != b for a, b in zip(ks, ks[1:])) if ks else None,
        "adjustment_reasons": dict(Counter(adjustment_values)) if adjustment_values else None,
        "feedback_windows_observed": len(window_values) if window_values else None,
        "effective_feedback_windows": sum(window_values) if window_values else None,
        "context_overflow_requests": len(overflow_ids) if detectable else None,
        "request_estimation_ms": distribution(row["policy_estimate_ms"] for row in requests),
        "request_admission_wait_ms": distribution(row["policy_wait_ms"] for row in requests),
        "request_decision_ms": distribution(row["policy_decision_ms"] for row in requests),
        "feedback_overhead_ms": distribution(
            [row.get("policy_feedback_ms") for row in scheduler]
            + [mapping(row.get("policy_overflow_signal")).get("duration_ms") for row in scheduler]),
        "task_gate_overhead_ms": distribution(state_overheads),
        "runner_token_count_ms": distribution(row["count_input_ms"] for row in requests),
        "unfinished_agents_peak": max((r["unfinished_agents"] for r in timeline if "unfinished_agents" in r), default=None),
        "working_set_peak_tokens": max((r["working_set_tokens"] for r in timeline
                                        if nonnegative(r.get("working_set_tokens"))), default=None),
        "request_reservation_peak_tokens": max((r["request_reservation_tokens"] for r in requests
                                                if nonnegative(r["request_reservation_tokens"])), default=None),
        "active_request_reservation_peak_tokens": max((r["active_request_tokens"] for r in requests
                                                       if nonnegative(r["active_request_tokens"])), default=None),
    }


def audit_effective_config(effective, tasks, events, errors):
    comparison = effective.get("comparison")
    if not isinstance(comparison, dict):
        return
    if effective.get("mode") not in {"fixture", "gpu"} or effective.get("stage") not in {
        "smoke", "pilot", "development", "tuning", "k-diagnostic", "final",
    }:
        errors.append("effective.json: unknown mode or stage")
    if effective.get("mode") == "gpu":
        for key in ("resource", "agent_config", "pins", "data_sha256", "partition", "environment"):
            if key not in comparison or comparison[key] is None:
                errors.append(f"effective.json: missing comparison.{key}")
    resource = mapping(comparison.get("resource"))
    lag_limit = resource.get("arrival_lag_limit_s")
    if number(lag_limit):
        for task in tasks:
            arrived = task["arrived_s"]
            if number(arrived) and arrived - task["arrival_s"] > lag_limit:
                errors.append(f"{task['task_id']}: actual arrival exceeded the allowed arrival lag")
    if effective.get("stage") == "final":
        if effective.get("mode") != "gpu" or comparison.get("partition") != "test":
            errors.append("final results require GPU measurements and the frozen test partition")
        if not effective.get("freeze_sha256"):
            errors.append("effective.json: final run does not identify frozen inputs")
    if effective.get("stage") == "k-diagnostic" and (
            effective.get("mode") != "gpu" or comparison.get("partition") != "development"):
        errors.append("K diagnostic requires GPU measurements on the development partition")
    if effective.get("profile_pilot") is True and (
            effective.get("stage") != "pilot" or effective.get("mode") != "gpu"
            or comparison.get("partition") != "development" or effective.get("freeze_sha256")
            or not isinstance(effective.get("profile_reference_design_sha256"), str)):
        errors.append("profile pilot requires unfrozen GPU engineering evidence on the development partition")
    agent_cfg = comparison.get("agent_config")
    if not isinstance(agent_cfg, dict):
        return
    timeout_cfg = agent_cfg.get("agent")
    if not isinstance(timeout_cfg, dict):
        return
    timeout = timeout_cfg.get("task_timeout_s")
    if number(timeout) and timeout > 0:
        for task in tasks:
            deadline = task["arrival_s"] + timeout
            if number(task["started_s"]) and task["started_s"] > deadline + 1e-6:
                errors.append(f"{task['task_id']}: task started after scheduled deadline")
            if (task["status"] == "completed" and number(task["terminal_s"])
                    and task["terminal_s"] > deadline + CLOCK_TOLERANCE_S):
                errors.append(f"{task['task_id']}: task completed after scheduled deadline")


def audit_backfill(effective, lifecycle, errors):
    params = mapping(effective.get("parameters"))
    window, cap = params.get("backfill_window", 0), params.get("backfill_max_skips", 0)
    if not (window or cap):
        if any(e.get("event") in {"task_backfill", "task_backfill_limit"} for e in lifecycle):
            errors.append("task_events.jsonl: unconfigured task backfill")
        return {}
    if type(window) is not int or window < 1 or type(cap) is not int or cap < 1:
        errors.append("effective.json: invalid backfill bounds")
        return {}
    queued, grants, marks, denied = {}, set(), set(), set()
    skipped = defaultdict(int)
    limit_hits = set()
    for e in lifecycle:
        kind, task_id = e.get("event"), e.get("task_id")
        head = next(iter(queued), None)
        if kind == "run_start" and (e.get("backfill_window"), e.get("backfill_max_skips")) != (window, cap):
            errors.append("task_events.jsonl: backfill bounds differ from effective policy")
        elif kind == "task_arrival":
            queued[task_id] = None
        elif kind == "task_admission_decision":
            if e.get("allowed") is True:
                grants.add(task_id)
            if task_id == head:
                denied.discard(task_id)
                if e.get("allowed") is False and e.get("reason") == "budget":
                    denied.add(task_id)
        elif kind == "task_backfill":
            offset = e.get("queue_offset")
            if (head is None or e.get("blocked_head_task_id") != head or head not in denied
                    or task_id not in queued or task_id not in grants or task_id in marks
                    or type(offset) is not int or not 1 <= offset <= window
                    or list(queued).index(task_id) != offset or skipped[head] >= cap
                    or e.get("head_skips") != skipped[head] + 1):
                errors.append(f"{task_id}: invalid backfill admission")
                continue
            skipped[head] += 1
            marks.add(task_id)
        elif kind == "task_backfill_limit":
            if task_id != head or skipped[task_id] != cap or e.get("head_skips") != cap or task_id in limit_hits:
                errors.append(f"{task_id}: invalid backfill limit event")
            limit_hits.add(task_id)
        elif kind in {"task_start", "task_terminal"}:
            if kind == "task_start" and task_id != head and task_id not in marks:
                errors.append(f"{task_id}: out-of-order task start without backfill evidence")
            queued.pop(task_id, None)
            grants.discard(task_id)
            denied.discard(task_id)
    if limit_hits != {head for head, n in skipped.items() if n == cap}:
        errors.append("task_events.jsonl: missing or extra backfill limit events")
    return {"task_backfills": len(marks), "task_backfill_limit_hits": len(limit_hits)}


def audit_elastic_reservation(effective, lifecycle, errors):
    params = mapping(effective.get("parameters"))
    gate = mapping(mapping(effective.get("components")).get("task_gate"))
    enabled = params.get("elastic_tool_reservation") is True
    uses_elastic_gate = effective.get("group") != "fifo" and gate.get("factory") == ELASTIC_GATE
    if enabled != uses_elastic_gate:
        errors.append("elastic tool reservation flag does not match the effective task gate")
    cap = params.get("restore_credit_tokens")
    if cap is not None and (not enabled or type(cap) is not int or cap < 0):
        errors.append("invalid elastic restore credit")
        cap = None
    parked = set()
    credits, reservations = {}, {}
    peak = count = 0
    for event in lifecycle:
        task, reason, source = event.get("task_id"), event.get("reason"), event.get("source")
        tokens = event.get("working_set_tokens")
        if event.get("event") != "working_set_update":
            if event.get("event") == "task_admission_decision" and event.get("allowed") is True:
                reservations[task] = tokens
            continue
        if reason == "tool_wait:retained_context":
            if not enabled or source != "tool_start" or task in parked:
                errors.append("unexpected elastic tool reservation reduction")
            parked.add(task)
            count += 1
            if cap is not None:
                previous = reservations.get(task)
                if type(previous) is not int or type(tokens) is not int or not 0 < tokens < previous:
                    errors.append("restore credit lacks a matching reservation decrease")
                else:
                    credits[task] = previous - tokens
                    peak = max(peak, sum(credits.values()))
                    if peak > cap:
                        errors.append("elastic restore credit exceeds its configured cap")
        elif reason == "tool_wait:restore_estimate":
            if source not in {"tool_end", "tool_cancelled"} or task not in parked:
                errors.append("elastic tool reservation restore lacks a matching reduction")
            parked.discard(task)
        elif source in {"request_prepared", "task_terminal"}:
            parked.discard(task)
        if task not in parked:
            credits.pop(task, None)
        reservations[task] = tokens
    if parked:
        errors.append("elastic tool reservations were not restored or released")
    result = {"elastic_tool_reductions": count} if enabled else {}
    if cap is not None:
        result["restore_credit_peak_tokens"] = peak
    return result


def audit_shared_growth(effective, lifecycle, errors):
    """Verify the declared shared-reserve mechanism and its logged arithmetic."""
    params = mapping(effective.get("parameters"))
    gate = mapping(mapping(effective.get("components")).get("task_gate"))
    enabled = params.get("shared_growth") is True
    uses_shared_gate = effective.get("group") != "fifo" and gate.get("factory") == SHARED_GROWTH_GATE
    if enabled != uses_shared_gate:
        errors.append("shared growth flag does not match the effective task gate")
    if not enabled:
        return {}
    expected = {"min_k": 1, "max_k": 1, "working_set_budget": 65536,
                "backfill_window": 2, "backfill_max_skips": 2}
    if (type(effective.get("k")) is not int or effective["k"] != 1
            or any(type(params.get(key)) is not int or params[key] != value for key, value in expected.items())
            or params.get("elastic_tool_reservation") or "restore_credit_tokens" in params):
        errors.append("shared growth requires fixed K1, the 65536-token budget and 2/2 bounded backfill")
    if effective.get("stage") not in {"k-diagnostic", "smoke"} and not (
            effective.get("stage") == "pilot" and effective.get("profile_pilot") is True):
        errors.append("shared growth is a development diagnostic, not a frozen final policy")
    budget = params.get("working_set_budget")
    active = {}
    updates = prefix_peak = growth_peak = 0
    for event in lifecycle:
        task = event.get("task_id")
        if event.get("event") == "task_admission_decision" and event.get("allowed") is True:
            if task in active:
                errors.append(f"{task}: duplicate shared-growth admission")
            total = event.get("total_working_set_tokens")
            solo = not active and event.get("reason") == "oversize_single"
            if (type(total) is not int or total < 0 or type(budget) is not int
                    or total > budget and not solo):
                errors.append(f"{task}: shared-growth admission exceeds its logical budget")
            active[task] = None  # Prefix/growth split is supplied by the next observation.
        if event.get("event") == "task_terminal":
            active.pop(task, None)
        if event.get("event") != "working_set_update":
            continue
        updates += 1
        keys = ("prefix_tokens", "remaining_growth_tokens", "total_prefix_tokens", "shared_growth_tokens",
                "working_set_tokens", "total_working_set_tokens")
        if any(type(event.get(key)) is not int or event[key] < 0 for key in keys):
            errors.append(f"{task}: missing or invalid shared-growth observation")
            continue
        prefix, growth = event["prefix_tokens"], event["remaining_growth_tokens"]
        if event.get("source") == "task_terminal":
            active.pop(task, None)
            if prefix or growth or event["working_set_tokens"]:
                errors.append(f"{task}: released shared-growth task retains a reservation")
        else:
            if task not in active:
                errors.append(f"{task}: shared-growth observation for an unadmitted task")
            active[task] = (prefix, growth)
        total_prefix, shared = event["total_prefix_tokens"], event["shared_growth_tokens"]
        if (event["working_set_tokens"] != prefix + growth
                or event["total_working_set_tokens"] != total_prefix + shared
                or prefix > total_prefix or growth > shared):
            errors.append(f"{task}: inconsistent shared-growth token arithmetic")
        if all(value is not None for value in active.values()):
            if (sum(value[0] for value in active.values()) != total_prefix
                    or max((value[1] for value in active.values()), default=0) != shared):
                errors.append(f"{task}: shared-growth aggregate differs from active task estimates")
        prefix_peak = max(prefix_peak, total_prefix)
        growth_peak = max(growth_peak, shared)
    if active:
        errors.append("shared-growth tasks were not released")
    return {"shared_growth_updates": updates, "shared_prefix_peak_tokens": prefix_peak,
            "shared_growth_reserve_peak_tokens": growth_peak}


def analyze_run(run_dir):
    """Read immutable run inputs; preserve invalid evidence and return audit diagnostics."""
    run_dir = Path(run_dir)
    errors = []
    warnings = []
    effective = read_object(run_dir / "effective.json", errors)
    trace = read_object(run_dir / "trace.json", errors)
    events = read_rows(run_dir / "events.jsonl", errors)
    lifecycle_path = run_dir / "task_events.jsonl"
    lifecycle = read_rows(lifecycle_path, errors) if lifecycle_path.exists() else events
    scheduler = read_rows(run_dir / "scheduler.jsonl", errors, required=False)
    drain = read_object(run_dir / "drain.json", errors, required=effective.get("mode") == "gpu")
    planned = validate_trace(trace, effective, errors)
    tasks, start_event, end_event = task_lifecycle(lifecycle, planned, errors)
    backfill = audit_backfill(effective, lifecycle, errors)
    elastic = audit_elastic_reservation(effective, lifecycle, errors)
    shared = audit_shared_growth(effective, lifecycle, errors)
    audit_effective_config(effective, tasks, events, errors)
    verify_grades(events, tasks, errors)
    verify_runtime_and_scoring(run_dir, effective, trace, tasks, errors)
    if drain.get("controller_error") is True or any(row.get("policy_controller_error") for row in scheduler):
        errors.append("Adaptive K controller failed during the run")
    if (effective.get("mode") == "gpu" or (run_dir / "experiment.json").exists()) and drain.get("verified_idle") is not True:
        errors.append("drain.json: backend idle after run was not verified")
    if drain.get("verified_idle") is True and drain.get("residual_requests") not in {None, 0}:
        errors.append("drain.json: verified idle conflicts with residual requests")
    requests = audit_requests(events, scheduler, tasks, drain, effective, errors, warnings)
    attach_tool_times(events, tasks, errors)
    request_times = defaultdict(lambda: defaultdict(list))
    for request in requests:
        if not isinstance(request["task_id"], str):
            continue
        for key in ("queue_s", "model_service_s"):
            if number(request[key]):
                request_times[request["task_id"]][key].append(request[key])
    for task in tasks:
        times = request_times[task["task_id"]]
        task["request_queue_s"] = sum(times["queue_s"]) if times["queue_s"] else None
        task["model_service_s"] = sum(times["model_service_s"]) if times["model_service_s"] else None
    task_groups = {
        "all": task_summary(tasks),
        "short": task_summary([task for task in tasks if task["task_type"] != "longqa"]),
        "long": task_summary([task for task in tasks if task["task_type"] == "longqa"]),
        **{kind: task_summary([task for task in tasks if task["task_type"] == kind]) for kind in sorted(TASK_TYPES)},
    }
    first = min((task["arrival_s"] for task in tasks), default=None)
    last = max((task["terminal_s"] for task in tasks if number(task["terminal_s"])), default=None)
    comparison = effective.get("comparison")
    cutoff = comparison.get("common_cutoff_s") if isinstance(comparison, dict) else None
    makespan_end = cutoff if number(cutoff) else last
    if number(cutoff) and (not number(last) or cutoff + CLOCK_TOLERANCE_S < last):
        errors.append("last task terminal exceeded common cutoff")
    makespan = duration(makespan_end, first)
    # Throughput over an incomplete trace would be sensitive to lost or deleted terminals.
    if task_groups["all"]["counts"]["missing_terminal"] or not makespan:
        makespan = None
    counts = task_groups["all"]["counts"]
    timeout = mapping(mapping(mapping(comparison).get("agent_config")).get("agent")).get("task_timeout_s")
    last_arrival = max((task["arrival_s"] for task in tasks), default=None)
    fixed_horizon = (last_arrival - first + timeout
                     if number(timeout) and timeout > 0 and number(first) and number(last_arrival) else None)
    wall_zero = start_event.get("ts")
    if not number(wall_zero):
        errors.append("run_start lacks wall clock anchor for process joins")
    resources = read_resources(run_dir, effective, wall_zero, first, last, errors, warnings)
    all_events = events + lifecycle if lifecycle is not events else events
    timeline = make_timeline(lifecycle, all_events, tasks, scheduler, effective, wall_zero)
    return {
        "run": {**effective, "directory": str(run_dir.resolve()), "trace_sha256": trace.get("trace_sha256"),
                "trace_seed": trace.get("seed")},
        "audit": {"valid": not errors, "errors": errors, "warnings": warnings},
        "tasks": task_groups,
        "throughput": {"makespan_s": makespan, "first_planned_arrival_s": first, "last_terminal_s": last,
                       "common_cutoff_s": cutoff,
                       "answered_per_s": counts["answered"] / makespan if makespan else None,
                       "correct_per_s": counts["correct"] / makespan if makespan else None,
                       "completed_per_s": counts["completed"] / makespan if makespan else None,
                       "fixed_horizon_s": fixed_horizon,
                       "fixed_horizon_correct_per_s": (counts["correct"] / fixed_horizon
                                                       if fixed_horizon and makespan else None)},
        "latency_request": {key: distribution(row[key] for row in requests)
                            for key in ("queue_s", "model_service_s", "client_request_s", "first_token_s")},
        "drain": {**drain, "runner_cancellation_cleanup_s": end_event.get("cancellation_cleanup_s")},
        "resources": resources,
        "cache": cache_metrics(run_dir, requests),
        "policy": policy_metrics(scheduler, requests, timeline, effective, all_events) | backfill | elastic | shared,
        "task_rows": tasks,
        "request_rows": requests,
        "timeline": timeline,
    }


def flatten(summary):
    run = summary["run"]
    all_tasks = summary["tasks"]["all"]
    row = {key: run.get(key) for key in ("directory", "job_id", "matrix_sha256", "trace_sha256", "trace_seed",
                                        "mode", "stage", "scenario", "arrival_rate", "group", "policy", "k",
                                        "replicate", "parameters", "cost_estimate_usd")}
    row.update(valid=summary["audit"]["valid"], **all_tasks["counts"], **summary["throughput"])
    for cohort in ("all", "short", "long"):
        results = summary["tasks"][cohort]
        prefix = "" if cohort == "all" else cohort + "_"
        if cohort != "all":
            row.update({prefix + key: value for key, value in results["counts"].items()})
        row.update({prefix + key + "_rate": value for key, value in results["rates"].items()})
        for outcome, dist_map in results["latency"].items():
            prefix_ = prefix if outcome == "all" else prefix + "success_"
            for metric, stats in dist_map.items():
                name = "task" if metric == "end_to_end_s" else metric.removesuffix("_s")
                row.update({f"{prefix_}{name}_{stat}_s": stats[stat] for stat in ("p50", "p95", "max")})
    for key in ("host_rss_peak_mib", "host_footprint_peak_mib", "host_available_min_mib",
                "gpu_peak_mib", "server_gpu_peak_mib", "slot_tokens_peak", "backend_processing_peak"):
        row[key] = summary["resources"][key]
    for key in ("k_changes", "feedback_windows_observed", "effective_feedback_windows",
                "context_overflow_requests", "unfinished_agents_peak", "working_set_peak_tokens",
                "request_reservation_peak_tokens"):
        row[key] = summary["policy"][key]
    for key in ("task_backfills", "task_backfill_limit_hits", "elastic_tool_reductions", "restore_credit_peak_tokens",
                "shared_growth_updates", "shared_prefix_peak_tokens", "shared_growth_reserve_peak_tokens"):
        row[key] = summary["policy"].get(key, 0)
    for key in ("queue_s", "model_service_s", "first_token_s"):
        clean = key.removesuffix("_s")
        row["per_request_" + clean + "_p95_s"] = summary["latency_request"][key]["p95"]
    for key in ("long_continuation_weighted_reuse", "long_continuation_cache_samples"):
        row[key] = summary["cache"][key]
    for key in ("cache_n", "prompt_n", "predicted_n", "prompt_ms"):
        row[key + "_mean"] = summary["cache"][key]["mean"]
    row["drain_s"] = summary["drain"].get("elapsed_s")
    row["verified_idle"] = summary["drain"].get("verified_idle")
    return row


def is_pinned_backfill_pair(a, b):
    for optimized, strict in ((a, b), (b, a)):
        params = mapping(optimized.get("parameters"))
        strict_params = mapping(strict.get("parameters"))
        control = optimized.get("strict_backfill_control_sha256")
        if (control and control == strict.get("matrix_sha256")
                and params.get("backfill_window") and "backfill_window" not in strict_params
                and optimized.get("group") == strict.get("group") == "agentgate"
                and optimized.get("k") == strict.get("k") == 1
                and {k: v for k, v in params.items() if k not in {"backfill_window", "backfill_max_skips"}}
                == strict_params):
            return True
    return False


def audit_comparison(summaries):
    errors = []
    warnings = []
    matched = defaultdict(list)
    observed_stage_ids = defaultdict(set)
    settings = set()
    controls_by_matrix = {}
    for summary in summaries:
        run = summary["run"]
        label = run.get("job_id") or run["directory"]
        if not summary["audit"]["valid"]:
            errors.append(f"{label}: invalid run")
        stage = run.get("stage")
        if stage is not None:
            observed_stage_ids[str(stage)].update(row["task_id"] for row in summary["task_rows"])
        metadata_keys = ("mode", "stage", "scenario", "arrival_rate", "replicate")
        if any(run.get(key) is None for key in metadata_keys):
            errors.append(f"{label}: lacks pairing metadata for comparison or independent repetitions")
            continue
        pair = tuple(str(run[key]) for key in metadata_keys)
        if run["mode"] == "gpu":
            protocol = run["stage"], run.get("matrix_sha256")
            control = {k: v for k, v in mapping(run.get("comparison")).items() if k != "trace_sha256"}
            control["actual_runtime"] = run.get("runtime")
            if protocol in controls_by_matrix and controls_by_matrix[protocol] != control:
                errors.append(f"{label}: effective agent settings, hardware or actual runtime differ across the matrix")
            controls_by_matrix.setdefault(protocol, control)
        matched[pair].append((label, run))
        key = (*pair, str(run.get("group")), str(run.get("k")), digest(run.get("parameters")))
        if key in settings:
            errors.append(f"{label}: duplicate measured repetition for the same condition")
        settings.add(key)
    modes = {str(summary["run"].get("mode")) for summary in summaries}
    if len(modes) > 1:
        errors.append("mixed fixture and real GPU runs")
    for (mode, stage, scenario, rate, repeat), runs in matched.items():
        ref_label, ref = runs[0]
        for label, run in runs[1:]:
            expected = ref.get("comparison") or {}
            actual = run.get("comparison") or {}
            if not isinstance(expected, dict) or not isinstance(actual, dict):
                errors.append(f"{label}: missing comparison configuration")
                continue
            mismatches = sorted(key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key))
            if stage == "k-diagnostic" and is_pinned_backfill_pair(ref, run):
                def without_code(values, field):
                    return {key: value for key, value in mapping(values).items() if key != field}

                if ("pins" in mismatches and without_code(expected.get("pins"), "project_commit")
                        == without_code(actual.get("pins"), "project_commit")):
                    mismatches.remove("pins")
                if (without_code(ref.get("runtime"), "source_base_commit")
                        != without_code(run.get("runtime"), "source_base_commit")):
                    mismatches.append("runtime")
            if mismatches:
                errors.append(f"{ref_label} vs {label}: paired settings differ in {', '.join(mismatches)}")
        if stage != "final":
            continue
        freezes = {str(run.get("freeze_sha256")) for _, run in runs}
        if len(freezes) > 1:
            errors.append(f"{scenario}/{rate}/repeat {repeat}: final runs use different freezes")
        by_group = defaultdict(list)
        for label, run in runs:
            by_group[str(run.get("group"))].append((label, run))
        # The matrix validator owns completeness. A subset remains reanalyzable.
        for group, members in by_group.items():
            if len(members) > 1:
                errors.append(f"{scenario}/{rate}/repeat {repeat}: multiple final rows for group {group}")
    dev_ids = set().union(*(observed_stage_ids[stage]
                            for stage in ("pilot", "development", "tuning", "k-diagnostic")))
    leakage = observed_stage_ids["final"] & dev_ids
    if leakage:
        errors.append("task IDs occur in both development/tuning and final: " + ", ".join(sorted(leakage)))
    final_freezes = {str(s["run"].get("freeze_sha256")) for s in summaries if s["run"].get("stage") == "final"}
    if len(final_freezes) > 1:
        errors.append("final runs use different protocol freezes across conditions")
    if observed_stage_ids["final"] and not dev_ids:
        warnings.append("cross-run leakage check requires development traces or frozen split provenance")
    return errors, warnings


def aggregate(rows):
    groups = defaultdict(list)
    names = ("mode", "stage", "scenario", "arrival_rate", "group", "policy", "k")
    for row in rows:
        if row["valid"]:
            groups[(*[row[key] for key in names], digest(row["parameters"]))].append(row)
    conditions = []
    dimensions = {*names, "directory", "job_id", "trace_sha256", "trace_seed", "replicate",
                  "parameters", "matrix_sha256", "valid", "verified_idle"}
    for key, repeats in sorted(groups.items(), key=lambda pair: tuple(str(v) for v in pair[0])):
        condition = dict(zip(names, key))
        condition["parameters"] = repeats[0]["parameters"]
        condition["repeats"] = len(repeats)
        condition["metrics"] = {}
        for name in sorted(repeats[0].keys() - dimensions):
            values = [repeat[name] for repeat in repeats if number(repeat[name])]
            condition["metrics"][name] = {
                "n": len(values), "mean": statistics.mean(values) if values else None,
                "sd": statistics.stdev(values) if len(values) > 1 else None,
                "min": min(values, default=None), "max": max(values, default=None),
            }
        conditions.append(condition)
    return conditions


def compare_runs(run_dirs):
    summaries = [analyze_run(path) for path in run_dirs]
    errors, warnings = audit_comparison(summaries)
    if not summaries:
        errors.append("no run directories were provided")
    flat = [flatten(summary) for summary in summaries]
    return {"valid": not errors, "errors": errors, "warnings": warnings, "runs": summaries,
            "run_rows": flat, "conditions": aggregate(flat) if not errors else []}


def dump_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def dump_csv(path, rows):
    fields = list(dict.fromkeys(field for row in rows for field in row))
    with path.open("w", encoding="utf-8", newline="") as stream:
        if fields:
            writer = csv.DictWriter(stream, fields)
            writer.writeheader()
            writer.writerows({k: json.dumps(v, ensure_ascii=False, sort_keys=True)
                              if isinstance(v, (list, dict)) else v for k, v in row.items()} for row in rows)


def export_comparison(run_dirs, output_dir):
    comparison = compare_runs(run_dirs)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    detailed = {"task_rows", "request_rows", "timeline"}
    compact = {key: value for key, value in comparison.items() if key != "runs"}
    compact["runs"] = [{key: value for key, value in row.items() if key not in detailed}
                       for row in comparison["runs"]]
    dump_json(out / "comparison.json", compact)
    dump_csv(out / "runs.csv", comparison["run_rows"])
    dump_csv(out / "conditions.csv", [
        {**{key: value for key, value in condition.items() if key != "metrics"},
         **{metric + "_" + stat: value for metric, data in condition["metrics"].items()
            for stat, value in data.items()}}
        for condition in comparison["conditions"]
    ])
    for key, filename in (("task_rows", "tasks.csv"), ("request_rows", "requests.csv"), ("timeline", "timeline.csv")):
        dump_csv(out / filename, [{"directory": summary["run"]["directory"], **row}
                                  for summary in comparison["runs"] for row in summary[key]])
    return comparison


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    single = commands.add_parser("run", help="audit and summarize one run")
    single.add_argument("run_dir", type=Path)
    single.add_argument("--output", type=Path, help="write JSON to a file, otherwise stdout")
    compare = commands.add_parser("compare", help="check fairness and export raw-derived comparisons")
    compare.add_argument("run_dirs", type=Path, nargs="+")
    compare.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.action == "run":
        summary = analyze_run(args.run_dir)
        if args.output:
            dump_json(args.output, summary)
            for error in summary["audit"]["errors"]:
                print(error)
        else:
            print(json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False))
        return 0 if summary["audit"]["valid"] else 1
    comparison = export_comparison(args.run_dirs, args.output_dir)
    for error in comparison["errors"]:
        print(error)
    for warning in comparison["warnings"]:
        print("warning: " + warning)
    print(f"{len(comparison['runs'])} runs audited, tables in {args.output_dir}")
    return 0 if comparison["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
