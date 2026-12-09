"""No GPU: the slot pilot plan, its launch flags, and the slot-aware scheduler against the fixture backend."""
import json
import subprocess
import sys
import urllib.request

import pytest

from scripts.phase2_c_tuning_spec import checked_toml
from scripts.phase2_experiment import policy_args
from scripts.phase2_plan import Blocked, SPLIT_SLOTS, make_design, read_json
from scripts.phase2_runtime import ROOT, verify_runtime_log
from scripts.phase2_selection import check_candidates
from scripts.phase2_slot_pilot import REFERENCE, slot_spec
from tests.test_phase2_experiment import local_port, wait_for


def design_for(tmp_path, repeats=3):
    pins = read_json(REFERENCE)["design"]["pins"] | {"project_commit": "f" * 40}
    path = tmp_path / "slot-pilot.toml"
    path.write_text(checked_toml(slot_spec(pins, repeats=repeats)))
    return make_design(path, "pilot")


def test_slot_pilot_pairs_three_k1_arms_on_the_formal_development_traces(tmp_path):
    design = design_for(tmp_path)
    assert design["slot_pilot"] is True and design["partition"] == "development"
    assert len(design["jobs"]) == 3 * 2 * 3
    original = read_json(REFERENCE)["design"]["traces"]
    assert set(design["traces"]) == {f"mixed-{rate}-r{n}" for rate in ("light", "queued") for n in range(3)}
    for name, trace in design["traces"].items():
        assert trace == original[name]
    parameters = {job["profile"]: (job["group"], job["k"], job["parameters"]) for job in design["jobs"]}
    assert parameters == {"fifo-k1": ("fifo", 1, {}), "fifo-k1-split3": ("fifo", 1, SPLIT_SLOTS),
                          "slot-aware-k1-split3": ("slot-aware", 1, SPLIT_SLOTS)}
    # The separate slots together hold no more KV than the baseline's shared pool.
    assert SPLIT_SLOTS["ctx"] <= design["resource"]["ctx"] and SPLIT_SLOTS["ctx"] % SPLIT_SLOTS["np"] == 0


def test_slot_pilot_is_a_pilot_only(tmp_path):
    pins = read_json(REFERENCE)["design"]["pins"] | {"project_commit": "f" * 40}
    path = tmp_path / "slot-pilot.toml"
    path.write_text(checked_toml(slot_spec(pins)))
    with pytest.raises(Blocked):
        make_design(path, "development")


def test_slot_aware_group_passes_slot_count_and_erase_to_the_scheduler():
    job = {"group": "slot-aware", "k": 1, "parameters": SPLIT_SLOTS}
    assert policy_args(job, {}) == ([], ["--slots", "3", "--erase-finished"])
    assert policy_args({"group": "fifo", "k": 1, "parameters": SPLIT_SLOTS}, {}) == ([], [])


def startup_log(slots, per_slot, total, unified):
    return (f"load_model: initializing, n_slots = {slots}, n_ctx_slot = {per_slot}, kv_unified = '{unified}'\n"
            f"llama_context: n_ctx                 = {total}\n"
            "llama_kv_cache:      CUDA0 KV buffer size =  9216.00 MiB\n"
            "chat template, example_format: 'x'\n"
            "load_tensors: offloaded 37/37 layers to GPU\n"
            "prompt cache is enabled, size limit: 8192 MiB\n"
            "print_info: file type   = Q8_0\n")


def test_runtime_log_check_follows_the_profile_kv_layout():
    shared = {"np": 8, "ctx": 65536, "cache_ram": 8192}
    split = shared | SPLIT_SLOTS
    assert verify_runtime_log(startup_log(8, 65536, 65536, "true"), shared)["slots"] == 8
    assert verify_runtime_log(startup_log(3, 21760, 65280, "false"), split)["slots"] == 3
    for log, settings in ((startup_log(3, 21760, 65280, "false"), shared),
                          (startup_log(8, 65536, 65536, "true"), split),
                          (startup_log(3, 22016, 66048, "false"), split)):
        with pytest.raises(Blocked):
            verify_runtime_log(log, settings)


def test_gate_accepts_candidates_without_agentgate_parameters():
    def cell(name, correct, per_s, p95):
        rows = [{"correct": correct, "timeout": 0, "long_timeout_rate": 0.0, "short_success_p95": p95,
                 "correct_per_s": per_s}]
        return {"profile": {"profile": name, "group": "fifo", "k": 1, "parameters": {}},
                "rates": {"light": rows, "queued": rows}}
    result = check_candidates({"faster": cell("faster", 15, 0.11, 11.0), "wrong": cell("wrong", 14, 0.12, 11.0)},
                              cell("fifo-k1", 15, 0.07, 26.0))
    assert result["chosen"]["profile"] == "faster"
    assert result["checks"]["wrong"]["queued"]["passed"] is False


def test_slot_aware_scheduler_keeps_a_task_on_its_slot(tmp_path):
    runtime_port, scheduler_port = local_port(), local_port()
    backend, origin = f"http://127.0.0.1:{runtime_port}", f"http://127.0.0.1:{scheduler_port}"
    log = tmp_path / "scheduler.jsonl"
    runtime = subprocess.Popen([sys.executable, str(ROOT / "tests/fixtures/phase2_backend.py"),
                                "--port", str(runtime_port), "--service-s", "0.01", "-np", "3"], cwd=ROOT,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    scheduler = None
    try:
        wait_for(backend + "/health", runtime)
        scheduler = subprocess.Popen([sys.executable, str(ROOT / "scheduler.py"), "--phase2-status", "--k", "1",
                                      "--policy", "slot-aware", "--slots", "3", "--port", str(scheduler_port),
                                      "--model-url", backend + "/v1/chat/completions", "--log", str(log)],
                                     cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_for(origin + "/phase2/status", scheduler)
        for number, task in enumerate(("a", "b", "a")):
            body = {"model": "fixture", "messages": [{"role": "user", "content": "question"}],
                    "max_tokens": 20, "stream": True}
            request = urllib.request.Request(origin + "/v1/chat/completions", data=json.dumps(body).encode(),
                                            headers={"Content-Type": "application/json", "X-Run-ID": "fixture",
                                                     "X-Task-ID": task, "X-Task-Type": "longqa", "X-Agent-ID": task,
                                                     "X-Request-ID": str(number), "X-Step-ID": str(number + 1)})
            with urllib.request.urlopen(request, timeout=2) as response:
                assert b"data: [DONE]" in response.read()
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        assert [row["policy"] for row in rows] == ["slot-aware"] * 3
        assert rows[0]["policy_slot"] != rows[1]["policy_slot"]
        assert rows[2]["policy_slot"] == rows[0]["policy_slot"] and rows[2]["policy_slot_resident"] is True
    finally:
        for process in (scheduler, runtime):
            if process is not None:
                process.terminate()
                process.wait(timeout=5)
