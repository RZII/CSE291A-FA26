"""Role C tuning (team plan §6, §8 C-2/C-3), checked without GPU results: the shared workload is a valid
development matrix for D, the derived tuning spec replays it with the plan's six groups and passes D's checks,
D's §6.3 rule behaves at its boundaries, and the record table shows what the rule decided."""

import csv
import inspect
import json
import platform
import tarfile
import tomllib
from collections import Counter
from pathlib import Path

import pytest

from agent.adaptive_k import AdaptiveKController
from agent.growth import build_growth_table
from agent.open_loop import load_task_gate
from agent.working_set_gate import WorkingSetGate
from scripts import phase2_c_tuning_spec
from scripts.phase2_aws_prepare import pins_toml
from scripts.phase2_c_table import mock_evidence, render
from scripts.phase2_c_tuning_spec import ADAPTIVE_K_CONFIG, checked_toml, replay_agent_config
from scripts.phase2_experiment import policy_args
from scripts.phase2_metrics import audit_effective_config
from scripts.phase2_plan import Blocked, SHARED_GROWTH_GATE, digest, file_hash, make_design, write_json
from scripts.phase2_runtime import component_refs
from scripts.phase2_selection import check_candidates

ROOT = Path(__file__).resolve().parent.parent
WORKLOAD = ROOT / "experiments" / "phase2_c_workload.toml"
ROLE_C = ROOT / "role_c"


def staged_split(tmp_path: Path) -> str:
    """C's manifests copied into tmp_path with the audit approved (D refuses the draft); returns a [split] table."""
    lines = ["[split]"]
    for name in ("development", "test", "audit"):
        value = json.loads((ROLE_C / f"{name}.json").read_text())
        if name == "audit":
            value["approved"] = True
        write_json(tmp_path / f"{name}.json", value)
        lines.append(f'{name} = {{ path = "{name}.json", sha256 = "{file_hash(tmp_path / f"{name}.json")}" }}')
    return "\n".join(lines) + "\n"


# Stands in for the runtime pins D's `phase2_aws_prepare prepare` collects on the instance.
PINS = {"project_commit": "0" * 40, "llama_commit": "1" * 40, "model_sha256": "2" * 64, "server_sha256": "3" * 64,
        "cmake_cache": {"path": "/home/ec2-user/llama.cpp/build/CMakeCache.txt", "sha256": "4" * 64},
        "gpu_name": "NVIDIA L4", "gpu_memory_mib": 23034, "driver_version": "580.95.05", "machine_class": "g6.2xlarge",
        "image_id": "ami-0123456789abcdef0",
        "runtime_artifacts": [{"path": "/home/ec2-user/llama.cpp/build/bin/libggml.so", "sha256": "5" * 64}]}


def development_spec(tmp_path: Path) -> Path:
    """Shaped like D's `prepare --development --split-audit` output: the workload, absolute [split] references to C's
    development manifest and audit, and the pins. The [agent] override (a dotted key) is a harmless default."""
    staged_split(tmp_path)  # C's manifests with the audit approved
    refs = "".join(f'{name} = {{ path = {json.dumps(str(tmp_path / f"{name}.json"))}, '
                   f'sha256 = "{file_hash(tmp_path / f"{name}.json")}" }}\n' for name in ("development", "audit"))
    spec = tmp_path / "development.toml"
    spec.write_text(WORKLOAD.read_text() + '\n[agent]\n"agent.max_steps" = 16\n\n[split]\n' + refs + "\n"
                    + pins_toml(PINS))
    return spec


def development_design(tmp_path: Path) -> dict:
    return make_design(development_spec(tmp_path), "development")


def test_workload_is_a_development_matrix_on_c_manifests(tmp_path):
    design = development_design(tmp_path)
    assert design["partition"] == "development"
    assert len(design["jobs"]) == 6 * 9 * 3  # scenarios x (3 FIFO K + 3 K x 2 KV budgets) x repeats
    development = {row["task_id"] for row in json.loads((ROLE_C / "development.json").read_text())["tasks"]}
    mixed = {tuple(row["task_id"] for row in trace["tasks"])
             for name, trace in design["traces"].items() if name.startswith("mixed-")}
    assert len(mixed) == 1  # light and queued, every repeat: the same tasks
    (tasks,) = mixed
    assert set(tasks) <= development
    assert Counter(task.split("-")[0] for task in tasks) == {"gsm8k": 5, "hotpotqa": 5, "longqa": 10}


