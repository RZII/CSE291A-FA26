"""Independent file fixtures for the shareable exporter; no HTTP/model calls."""

import json

import pytest

from scripts.phase2_profile_results import ARMS, digest, export_results, main


SECRET = "/home/private-person/account-123456789012/secret 10.20.30.40 MODEL_ANSWER_PRIVATE"


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def jsonl(path, values):
    path.write_text("".join(json.dumps(row) + "\n" for row in values))


@pytest.fixture
def results(tmp_path):
    out = tmp_path / "results"
    jobs = []
    for repeat in range(2):
        for arm in ARMS:
            shared = arm.startswith("shared-growth")
            params = {"retain_idle_slots": arm.endswith("-retain")}
            if shared:
                params |= {"shared_growth": True, "min_k": 1, "max_k": 1,
                           "working_set_budget": 65536, "backfill_window": 2,
                           "backfill_max_skips": 2, "kv_budget": 65536,
                           "kv_headroom": .9, "kv_margin_tokens": 256}
            jobs.append({"job_id": f"mixed-queued-r{repeat}--{arm}", "profile": arm,
                         "group": "agentgate" if shared else "fifo", "trace": f"mixed-queued-r{repeat}",
                         "replicate": repeat, "k": 1, "parameters": params, "arrival_rate": "queued"})
    traces = {}
    for repeat in range(2):
        trace = {"seed": 291, "tasks": [{"task_id": "dev1", "task_type": "longqa", "arrival_s": repeat}]}
        traces[f"mixed-queued-r{repeat}"] = trace | {"trace_sha256": digest(trace)}
    design = {"stage": "pilot", "mode": "gpu", "partition": "development", "profile_pilot": True,
              "jobs": jobs, "traces": traces}
    sha = digest(design)
    put(out / "plan.json", {"design": design, "design_sha256": sha})
    states = {}
    for job in jobs:
        arm = job["profile"]
        relative = f"runs/{job['job_id']}/attempt-1"
        attempt = out / relative
        comparison = {"trace_sha256": traces[job["trace"]]["trace_sha256"], "resource": {"ctx": 65536},
                      "agent_config": {}, "pins": {"private_path": SECRET}, "data_sha256": {},
                      "environment": {"private_path": SECRET}, "partition": "development"}
        effective = job | {"mode": "gpu", "matrix_sha256": sha, "comparison": comparison}
        counts = {"offered": 20, "correct": 18, "answered": 20, "failed": 0, "rejected": 0, "timeout": 0}
        group = {"counts": counts,
                 "latency": {"all": {"admission_wait_s": {"mean": .1}},
                             "success": {"end_to_end_s": {"p95": 2.}}}}
        span = {"fifo-k1": 10., "shared-growth-k1": 11., "fifo-k1-retain": 9.,
                "shared-growth-k1-retain": 9.5}[arm]
        summary = {"audit": {"valid": True, "errors": [], "warnings": [SECRET]},
                   "run": {"matrix_sha256": sha, "directory": SECRET, "job_id": job["job_id"]},
                   "tasks": {key: group for key in ("all", "short", "long", "gsm8k", "hotpotqa", "longqa")},
                   "throughput": {"makespan_s": span},
                   "policy": {"k_changes": 0, "active_request_reservation_peak_tokens": 120},
                   "raw_model_answer": SECRET}
        put(attempt / "effective.json", effective)
        put(attempt / "summary.json", summary)
        put(attempt / "status.json", {"state": "completed"})
        put(attempt / "trace.json", traces[job["trace"]])
        command = [SECRET, "--cache-ram", "8192"] + (["--no-cache-idle-slots"] if arm.endswith("-retain") else [])
        experiment = {"condition": {"params": {"k": 1}}, "started": 9.9, "llama_cmd": command,
                      "model_sha256": "a" * 64, "llama_version": "pinned", "gpu": SECRET,
                      "python_version": "3.14", "os_platform": "linux", "source_base_commit": "b" * 40,
                      "runtime_verified": {"slots": 8}}
        put(attempt / "experiment.json", experiment)
        scheduler = {"request_id": "r1", "task_id": "dev1", "task_type": "longqa", "step": "2",
                     "model_started_unix_s": 10., "model_request_ms": 100., "timestamp_unix_s": 9.9,
                     "queue_ms": 100., "k": 1, "policy_k_at_admit": 1,
                     "policy_reason": "within_budget", "policy_active_tokens_at_admit": 120,
                     "policy_budget_tokens": 58982}
        jsonl(attempt / "scheduler.jsonl", [scheduler])
        jsonl(attempt / "events.jsonl", [
            {"event": "request_prepared", "task_id": "dev1", "request_id": "r1", "count_ms": 10},
            {"event": "request_sent", "task_id": "dev1", "request_id": "r1", "ts": 9.9},
            {"event": "first_token", "task_id": "dev1", "request_id": "r1", "ts": 10.05},
            {"event": "request_end", "task_id": "dev1", "request_id": "r1", "secret": SECRET,
             "timings": {"prompt_ms": 20., "predicted_ms": 30., "cache_n": 10, "prompt_n": 10, "predicted_n": 5}},
        ])
        jsonl(attempt / "task_events.jsonl", [
            {"event": "run_start", "ts": 9., "elapsed_s": 0.},
            {"event": "task_start", "task_id": "dev1", "task_type": "longqa", "elapsed_s": 0., "arrival_s": 0.},
            {"event": "working_set_update", "elapsed_s": .1, "total_working_set_tokens": 70000},
            {"event": "working_set_update", "elapsed_s": .2, "total_working_set_tokens": 1000},
            {"event": "task_terminal", "task_id": "dev1", "task_type": "longqa", "elapsed_s": .3,
             "arrival_s": 0., "correct": True, "status": "completed"},
        ])
        log = ("0.00.001.000 " + SECRET + "\n"
               "0.00.001.500 llama_kv_cache: size = 9216.00 MiB ( 65536 cells,  36 layers,  8/1 seqs), "
               "K (f16): 4608.00 MiB, V (f16): 4608.00 MiB\n")
        if not arm.endswith("-retain"):
            log += ("0.00.002.000 init: idle slots will be saved to prompt cache and cleared upon starting a new task\n"
                    "0.00.010.000 updating prompt cache\n"
                    "0.00.011.000 prompt cache update took 1.00 ms\n"
                    "0.00.020.000 prompt_save:  - saving prompt with length 10, total state size = 10.000 MiB\n"
                    "0.00.030.000 \n")
        (attempt / "llama.log").write_text(log)
        states[job["job_id"]] = {"state": "completed", "attempt": relative}
    put(out / "matrix-state.json", {"design_sha256": sha, "jobs": states})
    return out


