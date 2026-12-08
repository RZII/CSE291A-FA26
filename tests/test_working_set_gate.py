import asyncio
import json
from pathlib import Path

import pytest

from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.events import EventLog
from agent.open_loop import load_task_gate, make_trace, run_open_loop
from agent.tasks import load_tasks
from agent.working_set_gate import WorkingSetGate
from scripts.phase2_experiment import run_attempt
from scripts.phase2_metrics import analyze_run, audit_backfill
from scripts.phase2_plan import digest, make_design


@pytest.fixture
def growth_path(tmp_path):
    estimate = lambda tokens: {
        "tokens": tokens, "sample_count": 5, "source": "development_p90", "reason": "sufficient_unique_tasks",
    }
    table = {
        "schema_version": 1, "kind": "development-context-growth", "partition": "development",
        "fallback_initial_tokens": 40, "fallback_growth_tokens": 40, "minimum_samples": 5,
        "estimates": {"gsm8k": {"initial": estimate(20), "steps": {"1": estimate(5), "2": estimate(10)}}},
    }
    path = tmp_path / "growth.json"
    path.write_text(json.dumps(table))
    return path


def offer(task_id, kind="gsm8k"):
    return TaskOffer(task_id, kind, 0)


def test_admission_growth_and_release_use_development_estimates(growth_path):
    gate = WorkingSetGate(50, str(growth_path))
    a, b = offer("a"), offer("b")
    assert gate.try_admit(a, 0).working_set_tokens == 25
    assert gate.try_admit(b, 0).total_working_set_tokens == 50
    state = gate.observe({"event": "request_prepared", "task_id": "a", "task_type": "gsm8k",
                          "step": 2, "input_tokens": 40})
    assert state["working_set_tokens"] == 50
    assert state["total_working_set_tokens"] == 75
    assert not gate.try_admit(offer("c"), 1).allowed
    assert gate.observe({"event": "tool_start", "task_id": "a", "task_type": "gsm8k"})["total_working_set_tokens"] == 75
    assert gate.release(a, 2)["total_working_set_tokens"] == 25
    assert gate.try_admit(offer("c"), 2).allowed
    with pytest.raises(KeyError):
        gate.release(a, 3)


def test_oversize_runs_alone_and_unknown_count_preserves_prior_estimate(growth_path):
    gate = WorkingSetGate(20, str(growth_path))
    a, b = offer("a"), offer("b")
    assert gate.try_admit(a, 0).reason == "oversize_single"
    assert gate.try_admit(b, 0).reason == "budget"
    state = gate.observe({"event": "request_prepared", "task_id": "a", "task_type": "gsm8k",
                          "step": 2, "input_tokens": None, "count_error": "HTTP error"})
    assert state["reason"] == "input_count_unavailable"
    assert state["working_set_tokens"] == 30
    gate.release(a, 1)
    assert gate.try_admit(b, 1).reason == "oversize_single"


def test_invalid_observations_and_budget_raise(growth_path):
    for budget in (0, -1, True):
        with pytest.raises(ValueError):
            WorkingSetGate(budget, str(growth_path))
    gate = WorkingSetGate(50, str(growth_path))
    gate.try_admit(offer("a"), 0)
    for event in (
        {"event": "request_prepared", "task_id": "a", "task_type": "gsm8k", "step": 1, "input_tokens": -1},
        {"event": "request_prepared", "task_id": "a", "task_type": "gsm8k", "step": 0, "input_tokens": 2},
        {"event": "tool_start", "task_id": "a", "task_type": "other"},
    ):
        with pytest.raises(ValueError):
            gate.observe(event)
    assert gate.total == 25


