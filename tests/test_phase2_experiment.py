import json
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from scripts.phase2_experiment import current_attempt, estimate
from scripts.phase2_plan import Blocked, digest, make_design, write_json
from scripts.phase2_runtime import authorization, component_refs, final_freeze
from scripts.phase2_selection import check_candidates, choose_baselines

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "experiments" / "phase2_role_d_pilot.toml"


def test_matrix_pins_replayed_items_and_candidate_grid():
    design = make_design(PILOT, "pilot")
    assert digest(design) == digest(make_design(PILOT, "pilot"))
    selected = [j for j in design["jobs"]
                if j["group"] == "fifo" and j["mix"] == "mixed" and j["arrival_rate"] in ("light", "queued")]
    assert len(selected) == 18
    assert {j["k"] for j in selected} == {1, 2, 4}
    mixed = [trace for name, trace in design["traces"].items() if name.startswith("mixed-")]
    assert len({tuple(row["task_id"] for row in t["tasks"]) for t in mixed}) == 1
    assert len({t["trace_sha256"] for t in mixed}) == 3
    assert estimate(design, 10, 1.0, 100, 0.08, retention_hours=24, setup_minutes=20)["runs"] == 189
    with pytest.raises(Blocked, match="manifest|selection"):
        make_design(PILOT, "final")


def test_formal_preflight_rejects_missing_components_and_unfrozen_or_unapproved_runs(tmp_path):
    design = {"stage": "final", "components": {}}
    with pytest.raises(Blocked, match="A task"):
        component_refs(design, tmp_path, {"fifo", "working-set", "agentgate"})
    with pytest.raises(Blocked, match="approval"):
        authorization(None, design, "xyz")
    with pytest.raises(Blocked, match="freeze"):
        final_freeze(None, "xyz")
    record = tmp_path / "approval.json"
    write_json(record, {"stage": "final", "design_sha256": "another", "approved_by": "fixture",
                        "expires_unix_s": time.time() + 300, "max_runtime_s": 10})
    with pytest.raises(Blocked, match="matrix"):
        authorization(record, design, "xyz")


def test_resume_reaudits_completed_label(tmp_path):
    job = {"job_id": "test"}
    attempt = tmp_path / "runs" / job["job_id"] / "attempt-0"
    attempt.mkdir(parents=True)
    write_json(attempt / "status.json", {"state": "completed"})
    write_json(attempt / "effective.json", {"mode": "fixture", "matrix_sha256": "abc", **job})
    assert current_attempt(tmp_path, job, "abc") is None
    assert json.loads((attempt / "status.json").read_text())["state"] == "invalid"


def cell(group, k, throughput, timeout, *, correct=4, long_timeout=0.05, p95=2):
    row = {"correct_per_s": throughput, "timeout": timeout, "correct": correct,
           "long_timeout_rate": long_timeout, "short_success_p95": p95}
    return {"profile": {"group": group, "k": k, "profile": f"{group}-{k}",
                        "parameters": {"working_set_budget": 32768, "reuse_low": 0.4}},
            "rates": {rate: [row.copy() for _ in range(3)] for rate in ("light", "queued")}}


def test_fixed_k_uses_equal_rate_weights_and_pdf_ties():
    cells = {f"{group}{k}": cell(group, k, 0.1, 1 if k == 1 else 0)
             for group in ("fifo", "kv") for k in (1, 2, 4)}
    assert {p["k"] for p in choose_baselines(cells).values()} == {2}
    for row in cells["fifo4"]["rates"]["queued"]:
        row["correct_per_s"] = 0.3
    for row in cells["fifo1"]["rates"]["light"]:
        row["correct_per_s"] = 0.35
    assert choose_baselines(cells)["fifo"]["k"] == 1