# ---- C-3: the tuning spec derived from D's development spec ----

TASK_GATE = "agent.working_set_gate:WorkingSetGate"  # A's production gate (role_d/role_a_handoff.md)
ADAPTIVE_K = "agent.adaptive_k:AdaptiveKController"
FAKE_HEAD = "a" * 40


def development_out(tmp_path: Path, design: dict) -> Path:
    """Stands in for D's development results: plan.json, matrix-state.json and one completed mixed run."""
    out = tmp_path / "development-results"
    job = next(job for job in design["jobs"] if job["mix"] == "mixed")
    attempt = f"runs/{job['job_id']}/attempt-1"
    (out / attempt).mkdir(parents=True)
    write_json(out / "plan.json", {"design_sha256": digest(design), "design": design})
    write_json(out / "matrix-state.json", {"design_sha256": digest(design), "blocked_reason": None,
                                            "jobs": {job["job_id"]: {"state": "completed", "attempt": attempt}}})
    write_json(out / attempt / "effective.json", {"comparison": {
        "agent_config": replay_agent_config(design),
        "environment": {"python": platform.python_version(), "os": platform.platform()}}})
    return out


def baseline_evidence(tmp_path: Path, development: dict, out: Path) -> Path:
    """Stands in for D's GPU `phase2_selection baselines` output on those runs."""
    kv = {"profile": "kv-k2-b49152-m256-h900", "group": "kv", "k": 2,
          "parameters": {"kv_budget": 49152, "kv_margin_tokens": 256, "kv_headroom": 0.9}}
    path = tmp_path / "baseline.json"
    write_json(path, {
        "status": "selected", "stage": "development", "mode": "gpu", "candidates": {"mock": {}},
        "inputs": {"development_plan_sha256": file_hash(out / "plan.json")},
        "development_split": development["split"]["development"],
        "control": {key: development[key] for key in ("resource", "agent", "pins", "data_sha256")},
        "fifo": {"profile": "fifo-k2", "group": "fifo", "k": 2, "parameters": {}}, "kv": kv})
    return path


def staged_development(tmp_path: Path) -> dict:
    spec = development_spec(tmp_path)
    design = make_design(spec, "development")
    out = development_out(tmp_path, design)
    return {"--development-spec": spec, "--development-out": out, "--baseline": baseline_evidence(tmp_path, design, out),
            "--task-gate": TASK_GATE, "--out": tmp_path / "tuning.toml"}


def build(monkeypatch, args: dict, *extra: str) -> int:
    monkeypatch.setattr(phase2_c_tuning_spec, "clean_head", lambda: FAKE_HEAD)  # this test tree may be dirty
    monkeypatch.setattr("sys.argv", ["phase2_c_tuning_spec", *[str(x) for pair in args.items() for x in pair], *extra])
    return phase2_c_tuning_spec.main()


def formal_growth(tmp_path: Path) -> Path:
    """Synthetic complete development trajectory; this is an interface fixture, not a fitted result."""
    development = json.loads((tmp_path / "development.json").read_text())
    task = development["tasks"][0]
    identity = {"task_id": task["task_id"], "task_type": task["task_type"], "run_id": "fixture"}
    rows = [identity | {"event": "task_start"},
            identity | {"event": "request_end", "step": 1,
                        "timings": {"cache_n": 0, "prompt_n": 100, "predicted_n": 10}},
            identity | {"event": "task_end", "status": "answered", "steps": 1}]
    growth = tmp_path / "growth.json"
    write_json(growth, build_growth_table(
        development, {"synthetic-development-events": rows},
        manifest_sha256=file_hash(tmp_path / "development.json")))
    return growth


