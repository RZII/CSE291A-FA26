"""The B engineering pilot must not require or impersonate A's production gate."""
import json

import pytest

from scripts.phase2_experiment import policy_args
from scripts.phase2_metrics import verify_runtime_and_scoring
from scripts.phase2_plan import Blocked, make_design, profiles_for
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_part_b_pilot_pairs_fixed_and_adaptive_on_the_same_development_trace():
    design = make_design(ROOT / "experiments/phase2_part_b_pilot.toml", "pilot")
    jobs = {job["group"]: job for job in design["jobs"]}
    assert set(jobs) == {"kv", "adaptive-k"}
    assert jobs["kv"]["trace"] == jobs["adaptive-k"]["trace"]
    assert len(design["traces"][jobs["kv"]["trace"]]["tasks"]) == 14
    assert design["partition"] == "historical-development"
    components = {"adaptive_k": {"factory": "agent.adaptive_k:AdaptiveKController", "config": {}}}
    runner, scheduler = policy_args(jobs["adaptive-k"], components)
    assert runner == []
    assert scheduler[:2] == ["--adaptive-k", "agent.adaptive_k:AdaptiveKController"]


def test_part_b_pilot_cannot_be_relabelled_as_formal_tuning():
    with pytest.raises(Blocked, match="engineering pilot"):
        profiles_for("tuning", {"part_b_pilot": True, "resource": {"ctx": 65536}}, ROOT)


@pytest.mark.parametrize("group,adaptive_enabled,valid", [
    ("adaptive-k", True, True), ("agentgate", True, True), ("kv", False, True),
    ("adaptive-k", False, False), ("agentgate", False, False), ("kv", True, False),
])
def test_runtime_audit_checks_adaptive_controller_for_b_pilot_and_full_gate(
    tmp_path, group, adaptive_enabled, valid
):
    effective = {"mode": "fixture", "group": group, "k": 2, "policy": "kv-admission"}
    experiment = {"runner_exit_code": 0, "finished": 10.0,
                  "condition": {"params": {"k": 2, "policy": "kv-admission"}},
                  "scheduler_cmd": (["--adaptive-k", "agent.adaptive_k:AdaptiveKController"]
                                    if adaptive_enabled else [])}
    (tmp_path / "experiment.json").write_text(json.dumps(experiment))
    errors = []
    verify_runtime_and_scoring(tmp_path, effective, {}, [], errors)
    if valid:
        assert errors == []
    else:
        assert errors == ["experiment.json: adaptive request controller differs from effective group"]
