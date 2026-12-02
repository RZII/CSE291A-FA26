import pytest

from agent.task_gate import TaskGate


def admitted(decisions):
    return [decision.task_id for decision in decisions if decision.event == "admitted"]


def test_budget_waits_then_releases_in_fifo_order():
    gate = TaskGate(50_000)
    assert admitted(gate.submit("a", 40_000)) == ["a"]
    assert admitted(gate.submit("b", 15_000)) == []
    decisions = gate.submit("c", 1_000)
    assert not admitted(decisions)
    assert decisions[-1].task_id == "c" and decisions[-1].reason == "fifo"
    assert gate.waiting == (("b", 15_000), ("c", 1_000))

    decisions = gate.finish("a", "completed")
    assert admitted(decisions) == ["b", "c"]
    assert gate.active_total == 16_000
    assert gate.waiting == ()


def test_growth_stops_new_tasks_and_decrease_rechecks_queue():
    gate = TaskGate(50)
    gate.submit("a", 40)
    gate.submit("b", 15)
    decisions = gate.update("a", 60)
    assert decisions[0].active_total == 60
    assert not admitted(gate.submit("c", 0))
    assert admitted(gate.update("a", 35)) == ["b", "c"]
    assert gate.active_total == 50


def test_oversized_task_runs_alone_and_blocks_followers():
    gate = TaskGate(50)
    gate.submit("a", 10)
    gate.submit("large", 60)
    gate.submit("small", 0)

    decisions = gate.finish("a", "completed")
    assert admitted(decisions) == ["large"]
    assert next(d for d in decisions if d.event == "admitted").reason == "oversize_single"
    assert gate.active == {"large": 60}
    assert gate.waiting == (("small", 0),)
    assert admitted(gate.finish("large", "completed")) == ["small"]


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "timeout"])
def test_terminal_states_release_capacity(status):
    gate = TaskGate(10)
    gate.submit("a", 10)
    gate.submit("b", 10)
    decisions = gate.finish("a", status)
    assert decisions[0].reason == status
    assert admitted(decisions) == ["b"]
    with pytest.raises(KeyError):
        gate.finish("a", status)


@pytest.mark.parametrize("status", ["cancelled", "timeout"])
def test_removing_waiting_head_unblocks_next_task(status):
    gate = TaskGate(10)
    gate.submit("a", 8)
    gate.submit("b", 5)
    gate.submit("c", 2)
    assert admitted(gate.finish("b", status)) == ["c"]
    assert gate.active == {"a": 8, "c": 2}


def test_rejects_invalid_inputs_and_preserves_state():
    for budget in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            TaskGate(budget)
    gate = TaskGate(10)
    gate.submit("a", 10)
    gate.submit("b", 5)
    for task_id, estimate in (("", 1), ("c", -1), ("c", True), ("a", 1), ("b", 1)):
        with pytest.raises(ValueError):
            gate.submit(task_id, estimate)
    with pytest.raises(KeyError):
        gate.update("b", 2)
    with pytest.raises(ValueError):
        gate.finish("b", "completed")
    with pytest.raises(ValueError):
        gate.finish("a", "unknown")
    assert gate.active == {"a": 10}
    assert gate.waiting == (("b", 5),)