def test_builder_changes_four_things_and_d_accepts_the_result(tmp_path, monkeypatch):
    args = staged_development(tmp_path)
    growth = formal_growth(tmp_path)
    assert build(monkeypatch, args, "--task-gate-input", f"growth_table_path={growth}") == 0
    baseline, out = args["--baseline"], args["--out"]

    source, derived = tomllib.loads(args["--development-spec"].read_text()), tomllib.loads(out.read_text())
    unchanged = ("pins", "scenario", "selections", "components")
    assert {k: v for k, v in derived.items() if k not in unchanged} == {k: v for k, v in source.items() if k not in unchanged}
    assert derived["scenario"] == {k: v for k, v in source["scenario"].items() if k.startswith("mixed-")}  # 1
    assert derived["pins"] == PINS | {"project_commit": FAKE_HEAD}  # 2
    assert derived["selections"] == {"baseline": {"path": str(baseline), "sha256": file_hash(baseline)}}  # 3
    gate, adaptive = derived["components"]["task_gate"], derived["components"]["adaptive_k"]  # 4
    assert gate["kind"] == adaptive["kind"] == "production"
    assert gate["factory"] == TASK_GATE and gate["path"] == str(ROOT / "agent" / "working_set_gate.py")
    assert gate["inputs"] == {"growth_table_path": {"path": str(growth), "sha256": file_hash(growth)}}
    assert adaptive["factory"] == ADAPTIVE_K and adaptive["config"] == ADAPTIVE_K_CONFIG
    assert adaptive["path"] == str(ROOT / "agent" / "adaptive_k.py")
    # The frozen settings are B's code defaults, and they are all of B's settings outside the plan's grid.
    defaults = {name: p.default for name, p in inspect.signature(AdaptiveKController).parameters.items()}
    grid = {"initial_k", "min_k", "max_k", "reuse_low", "reuse_high", "window_requests"}
    assert ADAPTIVE_K_CONFIG == {key: value for key, value in defaults.items() if key not in grid}

    # D's planner accepts it: the plan's six groups on the development mixed traces, with D's KV choice.
    development = json.loads((args["--development-out"] / "plan.json").read_text())["design"]
    tuning = make_design(out, "tuning")
    assert len(tuning["jobs"]) == 6 * 2 * 3
    assert tuning["traces"] == {k: v for k, v in development["traces"].items() if k.startswith("mixed-")}
    profiles = {job["profile"]: job for job in tuning["jobs"]}
    assert sorted(profiles) == [f"agentgate-b{b}-r{r}" for b in (32768, 49152, 65536) for r in (1, 2)]
    for name, job in profiles.items():
        params = job["parameters"]
        assert (params["reuse_low"], params["reuse_high"]) == ((0.4, 0.7) if name.endswith("r1") else (0.6, 0.85))
        assert job["k"] == 2  # initial K
        assert params | json.loads(baseline.read_text())["kv"]["parameters"] == params
        assert (params["min_k"], params["max_k"], params["window_requests"]) == (1, 4, 20)
    assert replay_agent_config(tuning) == replay_agent_config(development)

    # D's run-time component check passes, and A's gate and B's controller accept the exact config every job
    # passes them (the gate is built the way D's open-loop runner builds it).
    components = component_refs(tuning, tmp_path, {"agentgate"})
    assert components["task_gate"]["config"] == {"growth_table_path": str(growth)}
    for job in tuning["jobs"]:
        runner, scheduler = policy_args(job, components)
        gate = load_task_gate(runner[runner.index("--task-gate") + 1],
                              json.loads(runner[runner.index("--task-gate-config") + 1]))
        assert isinstance(gate, WorkingSetGate) and gate.budget == job["parameters"]["working_set_budget"]
        options = json.loads(scheduler[scheduler.index("--adaptive-config") + 1])
        assert AdaptiveKController(**options).config == options


