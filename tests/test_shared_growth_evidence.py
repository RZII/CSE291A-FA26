"""Shared-growth evidence preserves same-batch controls and audits real state fields."""
import json
import sys

import pytest

from scripts import phase2_selection
from scripts.phase2_metrics import audit_shared_growth
from scripts.phase2_plan import SHARED_GROWTH_GATE


def effective():
    return {"group": "agentgate", "stage": "k-diagnostic", "k": 1,
            "parameters": {"shared_growth": True, "working_set_budget": 65536,
                           "min_k": 1, "max_k": 1, "backfill_window": 2, "backfill_max_skips": 2},
            "components": {"task_gate": {"factory": SHARED_GROWTH_GATE}}}


def events():
    return [
        {"event": "task_admission_decision", "task_id": "a", "allowed": True,
         "working_set_tokens": 110, "total_working_set_tokens": 110, "reason": "within_budget"},
        {"event": "working_set_update", "task_id": "a", "source": "request_prepared",
         "prefix_tokens": 10, "remaining_growth_tokens": 100,
         "total_prefix_tokens": 10, "shared_growth_tokens": 100,
         "working_set_tokens": 110, "total_working_set_tokens": 110},
        {"event": "task_admission_decision", "task_id": "b", "allowed": True,
         "working_set_tokens": 70, "total_working_set_tokens": 130, "reason": "within_budget"},
        {"event": "working_set_update", "task_id": "b", "source": "request_prepared",
         "prefix_tokens": 20, "remaining_growth_tokens": 50,
         "total_prefix_tokens": 30, "shared_growth_tokens": 100,
         "working_set_tokens": 70, "total_working_set_tokens": 130},
        {"event": "working_set_update", "task_id": "a", "source": "task_terminal",
         "prefix_tokens": 0, "remaining_growth_tokens": 0,
         "total_prefix_tokens": 20, "shared_growth_tokens": 50,
         "working_set_tokens": 0, "total_working_set_tokens": 70},
        {"event": "working_set_update", "task_id": "b", "source": "task_terminal",
         "prefix_tokens": 0, "remaining_growth_tokens": 0,
         "total_prefix_tokens": 0, "shared_growth_tokens": 0,
         "working_set_tokens": 0, "total_working_set_tokens": 0},
    ]


def test_shared_growth_audit_checks_aggregate_maximum_and_complete_release():
    errors = []
    metrics = audit_shared_growth(effective(), events(), errors)
    assert errors == []
    assert metrics == {"shared_growth_updates": 4, "shared_prefix_peak_tokens": 30,
                       "shared_growth_reserve_peak_tokens": 100}
    broken = events()
    broken[3]["shared_growth_tokens"] = 50
    broken[3]["total_working_set_tokens"] = 80
    audit_shared_growth(effective(), broken, errors)
    assert any("aggregate differs" in error for error in errors)


@pytest.mark.parametrize("fault", ["factory", "flag", "k", "backfill", "budget", "missing-state", "unreleased"])
def test_shared_growth_audit_refuses_mislabelled_or_inconsistent_runs(fault):
    config, rows = effective(), events()
    if fault == "factory":
        config["components"]["task_gate"]["factory"] = "agent.working_set_gate:WorkingSetGate"
    elif fault == "flag":
        config["parameters"].pop("shared_growth")
    elif fault == "k":
        config["parameters"]["max_k"] = 4
    elif fault == "backfill":
        config["parameters"]["backfill_window"] = 3
    elif fault == "budget":
        config["parameters"]["working_set_budget"] = 100
    elif fault == "missing-state":
        rows[3].pop("prefix_tokens")
    elif fault == "unreleased":
        rows = rows[:-1]
    errors = []
    audit_shared_growth(config, rows, errors)
    assert errors


def cell(name, group, k, *, goodput=.05):
    row = {"correct": 15, "timeout": 0, "long_timeout_rate": 0.0,
           "short_success_p95": 10.0, "correct_per_s": goodput}
    return {"profile": {"profile": name, "group": group, "k": k,
                        "parameters": {} if group != "agentgate" else {
                            "working_set_budget": 65536, "reuse_low": .6, "shared_growth": True}},
            "rates": {rate: [dict(row) for _ in range(3)] for rate in ("light", "queued")}}


def test_shared_growth_selection_uses_same_matrix_fifo_and_remains_diagnostic(tmp_path, monkeypatch):
    development, tuning = tmp_path / "development", tmp_path / "tuning"
    development.mkdir()
    tuning.mkdir()
    dev_design = {key: {} for key in ("resource", "agent", "pins", "data_sha256")}
    dev_design["split"] = {"development": {"sha256": "development-input"}}
    (development / "plan.json").write_text(json.dumps({"design": dev_design}))
    (tuning / "plan.json").write_text(json.dumps({"design": {
        "k_diagnostic": {"adaptive_backfill": "shared-growth"}}}))
    # Historical selection chooses K2. This study explicitly uses a fresh K1 control.
    dev_cells = {f"{group}-k{k}": cell(f"{group}-k{k}", group, k, goodput=.06 if k == 2 else .05)
                 for group in ("fifo", "kv") for k in (1, 2, 4)}
    current = {"fifo-k1": cell("fifo-k1", "fifo", 1),
               "shared-growth": cell("shared-growth", "agentgate", 1, goodput=.07)}
    monkeypatch.setattr(phase2_selection, "workload_cells", lambda path, stage: (
        (dev_cells, {}) if path == development else (current, {})))
    output = tmp_path / "evidence.json"
    monkeypatch.setattr(sys, "argv", ["phase2_selection", "k-diagnostic", "--development", str(development),
                                    "--tuning", str(tuning), "--output", str(output)])
    assert phase2_selection.main() == 0
    evidence = json.loads(output.read_text())
    assert evidence["status"] == "diagnostic" and evidence["chosen"] is None
    assert evidence["baseline"] == evidence["same_matrix_fifo"]["profile"]
    assert evidence["baseline"]["profile"] == "fifo-k1"
    assert set(evidence["candidates"]) == {"shared-growth"}
    assert all(row["passed"] for row in evidence["checks"]["shared-growth"].values())
