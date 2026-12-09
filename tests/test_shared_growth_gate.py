"""Shared-reserve accounting checks; synthetic traces are not GPU evidence."""

import json

import pytest

from agent.arrival_trace import TaskOffer
from agent.growth import build_growth_table
from agent.open_loop import load_task_gate
from agent.shared_growth_gate import SharedGrowthGate


@pytest.fixture
def table(tmp_path):
    tasks = [{"task_id": "long-a", "task_type": "longqa"},
             {"task_id": "long-b", "task_type": "longqa"},
             {"task_id": "short-a", "task_type": "gsm8k"}]
    events = []
    for task in tasks:
        counts = [100, 200, 250] if task["task_type"] == "longqa" else [10, 20]
        predicted = 50 if task["task_type"] == "longqa" else 10
        events.append(task | {"event": "task_start"})
        for step, count in enumerate(counts, 1):
            events.append(task | {"event": "request_end", "step": step,
                                  "timings": {"cache_n": 0, "prompt_n": count, "predicted_n": predicted}})
        events.append(task | {"event": "task_end", "status": "answered", "steps": len(counts)})
    value = build_growth_table({"partition": "development", "frozen": True, "tasks": tasks},
                              {"fixture-events": events}, minimum_samples=1)
    path = tmp_path / "growth.json"
    path.write_text(json.dumps(value))
    return path


def offer(task_id="long-a", kind="longqa"):
    return TaskOffer(task_id, kind, 0.0)


def observe(gate, kind, task_id="long-a", task_type="longqa", **fields):
    return gate.observe({"event": kind, "task_id": task_id, "task_type": task_type, **fields})


def prepared(gate, **fields):
    return observe(gate, "request_prepared", **({"step": 1, "request_id": "r1", "input_tokens": 100,
                                                 "output_token_limit": 1024} | fields))


def test_initial_admission_shares_one_growth_reserve_and_preserves_individual_peaks(table):
    gate = SharedGrowthGate(400, str(table))
    first = gate.try_admit(offer(), 0)
    second = gate.try_admit(offer("long-b"), 0)
    assert first.allowed and second.allowed
    assert first.working_set_tokens == second.working_set_tokens == 300
    assert first.total_working_set_tokens == 300
    assert second.total_working_set_tokens == 400
    assert gate.total_prefix_tokens == 200 and gate.shared_growth_tokens == 200
    denied = gate.try_admit(offer("long-c"), 0)
    assert not denied.allowed and denied.reason == "budget"
    assert gate.total == 400


def test_paired_decoding_transfers_growth_to_prefix_without_releasing_single_task_peak(table):
    gate = SharedGrowthGate(400, str(table))
    gate.try_admit(offer(), 0)
    prepared(gate)
    state = observe(gate, "request_end", request_id="r1", predicted_n=30)
    assert state["prefix_tokens"] == 130
    assert state["remaining_growth_tokens"] == 170
    assert state["total_working_set_tokens"] == state["working_set_tokens"] == 300
    assert state["reason"] == "request_end:decoded_transferred"
    assert observe(gate, "tool_start")["total_working_set_tokens"] == 300
    assert observe(gate, "tool_end")["total_working_set_tokens"] == 300
    state = prepared(gate, step=2, request_id="r2", input_tokens=220)
    assert state["prefix_tokens"] == 220
    assert state["remaining_growth_tokens"] == 100
    assert state["working_set_tokens"] == 320


def test_exact_refresh_may_shrink_but_growth_or_decode_underestimate_does_not_get_clipped(table):
    gate = SharedGrowthGate(300, str(table))
    gate.try_admit(offer(), 0)
    prepared(gate, step=3, input_tokens=10)
    assert gate.total == 60
    state = observe(gate, "request_end", request_id="r1", timings={"predicted_n": 400})
    assert state["prefix_tokens"] == 410 and state["remaining_growth_tokens"] == 0
    assert gate.total == 410
    assert not gate.try_admit(offer("long-b"), 0).allowed


@pytest.mark.parametrize("count", [None, True, -1, 1.2, "100"])
def test_missing_or_bad_input_count_never_reduces_existing_reservation(table, count):
    gate = SharedGrowthGate(1000, str(table))
    gate.try_admit(offer(), 0)
    prepared(gate, input_tokens=500)
    before = gate.total
    state = prepared(gate, step=2, input_tokens=count)
    assert gate.total >= before
    assert "input_count_" in state["reason"]
    assert state["prefix_tokens"] >= 500 and state["remaining_growth_tokens"] >= 200


@pytest.mark.parametrize("decoded", [None, True, -1, 1.5, "30"])
def test_missing_or_bad_decode_does_not_transfer_or_release_growth(table, decoded):
    gate = SharedGrowthGate(1000, str(table))
    gate.try_admit(offer(), 0)
    prepared(gate)
    state = observe(gate, "request_end", request_id="r1", predicted_n=decoded)
    assert state["prefix_tokens"] == 100
    assert state["remaining_growth_tokens"] >= 200
    assert "decode_count_" in state["reason"]