def test_k_diagnostic_preserves_original_controls(tmp_path, monkeypatch):
    args = staged_development(tmp_path)
    growth = formal_growth(tmp_path)
    assert build(monkeypatch, args, "--task-gate-input", f"growth_table_path={growth}") == 0
    original = make_design(args["--out"], "tuning")
    original_path = tmp_path / "original-plan.json"
    write_json(original_path, {"design": original, "design_sha256": digest(original)})
    spec = tomllib.loads(args["--out"].read_text())
    spec["k_diagnostic"] = {
        "profile": "agentgate-b65536-r2",
        "original_plan": {"path": str(original_path), "sha256": file_hash(original_path)},
    }
    diagnostic = tmp_path / "diagnostic.toml"
    diagnostic.write_text(checked_toml(spec))
    design = make_design(diagnostic, "k-diagnostic")
    assert design["traces"] == original["traces"]
    assert len(design["jobs"]) == 18
    assert Counter(job["parameters"]["max_k"] for job in design["jobs"]) == {1: 6, 2: 6, 4: 6}
    components = component_refs(design, tmp_path, {"agentgate"})
    for job in design["jobs"]:
        runner, scheduler = policy_args(job, components)
        assert "--task-gate" in runner
        options = json.loads(scheduler[scheduler.index("--adaptive-config") + 1])
        controller = AdaptiveKController(**options)
        assert controller.config["min_k"] == controller.k_current == 1
        assert controller.config["max_k"] == job["parameters"]["max_k"]
        assert job["parameters"]["working_set_budget"] == 65536
        assert options["reuse_low"] == 0.6 and options["reuse_high"] == 0.85
    with pytest.raises(Blocked, match="applies only"):
        make_design(diagnostic, "tuning")
    spec["k_diagnostic"]["max_k"] = [1]
    diagnostic.write_text(checked_toml(spec))
    first_phase = make_design(diagnostic, "k-diagnostic")
    assert first_phase["traces"] == original["traces"]
    assert len(first_phase["jobs"]) == 6
    assert all(job["k"] == job["parameters"]["min_k"] == job["parameters"]["max_k"] == 1
               for job in first_phase["jobs"])
    assert digest(first_phase) != digest(design)
    strict_plan = tmp_path / "strict-k1.json"
    write_json(strict_plan, {"design": first_phase, "design_sha256": digest(first_phase)})
    spec["k_diagnostic"]["backfill"] = {"window": 2, "max_skips": 2,
                                     "strict_plan": {"path": str(strict_plan), "sha256": file_hash(strict_plan)}}
    diagnostic.write_text(checked_toml(spec))
    backfill = make_design(diagnostic, "k-diagnostic")
    assert backfill["traces"] == first_phase["traces"]
    assert len(backfill["jobs"]) == 6
    assert backfill["k_diagnostic"]["strict_design_sha256"] == digest(first_phase)
    strict_by_trace = {job["trace"]: job for job in first_phase["jobs"]}
    for job in backfill["jobs"]:
        prior = strict_by_trace[job["trace"]]
        assert job["k"] == prior["k"] == 1
        assert job["parameters"] == prior["parameters"] | {"backfill_window": 2, "backfill_max_skips": 2}
        runner, scheduler = policy_args(job, components)
        assert runner[-4:] == ["--backfill-window", "2", "--backfill-max-skips", "2"]
        assert scheduler == policy_args(prior, components)[1]
    spec["k_diagnostic"].pop("backfill")
    comparison = {key: {} for key in ("resource", "agent_config", "pins", "data_sha256", "environment")}
    comparison["partition"] = first_phase["partition"]
    effective = {"mode": first_phase["mode"], "stage": first_phase["stage"], "comparison": comparison}
    errors = []
    audit_effective_config(effective, [], [], errors)
    assert not errors
    comparison["partition"] = "test"
    audit_effective_config(effective, [], [], errors)
    assert errors == ["K diagnostic requires GPU measurements on the development partition"]
    spec["k_diagnostic"]["max_k"] = [1, 1]
    diagnostic.write_text(checked_toml(spec))
    with pytest.raises(Blocked, match="distinct"):
        make_design(diagnostic, "k-diagnostic")
    spec["k_diagnostic"]["max_k"] = [1]
    spec["scenario"]["mixed-queued"]["interval_s"] = 4.0
    diagnostic.write_text(checked_toml(spec))
    with pytest.raises(Blocked, match="differs from original"):
        make_design(diagnostic, "k-diagnostic")


