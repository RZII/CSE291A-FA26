"""No GPU or HTTP: verify four-arm development replay and actual-pin preparation."""
import copy
import json

import pytest

from scripts import phase2_profile_pilot
from scripts.phase2_c_tuning_spec import checked_toml
from scripts.phase2_metrics import verify_runtime_and_scoring
from scripts.phase2_plan import Blocked, make_design, read_json
from scripts.phase2_profile_pilot import AUDIT, DEVELOPMENT, GROWTH, REFERENCE, profile_spec


def specification(repeats=1):
    # Synthetic host identity proves that historical runtime pins are not copied.
    pins = read_json(REFERENCE)["design"]["pins"] | {
        "project_commit": "f" * 40, "driver_version": "test-new-host-driver"}
    return profile_spec(pins, REFERENCE, DEVELOPMENT, AUDIT, GROWTH, repeats)


@pytest.mark.parametrize("repeats", [1, 2])
def test_profile_pilot_pairs_four_k1_arms_on_the_exact_queued_development_trace(tmp_path, repeats):
    spec = specification(repeats)
    path = tmp_path / "profile-pilot.toml"
    path.write_text(checked_toml(spec))
    design = make_design(path, "pilot")
    assert design["profile_pilot"] is True and design["partition"] == "development"
    assert design["pins"] == spec["pins"]
    assert design["pins"]["driver_version"] != read_json(REFERENCE)["design"]["pins"]["driver_version"]
    assert len(design["jobs"]) == repeats * 4
    assert set(design["traces"]) == {f"mixed-queued-r{n}" for n in range(repeats)}
    original = read_json(REFERENCE)["design"]["traces"]["mixed-queued-r0"]
    for trace in design["traces"].values():
        assert trace == original
        assert len(trace["tasks"]) == 20
    for repeat in range(repeats):
        jobs = {job["profile"]: job for job in design["jobs"] if job["replicate"] == repeat}
        assert set(jobs) == {"fifo-k1", "shared-growth-k1", "fifo-k1-retain", "shared-growth-k1-retain"}
        for name, job in jobs.items():
            assert job["k"] == 1
            assert job["parameters"].get("retain_idle_slots", False) == name.endswith("-retain")
            if name.startswith("shared-growth"):
                params = job["parameters"]
                assert params["shared_growth"] is True
                assert (params["min_k"], params["max_k"], params["backfill_window"], params["backfill_max_skips"]) == (1, 1, 2, 2)
                assert params["working_set_budget"] == params["kv_budget"] == 65536
    assert "k_diagnostic" not in design and "freeze_sha256" not in design


@pytest.mark.parametrize("fault", ["interval", "counts", "seed", "factory", "controller", "growth", "part-b", "stage"])
def test_profile_pilot_refuses_changed_workload_components_or_stage(tmp_path, fault):
    spec = specification()
    if fault == "interval":
        spec["scenario"]["mixed-queued"]["interval_s"] = 1.0
    elif fault == "counts":
        spec["scenario"]["mixed-queued"]["gsm8k"] = 4
    elif fault == "seed":
        spec["seed"] += 1
    elif fault == "factory":
        spec["components"]["task_gate"]["factory"] = "agent.working_set_gate:WorkingSetGate"
    elif fault == "controller":
        spec["components"]["adaptive_k"]["config"]["min_long_samples"] = 1
    elif fault == "growth":
        spec["components"]["task_gate"]["inputs"]["growth_table_path"]["sha256"] = "f" * 64
    elif fault == "part-b":
        spec["part_b_pilot"] = True
    path = tmp_path / "changed.toml"
    path.write_text(checked_toml(spec))
    with pytest.raises(Blocked):
        make_design(path, "tuning" if fault == "stage" else "pilot")


def test_profile_cli_uses_collected_current_host_pins(tmp_path, monkeypatch):
    pins = specification()["pins"]
    calls = []

    def collect(llama_dir, model, image_id):
        calls.append((llama_dir, model, image_id))
        return copy.deepcopy(pins)

    monkeypatch.setattr(phase2_profile_pilot, "collect_pins", collect)
    output = tmp_path / "pilot.toml"
    args = ["--llama-dir", str(tmp_path / "runtime"), "--model-file", str(tmp_path / "model.gguf"),
            "--image-id", "ami-current-host", "--repeats", "2", "--out", str(output)]
    assert phase2_profile_pilot.main(args) == 0
    assert calls == [((tmp_path / "runtime").resolve(), (tmp_path / "model.gguf").resolve(), "ami-current-host")]
    assert make_design(output, "pilot")["pins"] == pins
    original = output.read_bytes()
    with pytest.raises(SystemExit):
        phase2_profile_pilot.main(args)
    assert output.read_bytes() == original


@pytest.mark.parametrize("retained,flags,valid", [
    (False, [], True), (True, ["--no-cache-idle-slots"], True),
    (False, ["--no-cache-idle-slots"], False), (True, [], False),
    (True, ["--no-cache-idle-slots", "--no-cache-idle-slots"], False),
])
def test_runtime_audit_checks_native_idle_cache_launch_flag(tmp_path, retained, flags, valid):
    effective = {"mode": "fixture", "group": "fifo", "k": 1, "policy": "fifo",
                 "parameters": {"retain_idle_slots": retained}}
    experiment = {"runner_exit_code": 0, "finished": 10.0, "scheduler_cmd": [], "llama_cmd": ["llama-server", *flags],
                  "condition": {"params": {"k": 1, "policy": "fifo", "retain_idle_slots": retained}}}
    (tmp_path / "experiment.json").write_text(json.dumps(experiment))
    errors = []
    verify_runtime_and_scoring(tmp_path, effective, {}, [], errors)
    assert (not errors) is valid
    if not valid:
        assert errors == ["experiment.json: retain_idle_slots differs from the runtime launch flag"]
