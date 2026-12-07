import asyncio
import json

import pytest

from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.events import EventLog
from agent.open_loop import load_task_gate, run_open_loop
from agent.working_set_gate import WorkingSetGate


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