def attempt_for(results, arm="shared-growth-k1", repeat=0):
    return results / "runs" / f"mixed-queued-r{repeat}--{arm}" / "attempt-1"


def test_export_complete_four_arms_means_pairs_and_numeric_cache_without_leaking_text(results):
    report = export_results(results)
    assert report["valid"], report["error_counts"]
    assert report["four_arms_complete"] and report["same_environment"]
    assert report["valid_rounds"] == 8
    shared = report["arms"]["shared-growth-k1"]["means"]
    assert shared["working_set_over_budget_s"]["mean"] == pytest.approx(.1)
    assert shared["working_set_peak_tokens"]["mean"] == 70000
    assert shared["cache_outside_save_count"]["mean"] == 1
    assert shared["long_continuation_reuse"]["mean"] == .5
    assert shared["long_model_service_ms_mean"]["mean"] == 100
    retain = report["arms"]["shared-growth-k1-retain"]["means"]
    assert retain["cache_outside_save_count"]["mean"] == 0
    assert retain["cache_update_reported_s"]["mean"] == 0
    pair = next(row for row in report["paired_means"] if row["candidate"] == "fifo-k1-retain")
    assert pair["means"]["makespan_s"]["mean"] == -1
    assert pair["means"]["makespan_s"]["n"] == 2
    assert pair["means"]["makespan_s"]["sample_sd"] == 0
    rendered = json.dumps(report)
    for forbidden in (SECRET, "private-person", "123456789012", "10.20.30.40", "MODEL_ANSWER_PRIVATE", str(results)):
        assert forbidden not in rendered