def shared_growth_diagnostic(tmp_path, monkeypatch):
    args = staged_development(tmp_path)
    growth = formal_growth(tmp_path)
    assert build(monkeypatch, args, "--task-gate-input", f"growth_table_path={growth}") == 0
    original = make_design(args["--out"], "tuning")
    original_path = tmp_path / "original-tuning-plan.json"
    write_json(original_path, {"design": original, "design_sha256": digest(original)})
    spec = tomllib.loads(args["--out"].read_text())
    gate = spec["components"]["task_gate"]
    spec["k_diagnostic"] = {
        "profile": "agentgate-b65536-r2", "adaptive_backfill": "shared-growth",
        "original_plan": {"path": str(original_path), "sha256": file_hash(original_path)},
        "base_gate": {"path": gate["path"], "sha256": gate["sha256"]},
    }
    source = ROOT / "agent/shared_growth_gate.py"
    gate.update(factory=SHARED_GROWTH_GATE, path=str(source), sha256=file_hash(source))
    return tmp_path / "shared-growth.toml", spec, original


def test_shared_growth_plan_has_twelve_matched_development_only_jobs(tmp_path, monkeypatch):
    path, spec, original = shared_growth_diagnostic(tmp_path, monkeypatch)
    path.write_text(checked_toml(spec))
    design = make_design(path, "k-diagnostic")
    assert design["traces"] == original["traces"]
    assert design["partition"] == "development"
    assert len(design["jobs"]) == 12
    assert Counter(job["profile"] for job in design["jobs"]) == {
        "fifo-k1": 6, "agentgate-b65536-r2-shared-growth-k1": 6,
    }
    for trace in design["traces"]:
        matched = [job for job in design["jobs"] if job["trace"] == trace]
        assert {job["group"] for job in matched} == {"fifo", "agentgate"}
        assert {job["k"] for job in matched} == {1}
    gate = spec["components"]["task_gate"]
    components = {"task_gate": gate | {"config": {"growth_table_path": gate["inputs"]["growth_table_path"]["path"]}},
                  "adaptive_k": spec["components"]["adaptive_k"]}
    for job in design["jobs"]:
        runner, scheduler = policy_args(job, components)
        if job["group"] == "fifo":
            assert runner == scheduler == []
            continue
        params = job["parameters"]
        assert params["shared_growth"] is True and params["working_set_budget"] == 65536
        assert (params["min_k"], params["max_k"], params["backfill_window"], params["backfill_max_skips"]) == (1, 1, 2, 2)
        assert params["reuse_low"] == .6 and params["reuse_high"] == .85
        assert not params.get("elastic_tool_reservation") and "restore_credit_tokens" not in params
        assert runner[runner.index("--task-gate") + 1] == SHARED_GROWTH_GATE
        gate_instance = load_task_gate(SHARED_GROWTH_GATE, json.loads(runner[runner.index("--task-gate-config") + 1]))
        assert gate_instance.budget == 65536
        options = json.loads(scheduler[scheduler.index("--adaptive-config") + 1])
        assert options["initial_k"] == options["min_k"] == options["max_k"] == 1


@pytest.mark.parametrize("alteration", ["wrong-factory", "wrong-mode", "wrong-source", "wrong-input", "wrong-profile"])
def test_shared_growth_plan_refuses_misbound_mode_factory_or_original_inputs(tmp_path, monkeypatch, alteration):
    path, spec, _ = shared_growth_diagnostic(tmp_path, monkeypatch)
    gate = spec["components"]["task_gate"]
    if alteration == "wrong-factory":
        gate["factory"] = TASK_GATE
    elif alteration == "wrong-mode":
        spec["k_diagnostic"]["adaptive_backfill"] = "standard"
    elif alteration == "wrong-source":
        gate.update(path=str(ROOT / "agent/working_set_gate.py"), sha256=file_hash(ROOT / "agent/working_set_gate.py"))
    elif alteration == "wrong-input":
        gate["inputs"]["growth_table_path"]["sha256"] = "f" * 64
    elif alteration == "wrong-profile":
        spec["k_diagnostic"]["profile"] = "agentgate-b49152-r2"
    path.write_text(checked_toml(spec))
    with pytest.raises(Blocked):
        make_design(path, "k-diagnostic")


