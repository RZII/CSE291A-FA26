"""Development evidence, timing conservation and invalid serial traces."""

import pytest

from scripts.phase2_gate_replay import evaluate, serial_work
from scripts.phase2_runtime import Blocked, verify_runtime_log


def request(name, received, start, duration=1000, **overrides):
    return dict(request_id=name, timestamp_unix_s=received, model_started_unix_s=start,
                model_request_ms=duration, k=1, http_status=200) | overrides


def test_backlogged_worker_charges_dispatch_but_not_previous_queue_wait():
    first = request("x", 1, 1.25)
    second = request("y", 1.5, 2.5)
    costs = serial_work([second, first])
    assert costs == {"x": (1, 1.25, 2.25), "y": (1.5, 1.25, 3.5)}


@pytest.mark.parametrize("second", [
    request("y", 1, 1.9), request("x", 2, 2), request("y", 2, 2, k=2),
    request("y", 2, 2, http_status=503), request("y", 2, 2, -1),
    request("y", 3, 2), request("y", 2, float("nan")),
])
def test_reject_invalid_serial_traces(second):
    with pytest.raises(ValueError):
        serial_work([request("x", 1, 1), second])


def test_replay_reproduces_published_development_worker_and_reports_pressure():
    runs = evaluate()["runs"]
    assert len(runs) == 12
    assert sum(row["load"] == "queued" for row in runs) == 6
    for row in runs:
        for metric in ("makespan_s", "short_p95_s"):
            assert row["ungated"][metric] == pytest.approx(row["recorded_" + metric], abs=.025)
        shared = row["shared"]
        assert shared["mean_short_entry_s"] == pytest.approx(0, abs=.001)
        if row["load"] == "queued":
            assert shared["short_p95_s"] < row["bounded"]["short_p95_s"]
            assert shared["refusals"] == 0 < row["strict"]["refusals"]
            assert shared["observed_prefix_peak_tokens"] < 65536 < shared["logical_peak_tokens"]
            assert shared["logical_over_budget_s"] > 0
        else:
            assert shared["logical_over_budget_s"] == 0


def test_retain_arm_rejects_eager_offload_startup():
    with pytest.raises(Blocked, match="still saves idle slots"):
        verify_runtime_log("init: idle slots will be saved to prompt cache and cleared upon starting a new task",
                           {"retain_idle_slots": True})