@pytest.mark.parametrize("filename,key,new,code", [
    ("status.json", "state", "running", "attempt_not_valid_completed"),
    ("experiment.json", "llama_cmd", [SECRET, "--no-cache-idle-slots"], "actual_idle_flag_mismatch"),
])
def test_invalid_completed_status_or_actual_flag_is_not_exported(results, filename, key, new, code):
    path = attempt_for(results) / filename
    raw = json.loads(path.read_text())
    raw[key] = new
    put(path, raw)
    report = export_results(results)
    assert not report["valid"]
    assert report["valid_rounds"] == 7
    assert report["error_counts"][code] == 1
    assert not report["four_arms_complete"]


def test_environment_drift_and_trace_mismatch_are_reported_without_raw_values(results):
    path = attempt_for(results, repeat=1) / "experiment.json"
    raw = json.loads(path.read_text())
    raw["gpu"] = "different private gpu " + SECRET
    put(path, raw)
    path = attempt_for(results) / "effective.json"
    raw = json.loads(path.read_text())
    raw["comparison"]["trace_sha256"] = "e" * 64
    put(path, raw)
    report = export_results(results)
    assert not report["valid"]
    assert report["error_counts"]["environment_mismatch_or_unavailable"] == 1
    assert report["error_counts"]["actual_trace_differs_from_plan"] == 1
    assert report["error_counts"]["paired_trace_or_arm_mismatch"] == 1
    assert SECRET not in json.dumps(report)


def test_budget_failure_is_detected_from_raw_log(results):
    path = attempt_for(results) / "scheduler.jsonl"
    raw = json.loads(path.read_text())
    raw["policy_active_tokens_at_admit"] = 60000
    jsonl(path, [raw])
    report = export_results(results)
    assert not report["valid"]
    assert report["error_counts"]["request_admission_budget_violation"] == 1


def test_retained_arm_rejects_runtime_eager_offload_even_with_matching_command(results):
    path = attempt_for(results, "fifo-k1-retain") / "llama.log"
    path.write_text("0.00.001.999 init: idle slots will be saved to prompt cache\n")
    report = export_results(results)
    assert not report["valid"]
    assert report["error_counts"]["idle_slot_startup_evidence_mismatch"] == 1


def test_export_rejects_kv_precision_drift(results):
    path = attempt_for(results) / "llama.log"
    path.write_text(path.read_text().replace("V (f16)", "V (q8_0)"))
    report = export_results(results)
    assert not report["valid"]
    assert report["error_counts"]["missing_kv_precision_evidence"] == 1


def test_pending_state_and_escaped_attempt_path_fail_closed(results):
    path = results / "matrix-state.json"
    state = json.loads(path.read_text())
    records = list(state["jobs"].values())
    records[0]["state"] = "pending"
    records[1]["attempt"] = "../../" + SECRET
    put(path, state)
    report = export_results(results)
    assert not report["valid"]
    assert report["error_counts"]["matrix_attempt_incomplete"] == 1
    assert report["error_counts"]["attempt_path_outside_results"] == 1
    assert SECRET not in json.dumps(report)


def test_cli_prints_only_sanitized_json_and_invalid_inputs_do_not_expose_paths(results, capsys):
    assert main(["--results", str(results)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["valid"]
    assert main(["--results", str(results / SECRET)]) == 1
    rendered = capsys.readouterr().out
    assert json.loads(rendered)["valid"] is False
    assert SECRET not in rendered