@pytest.mark.parametrize("case,message", [
    ("historical", "not a historical pilot"),
    ("unfrozen", "not a historical pilot"),
    ("wrong manifest", "different frozen development manifest"),
    ("missing", "requires --task-gate-input growth_table_path"),
])
def test_formal_working_set_gate_refuses_unfitted_or_mismatched_growth_inputs(
        tmp_path, monkeypatch, capsys, case, message):
    args = staged_development(tmp_path)
    growth = formal_growth(tmp_path)
    if case == "historical":
        growth.write_bytes((ROOT / "role_b" / "growth-historical.json").read_bytes())
    elif case == "unfrozen":
        edit_json(growth, lambda value: value.update(manifest_frozen=False))
    elif case == "wrong manifest":
        edit_json(growth, lambda value: value.update(manifest_sha256="0" * 64))
    extra = [] if case == "missing" else ["--task-gate-input", f"growth_table_path={growth}"]
    with pytest.raises(SystemExit) as error:
        build(monkeypatch, args, *extra)
    assert error.value.code == 2
    assert message in capsys.readouterr().err
    assert not args["--out"].exists()


def test_replayed_agent_config_matches_a_real_d_run():
    """B's AWS pilot ran on D's harness; the builder must reproduce the agent config and read the environment
    fields exactly as D's run recorded them (otherwise its pre-flight check means nothing)."""
    with tarfile.open(ROOT / "results/part-b-aws-20261201/raw-logs.tar.gz") as tar:
        plan = json.load(tar.extractfile("part-b-aws/results/plan.json"))
        run = "part-b-aws/results/runs/mixed-queued-r0--fixed-k2/attempt-1796169956416737627/effective.json"
        recorded = json.load(tar.extractfile(run))["comparison"]
    assert replay_agent_config(plan["design"]) == recorded["agent_config"], \
        "config.toml or agent/config.py changed since the GPU runs: new runs are not comparable with old ones"
    assert recorded["agent_config"]["llm"]["read_timeout_s"] == plan["design"]["resource"]["network_timeout_s"]
    assert {"python", "os"} <= recorded["environment"].keys()


def edit_json(path: Path, change) -> None:
    value = json.loads(path.read_text())
    change(value)
    write_json(path, value)


@pytest.mark.parametrize("case, message", [
    ("spec not behind the plan", "does not reproduce"),  # e.g. a recalibrated interval
    ("baseline from another plan", "not selected from"),
    ("agent config drift", "['agent_config']"),
    ("python drift", "['python']"),
    ("no completed runs", "no completed mixed"),
    ("test fixture gate", "test fixtures"),
    ("missing gate module", "agent.no_such_module"),
    ("bad gate input", "NAME=PATH"),
    ("out elsewhere", "next to --development-spec"),
])
def test_builder_refuses_and_writes_nothing(tmp_path, monkeypatch, capsys, case, message):
    args = staged_development(tmp_path)
    results = args["--development-out"]
    effective = results / next(iter(json.loads((results / "matrix-state.json").read_text())["jobs"].values()))["attempt"] / "effective.json"
    extra = []
    if case == "spec not behind the plan":
        args["--development-spec"] = tmp_path / "development-old.toml"
        args["--development-spec"].write_text((tmp_path / "development.toml").read_text()
                                              .replace("interval_s = 3.0", "interval_s = 2.0"))
    elif case == "baseline from another plan":
        edit_json(args["--baseline"], lambda v: v["inputs"].update(development_plan_sha256="0" * 64))
    elif case == "agent config drift":
        edit_json(effective, lambda v: v["comparison"]["agent_config"]["agent"].update(max_steps=8))
    elif case == "python drift":
        edit_json(effective, lambda v: v["comparison"]["environment"].update(python="3.13.0"))
    elif case == "no completed runs":
        edit_json(results / "matrix-state.json", lambda v: [job.update(state="failed") for job in v["jobs"].values()])
    elif case == "test fixture gate":
        args["--task-gate"] = "tests.fixtures.phase2_policies:OneAtATimeGate"
    elif case == "missing gate module":
        args["--task-gate"] = "agent.no_such_module:Gate"
    elif case == "bad gate input":
        extra = ["--task-gate-input", "growth_table_path"]
    elif case == "out elsewhere":
        (tmp_path / "other").mkdir()
        args["--out"] = tmp_path / "other" / "tuning.toml"
    with pytest.raises(SystemExit) as exit_:
        build(monkeypatch, args, *extra)
    assert exit_.value.code == 2 and message in capsys.readouterr().err
    assert not args["--out"].exists()