def test_tuning_disqualifies_missing_short_p95_and_lower_quality():
    baseline = cell("fifo", 2, 0.05, 1)
    missing = cell("agentgate", 2, 0.2, 0, p95=None)
    worse = cell("agentgate", 2, 0.2, 0, correct=3)
    eligible = cell("agentgate", 2, 0.06, 0, long_timeout=0.10, p95=2.19)
    result = check_candidates({"missing": missing, "worse": worse, "eligible": eligible}, baseline)
    assert result["chosen"] == eligible["profile"]
    assert result["checks"]["missing"]["light"]["missing"] == ["short_success_p95"]
    assert result["checks"]["worse"]["queued"]["passed"] is False


def local_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_for(path, process):
    until = time.monotonic() + 3
    while time.monotonic() < until:
        if process.poll() is not None:
            raise AssertionError("fixture process exited before HTTP readiness")
        try:
            with urllib.request.urlopen(path, timeout=0.1) as response:
                return json.load(response)
        except OSError:
            time.sleep(0.02)
    raise AssertionError("fixture process was not ready")


def test_adaptive_success_and_feedback_contract(tmp_path):
    runtime_port, scheduler_port = local_port(), local_port()
    backend = f"http://127.0.0.1:{runtime_port}"
    origin = f"http://127.0.0.1:{scheduler_port}"
    log = tmp_path / "scheduler.jsonl"
    runtime = subprocess.Popen([sys.executable, str(ROOT / "tests/fixtures/phase2_backend.py"),
                                "--port", str(runtime_port), "--service-s", "0.01"], cwd=ROOT,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    scheduler = None
    try:
        wait_for(backend + "/health", runtime)
        cfg = json.dumps({"min_k": 1, "initial_k": 1, "max_k": 2})
        scheduler = subprocess.Popen([sys.executable, str(ROOT / "scheduler.py"), "--phase2-status",
                                      "--k", "1", "--policy", "kv-admission", "--kv-budget", "1000",
                                      "--kv-margin-tokens", "0", "--adaptive-k",
                                      "tests.fixtures.phase2_policies:IncreaseAfterFirstRequest",
                                      "--adaptive-config", cfg, "--port", str(scheduler_port),
                                      "--model-url", backend + "/v1/chat/completions", "--log", str(log)],
                                     cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_for(origin + "/phase2/status", scheduler)
        for step in (1, 2):
            body = {"model": "fixture", "messages": [{"role": "user", "content": "question"}],
                    "max_tokens": 20, "stream": True}
            request = urllib.request.Request(origin + "/v1/chat/completions", data=json.dumps(body).encode(),
                                            headers={"Content-Type": "application/json", "X-Run-ID": "fixture",
                                                     "X-Task-ID": "test", "X-Task-Type": "longqa", "X-Agent-ID": "a",
                                                     "X-Request-ID": str(step), "X-Step-ID": str(step)})
            with urllib.request.urlopen(request, timeout=2) as response:
                assert b"data: [DONE]" in response.read()
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        assert rows[0]["policy_k_at_admit"] == 1 and rows[0]["policy_k_current"] == 2
        assert rows[1]["policy_k_at_admit"] == 2
        assert rows[0]["policy_cache_n"] == 0 and rows[0]["policy_prompt_n"] == 20
        assert rows[0]["policy_feedback_window_valid"] is True
        assert rows[0]["task_type"] == "longqa"
        assert wait_for(origin + "/phase2/status", scheduler)["controller_error"] is False
    finally:
        for process in (scheduler, runtime):
            if process is not None:
                process.terminate()
                process.wait(timeout=5)


def test_frozen_manifests_reject_leakage_and_unreviewed_sources(tmp_path, monkeypatch):
    from scripts import phase2_plan

    development_id, test_id = "synthetic-development", "synthetic-test"
    catalog = {development_id: {"type": "longqa", "index": 0, "question": "First question"},
               test_id: {"type": "longqa", "index": 42, "question": "A new question"}}
    monkeypatch.setattr(phase2_plan, "task_catalog", lambda: catalog)
    split = {}

    def artifact(name, payload):
        path = tmp_path / (name + ".json")
        write_json(path, payload)
        split[name] = {"path": path.name, "sha256": phase2_plan.file_hash(path)}

    artifact("audit", {"approved": True, "method": "unit fixture", "known_observed_task_ids": [development_id]})
    artifact("development", {"partition": "development", "frozen": True,
                             "tasks": [{"task_id": development_id, "task_type": "longqa", "source_id": "shared"}]})
    test_manifest = {"partition": "test", "frozen": True,
                     "tasks": [{"task_id": test_id, "task_type": "longqa", "source_id": "shared"}]}
    artifact("test", test_manifest)
    with pytest.raises(Blocked, match="source IDs"):
        phase2_plan.manifests(tmp_path, split, need_test=True)
    test_manifest["tasks"][0]["source_id"] = "independent-source"
    artifact("test", test_manifest)
    _, test = phase2_plan.manifests(tmp_path, split, need_test=True)
    assert list(test) == [test_id]
    test_manifest["frozen"] = False
    artifact("test", test_manifest)
    with pytest.raises(Blocked, match="frozen=true"):
        phase2_plan.manifests(tmp_path, split, need_test=True)


def test_phase2_timestamp_survives_wall_clock_correction(monkeypatch):
    from agent import phase2_clock

    monotonic = iter((100.0, 100.1, 100.2))
    wall = iter((900.0, 898.0, 899.0))
    monkeypatch.setattr(phase2_clock.time, "monotonic", lambda: next(monotonic))
    monkeypatch.setattr(phase2_clock.time, "time", lambda: next(wall))
    timestamp = phase2_clock.anchored_timestamp(100.0, 900.0)
    observed = []
    for expected_wall in (900.0, 898.0, 899.0):
        assert phase2_clock.time.time() == expected_wall
        observed.append(timestamp())
    assert observed == pytest.approx([900.0, 900.1, 900.2])


def test_resume_refuses_a_different_final_freeze_without_reclassifying_evidence(tmp_path, monkeypatch):
    from scripts import phase2_metrics

    job = {"job_id": "frozen-job"}
    attempt = tmp_path / "runs" / job["job_id"] / "attempt-0"
    attempt.mkdir(parents=True)
    status = {"state": "completed"}
    write_json(attempt / "status.json", status)
    write_json(attempt / "effective.json",
               {"matrix_sha256": "abc", "job_id": job["job_id"], "freeze_sha256": "old-freeze"})
    monkeypatch.setattr(phase2_metrics, "analyze_run", lambda _: {"audit": {"valid": True}})
    with pytest.raises(Blocked, match="different freeze"):
        current_attempt(tmp_path, job, "abc", "new-freeze")
    assert current_attempt(tmp_path, job, "abc", "old-freeze") == attempt
    assert json.loads((attempt / "status.json").read_text()) == status


def test_aws_pilot_replays_identical_known_tasks_and_preserves_runtime_resources():
    design = make_design(ROOT / "experiments/phase2_role_d_aws_smoke.toml", "pilot")
    assert design["mode"] == "gpu"
    assert design["partition"] == "historical-development"
    assert (design["resource"]["ctx"], design["resource"]["np"], design["resource"]["cache_ram"]) == (65536, 8, 8192)
    jobs = {row["job_id"]: row for row in design["jobs"]}
    fifo = jobs["mixed-queued-r0--fifo-k2"]
    kv = jobs["mixed-queued-r0--kv-k2-b65536-m256-h900"]
    assert fifo["trace"] == kv["trace"]
    assert len(design["traces"][fifo["trace"]]["tasks"]) == 3


def test_runtime_version_validation_checks_repository_commit_token():
    from scripts.phase2_runtime import matches_runtime_commit

    pinned = "620d2225c" + "1" * 31
    assert matches_runtime_commit("version: 0.7.0-dev (build 11669, commit 620d2225c)", pinned)
    assert matches_runtime_commit("build 11669, commit 620d222", pinned)
    assert not matches_runtime_commit("commit 620d2225d; expected 620d2225c", pinned)