def test_open_loop_waits_through_tools_and_releases_on_timeout(growth_path, tmp_path):
    async def scenario():
        gate = load_task_gate("agent.working_set_gate:WorkingSetGate", {
            "working_set_budget": 25, "growth_table_path": str(growth_path),
        })
        offers = (offer("a"), offer("b"))
        trace = ArrivalTrace(0, offers)
        tasks = {item.task_id: {"id": item.task_id, "type": item.task_type} for item in offers}
        log = EventLog(tmp_path / "events.jsonl", "test", phase2=True)
        events = []
        started = asyncio.Event()

        def emit(event, **fields):
            events.append({"event": event, **fields})

        async def run(task, agent_id):
            if task["id"] == "a":
                log.write("request_prepared", task_id="a", agent_id=agent_id, step=1,
                          input_tokens=25, output_token_limit=10, count_error=None)
                log.write("tool_start", task_id="a", agent_id=agent_id, step=1)
                started.set()
                await asyncio.Event().wait()
            return {"status": "answered", "final_answer": "ok", "grade": {"correct": True}}

        replay = asyncio.create_task(run_open_loop(
            trace, tasks, run, emit, max_active_tasks=2, queue_capacity=2,
            task_timeout_s=0.1, gate=gate, agent_log=log,
        ))
        await started.wait()
        await asyncio.sleep(0.01)
        assert gate.total == 30
        assert not any(e["event"] == "task_start" and e["task_id"] == "b" for e in events)
        results = await replay
        log.close()
        assert all(result["status"] == "timeout" for result in results)
        assert gate.total == 0
        assert any(e["event"] == "working_set_update" and e["source"] == "tool_start"
                   and e["total_working_set_tokens"] == 30 for e in events)

    asyncio.run(scenario())


def test_open_loop_starts_next_task_after_first_finishes(growth_path, tmp_path):
    async def scenario():
        gate = WorkingSetGate(25, str(growth_path))
        offers = (offer("a"), offer("b"))
        trace = ArrivalTrace(0, offers)
        tasks = {item.task_id: {"id": item.task_id, "type": item.task_type} for item in offers}
        log = EventLog(tmp_path / "events.jsonl", "test", phase2=True)
        events = []
        release_first = asyncio.Event()
        first_started = asyncio.Event()

        async def run(task, agent_id):
            if task["id"] == "a":
                log.write("tool_start", task_id="a", agent_id=agent_id, step=1)
                first_started.set()
                await release_first.wait()
            return {"status": "answered", "final_answer": "ok", "grade": {"correct": True}}

        replay = asyncio.create_task(run_open_loop(
            trace, tasks, run, lambda event, **fields: events.append({"event": event, **fields}),
            max_active_tasks=2, queue_capacity=2, task_timeout_s=1, gate=gate, agent_log=log,
        ))
        await first_started.wait()
        await asyncio.sleep(0)
        assert not any(e["event"] == "task_start" and e["task_id"] == "b" for e in events)
        release_first.set()
        results = await replay
        log.close()
        assert [r["status"] for r in results] == ["completed", "completed"]
        terminal_a = next(e["elapsed_s"] for e in events if e["event"] == "task_terminal" and e["task_id"] == "a")
        start_b = next(e["elapsed_s"] for e in events if e["event"] == "task_start" and e["task_id"] == "b")
        assert terminal_a <= start_b
        assert gate.total == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("backfill", [False, True])