def test_builder_keeps_an_existing_spec_and_needs_a_clean_pinned_checkout(tmp_path, monkeypatch):
    clean_head = phase2_c_tuning_spec.clean_head  # build() replaces it
    args = staged_development(tmp_path)
    args["--out"].write_text("keep\n")
    with pytest.raises(SystemExit):
        build(monkeypatch, args)
    assert args["--out"].read_text() == "keep\n"

    template = tmp_path / "template.toml"
    template.write_text(WORKLOAD.read_text())
    with pytest.raises(ValueError, match="pinned development spec"):
        phase2_c_tuning_spec.tuning_spec(template, args["--baseline"], TASK_GATE, ADAPTIVE_K, {})

    def git(status):
        return lambda *argv: status if "status" in argv else FAKE_HEAD
    monkeypatch.setattr(phase2_c_tuning_spec, "command", git(" M agent/task_gate.py"))
    with pytest.raises(ValueError, match="commit or stash"):
        clean_head()
    monkeypatch.setattr(phase2_c_tuning_spec, "command", git(""))
    assert clean_head() == FAKE_HEAD


def test_toml_writer_round_trips_spec_values():
    value = {"seed": 291, "flag": True, "kv_headrooms": [0.9], "agent": {"agent.max_steps": 16, "名字 🙂": "ü"},
             "scenario": {"mixed-light": {"interval_s": 45.0, "mix": "mixed"}},
             "pins": {"image_id": "ami-0", "cmake_cache": {"path": "/a b/ü.txt", "sha256": "4" * 64},
                      "runtime_artifacts": [{"path": "/x\"y.so", "sha256": "5" * 64}]},
             "components": {"task_gate": {"kind": "production", "inputs": {}}}}
    assert tomllib.loads(checked_toml(value)) == value
    with pytest.raises(ValueError):
        checked_toml({"name": "a\x7fb"})  # TOML strings cannot hold DEL; refuse rather than write a broken spec


# ---- §6.3 at its boundaries: plan-size runs with 10 long tasks, three runs per arrival rate ----

FIXED = dict(correct=[15, 15, 15], long_timeouts=[1, 0, 1], p95=[40.0, 40.0, 40.0], cps=[0.010] * 3)


def cell(budget=32768, pair=1, light=None, queued=None):
    def runs(correct, long_timeouts, p95, cps):
        return [{"correct": c, "timeout": t, "long_timeout_rate": t / 10, "short_success_p95": p, "correct_per_s": s}
                for c, t, p, s in zip(correct, long_timeouts, p95, cps)]

    profile = {"profile": f"agentgate-b{budget}-r{pair}", "group": "agentgate", "k": 2,
               "parameters": {"working_set_budget": budget, "reuse_low": (0.4, 0.6)[pair - 1]}}
    return {"profile": profile, "rates": {"light": runs(**FIXED | (light or {})),
                                          "queued": runs(**FIXED | (queued or {}))}}