def test_missing_output_cap_and_decode_use_recorded_global_fallback(table):
    gate = SharedGrowthGate(1000, str(table))
    gate.try_admit(offer(), 0)
    prepared(gate, output_token_limit=None)
    state = observe(gate, "request_end", request_id="r1")
    assert state["remaining_growth_tokens"] == 32768


def test_unmatched_and_duplicate_request_ends_never_double_add_decoded_tokens(table):
    gate = SharedGrowthGate(1000, str(table))
    gate.try_admit(offer(), 0)
    prepared(gate)
    mismatch = observe(gate, "request_end", request_id="other", predicted_n=50)
    assert mismatch["prefix_tokens"] == 100
    assert mismatch["reason"] == "request_end:request_pair_unavailable"
    good = observe(gate, "request_end", request_id="r1", predicted_n=50)
    assert good["prefix_tokens"] == 150
    repeated = observe(gate, "request_end", request_id="r1", predicted_n=50)
    assert repeated["prefix_tokens"] == 150
    assert repeated["reason"] == "request_end:duplicate_ignored"


def test_terminal_release_preserves_other_prefixes_and_recomputes_shared_max(table):
    gate = SharedGrowthGate(1000, str(table))
    gate.try_admit(offer(), 0)
    gate.try_admit(offer("short-a", "gsm8k"), 0)
    assert gate.total == 310
    state = gate.release(offer(), 0)
    assert state["working_set_tokens"] == 0
    assert state["total_prefix_tokens"] == 10 and state["shared_growth_tokens"] == 20
    assert gate.total == 30
    assert gate.release(offer("short-a", "gsm8k"), 0)["total_working_set_tokens"] == 0
    with pytest.raises(KeyError):
        gate.release(offer(), 0)


def test_oversize_solo_and_lifecycle_errors_keep_existing_semantics(table):
    gate = SharedGrowthGate(100, str(table))
    assert gate.try_admit(offer(), 0).reason == "oversize_single"
    assert not gate.try_admit(offer("short-a", "gsm8k"), 0).allowed
    with pytest.raises(ValueError, match="already admitted"):
        gate.try_admit(offer(), 0)
    with pytest.raises(ValueError, match="task type"):
        observe(gate, "tool_start", task_type="gsm8k")
    with pytest.raises(ValueError, match="request step"):
        prepared(gate, step=0)
    with pytest.raises(KeyError):
        observe(gate, "tool_start", task_id="inactive")


def test_cancellation_retains_estimate_until_task_release_and_factory_is_runner_compatible(table):
    gate = load_task_gate("agent.shared_growth_gate:SharedGrowthGate",
                          {"working_set_budget": 400, "growth_table_path": str(table)})
    gate.try_admit(offer(), 0)
    prepared(gate)
    assert observe(gate, "request_cancelled")["total_working_set_tokens"] == 300
    assert observe(gate, "tool_cancelled")["total_working_set_tokens"] == 300
    assert gate.release(offer(), 0)["total_working_set_tokens"] == 0


def test_sparse_and_unknown_steps_keep_estimator_fallback(table):
    gate = SharedGrowthGate(1000, str(table))
    gate.try_admit(offer(), 0)
    state = prepared(gate, step=16, input_tokens=18000)
    assert state["remaining_growth_tokens"] == 32768
    assert state["working_set_tokens"] == 50768
    assert state["reason"] == "request_prepared:conservative_fallback"


def test_prefix_accumulation_can_exceed_soft_shared_budget_and_then_blocks_new_tasks(table):
    gate = SharedGrowthGate(400, str(table))
    gate.try_admit(offer(), 0)
    gate.try_admit(offer("long-b"), 0)
    prepared(gate)
    state = observe(gate, "request_end", request_id="r1", predicted_n=50)
    assert state["total_prefix_tokens"] == 250
    assert state["shared_growth_tokens"] == 200  # Other task still needs the larger reserve.
    assert state["total_working_set_tokens"] == 450
    assert not gate.try_admit(offer("short-a", "gsm8k"), 0).allowed


def test_unknown_input_remains_explicitly_estimated_after_valid_decode(table):
    gate = SharedGrowthGate(1000, str(table))
    gate.try_admit(offer(), 0)
    prepared(gate, input_tokens=None)
    state = observe(gate, "request_end", request_id="r1", predicted_n=20)
    assert state["prefix_source"] == "input_estimate_plus_decoded"
    assert state["prefix_tokens"] == 120


def test_same_request_id_with_wrong_step_is_not_paired_and_zero_decode_is_valid(table):
    gate = SharedGrowthGate(1000, str(table))
    gate.try_admit(offer(), 0)
    prepared(gate)
    state = observe(gate, "request_end", request_id="r1", step=2, predicted_n=100)
    assert state["prefix_tokens"] == 100
    assert state["reason"] == "request_end:request_pair_unavailable"
    state = observe(gate, "request_end", request_id="r1", step=1, predicted_n=0)
    assert state["prefix_tokens"] == 100
    assert state["reason"] == "request_end:decoded_transferred"