def test_bounded_backfill_preserves_budget_order_and_head_progress(growth_path, backfill):
    async def scenario():
        gate = WorkingSetGate(50, str(growth_path))
        offers = (offer("active"), offer("head", "longqa"), offer("too_large", "longqa"),
                  offer("short1"), offer("short2"))
        events = []
        arrivals_seen = asyncio.Event()
        release_active = asyncio.Event()

        def emit(event, **fields):
            events.append({"event": event, **fields})
            if event == "task_arrival" and fields["task_id"] == "short2":
                arrivals_seen.set()

        async def run(task, _agent):
            if task["id"] == "active":
                await release_active.wait()
            return {"status": "answered", "final_answer": "ok", "grade": {"correct": True}}

        options = {"backfill_window": 2, "backfill_max_skips": 1} if backfill else {}
        replay = asyncio.create_task(run_open_loop(
            ArrivalTrace(0, offers), {o.task_id: {"id": o.task_id, "type": o.task_type} for o in offers},
            run, emit, max_active_tasks=4, queue_capacity=4, task_timeout_s=1, gate=gate, **options,
        ))
        await arrivals_seen.wait()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        prior = [e["task_id"] for e in events if e["event"] == "task_start"]
        assert prior == (["active", "short1"] if backfill else ["active"])
        release_active.set()
        results = await replay
        assert all(r["status"] == "completed" for r in results)
        starts = [e["task_id"] for e in events if e["event"] == "task_start"]
        assert starts == (["active", "short1", "head", "too_large", "short2"] if backfill
                          else ["active", "head", "too_large", "short1", "short2"])
        assert gate.total == 0
        errors = []
        audit = audit_backfill({"parameters": options}, events, errors)
        assert not errors
        assert audit == ({"task_backfills": 1, "task_backfill_limit_hits": 1} if backfill else {})
        if backfill:
            ignored = [e for e in events if e["event"] != "task_backfill"]
            audit_backfill({"parameters": options}, ignored, errors)
            assert errors

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_backfilled_reservations_release_on_timeout_or_cancellation(growth_path, cancel):
    async def scenario():
        gate = WorkingSetGate(50, str(growth_path))
        offers = (offer("active"), offer("head", "longqa"), offer("short"))
        events = []
        short_started = asyncio.Event()

        async def run(task, _agent):
            if task["id"] == "short":
                short_started.set()
            await asyncio.Event().wait()

        replay = asyncio.create_task(run_open_loop(
            ArrivalTrace(0, offers), {o.task_id: {"id": o.task_id, "type": o.task_type} for o in offers},
            run, lambda event, **fields: events.append({"event": event, **fields}),
            max_active_tasks=3, queue_capacity=3, task_timeout_s=0.08, gate=gate,
            backfill_window=1, backfill_max_skips=1,
        ))
        await short_started.wait()
        assert gate.total == 50
        if cancel:
            replay.cancel()
            with pytest.raises(asyncio.CancelledError):
                await replay
        else:
            await replay
        status = "cancelled" if cancel else "timeout"
        terminals = [e for e in events if e["event"] == "task_terminal"]
        assert {e["task_id"] for e in terminals} == {o.task_id for o in offers}
        assert len(terminals) == 3 and all(e["status"] == status for e in terminals)
        assert gate.total == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("backfill", [False, True])
def test_k1_gate_modes_audit_with_loopback_runtime(tmp_path, growth_path, backfill):
    spec = Path(__file__).resolve().parents[1] / "experiments/phase2_role_d_smoke.toml"
    design = make_design(spec, "smoke")
    selected = load_tasks("gsm8k")[:2]
    trace = make_trace([(selected[0]["id"], "gsm8k", 0), (load_tasks("longqa")[0]["id"], "longqa", 0),
                        (selected[1]["id"], "gsm8k", 0)], seed=291)
    design["traces"] = {"matched": trace}
    job = next(j for j in design["jobs"] if j["group"] == "agentgate") | {"trace": "matched", "k": 1}
    options = {"backfill_window": 2, "backfill_max_skips": 1} if backfill else {}
    job["parameters"] |= {"working_set_budget": 50, "min_k": 1, "max_k": 1} | options
    if backfill:
        design["k_diagnostic"] = {"strict_design_sha256": "simulated-control"}
    components = {
        "task_gate": {"factory": "agent.working_set_gate:WorkingSetGate",
                      "config": {"growth_table_path": str(growth_path)}},
        "adaptive_k": {"factory": "agent.adaptive_k:AdaptiveKController"},
    }
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    status = run_attempt(attempt, design, job, digest(design), {}, components, None, None, None, None)
    assert status["state"] == "completed", status
    summary = analyze_run(attempt)
    assert summary["audit"]["valid"] and summary["drain"]["verified_idle"]
    assert summary["tasks"]["all"]["counts"]["completed"] == 3
    assert summary["policy"].get("task_backfills", 0) == int(backfill)
    assert all(r["k_current"] == 1 for r in summary["request_rows"])


def test_backfill_logging_failure_releases_committed_reservations(growth_path):
    async def scenario():
        gate = WorkingSetGate(50, str(growth_path))
        offers = (offer("active"), offer("head", "longqa"), offer("short"))
        events = []

        def emit(event, **fields):
            if event == "task_backfill":
                raise OSError("simulated backfill log failure")
            events.append({"event": event, **fields})

        async def run(_task, _agent):
            await asyncio.Event().wait()

        with pytest.raises(OSError, match="log failure"):
            await run_open_loop(
                ArrivalTrace(0, offers), {o.task_id: {"type": o.task_type} for o in offers}, run, emit,
                max_active_tasks=3, queue_capacity=3, task_timeout_s=1, gate=gate,
                backfill_window=1, backfill_max_skips=1,
            )
        assert gate.total == 0
        assert {e["task_id"] for e in events if e["event"] == "task_terminal"} == {o.task_id for o in offers}

    asyncio.run(scenario())