@pytest.mark.parametrize("queued, passed", [
    ({}, True),                                                 # identical to the baseline
    ({"long_timeouts": [1, 1, 1]}, True),                       # one more long timeout in 30 tasks: +3.3pp
    ({"long_timeouts": [2, 1, 1]}, False),                      # two more: +6.7pp > +5pp
    ({"p95": [44.0, 44.0, 44.0]}, True),                        # exactly 1.10x
    ({"p95": [44.0, 44.0, 44.1]}, False),
    ({"correct": [15, 15, 14], "cps": [0.02] * 3}, False),      # one fewer correct loses even when much faster
    ({"p95": [40.0, None, 40.0]}, False),                       # a run with no successful short task
])
def test_rule_boundaries_and_both_rates_required(queued, passed):
    result = check_candidates({"c": cell(queued=queued)}, cell())
    assert result["checks"]["c"]["light"]["passed"] is True
    assert result["checks"]["c"]["queued"]["passed"] is passed
    assert result["status"] == ("eligible" if passed else "no-eligible-candidate")
    assert result["chosen"] == (cell()["profile"] if passed else None)


def test_ties_follow_plan_order_and_rates_weigh_equally():
    grid = {f"{b}-{p}": cell(b, p) for b in (65536, 49152, 32768) for p in (2, 1)}  # reverse insertion order
    assert check_candidates(grid, cell())["chosen"]["profile"] == "agentgate-b32768-r1"
    grid["32768-1"] = cell(32768, 1, queued={"correct": [14, 14, 14]})
    assert check_candidates(grid, cell())["chosen"]["profile"] == "agentgate-b32768-r2"
    even = cell(32768, 1, light={"cps": [0.019] * 3}, queued={"cps": [0.019] * 3})
    for fast in ("light", "queued"):  # mean (0.030 + 0.010) / 2 = 0.020 beats 0.019 only with equal weights
        uneven = cell(65536, 2, **{fast: {"cps": [0.030] * 3}})
        assert check_candidates({"u": uneven, "e": even}, cell())["chosen"] == uneven["profile"]


# ---- record table ----

def test_table_shows_d_decision_and_every_run(tmp_path):
    baseline, tuning = mock_evidence()
    markdown, rows = render(baseline, tuning, mock=True)
    assert tuning["chosen"]["profile"] == "agentgate-b49152-r1"  # passes both rates; b32768-r2 is faster but fails
    sections = dict(zip(("summary", "light", "queued"), markdown.split("\n## ")[1:]))

    def parse(section):
        return {line.split(" | ")[0][2:]: line.split(" | ")[1:] for line in sections[section].splitlines()
                if line.startswith("| ") and not line.startswith("| 组")}

    summary = parse("summary")
    assert [name for name, cells in summary.items() if "**选中**" in cells[-1]] == ["agentgate-b49152-r1"]
    for name, checks in tuning["checks"].items():
        assert summary[name][2:4] == ["✓" if checks[rate]["passed"] else "✗" for rate in ("light", "queued")]
    for rate in ("light", "queued"):
        table = parse(rate)
        assert list(table)[0] == "fifo-k2" and table["fifo-k2"][-1] == "（对照） |"
        for name, checks in tuning["checks"].items():
            assert table[name][-1][0] == ("✓" if checks[rate]["passed"] else "✗")
    assert "✗ 缺失 short_success_p95" in markdown and "— [41.0, —, 41.0]" in markdown
    assert len(rows) == 7 * 2 * 3  # baseline + six groups, two rates, three runs
    assert Counter(row["profile"] for row in rows)["fifo-k2"] == 6

    with pytest.raises(ValueError, match="fixed-K"):
        render(baseline | {"fifo": {"profile": "fifo-k4"}}, tuning)
    with pytest.raises(ValueError, match="--tuning needs"):
        render(tuning, baseline)  # arguments swapped
    edited = json.loads(json.dumps(baseline))
    edited["candidates"]["fifo-k2"]["rates"]["queued"][0]["short_success_p95"] += 5
    with pytest.raises(ValueError, match="rows differ"):
        render(edited, tuning)


def test_table_cli_writes_markdown_and_csv(tmp_path, monkeypatch):
    from scripts import phase2_c_table

    monkeypatch.setattr("sys.argv", ["phase2_c_table", "--mock", "--out", str(tmp_path)])
    assert phase2_c_table.main() == 0
    assert (tmp_path / "tuning_table.md").read_text().startswith("# AgentGate 调参记录表")
    with open(tmp_path / "tuning_table.csv", newline="") as f:
        assert len(list(csv.DictReader(f))) == 42
