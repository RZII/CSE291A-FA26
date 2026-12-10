"""Plan or run the Phase 2 open-loop benchmarks on an existing localhost runtime host."""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import shlex
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from agent.config import load_config
from scripts import run_experiment as legacy
from scripts.phase2_plan import Blocked, GROUPS, checked_plan, digest, make_design, read_json, write_json
from scripts.phase2_runtime import authorization, component_refs, final_freeze, gpu_environment

ROOT = legacy.ROOT
STAGES = ("smoke", "pilot", "development", "tuning", "k-diagnostic", "final")


@contextmanager
def exclusive_run():
    path = ROOT / "work" / "phase2-runtime.lock"
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Blocked("a Phase 2 experiment already owns the localhost runtime") from error
        yield


def attempt_dirs(output: Path, job: str) -> list[Path]:
    return sorted((output / "runs" / job).glob("attempt-*"), reverse=True)


def status_for(attempt: Path) -> dict:
    path = attempt / "status.json"
    try:
        status = read_json(path)
        if not isinstance(status, dict) or "state" not in status:
            raise ValueError("attempt status must contain a state")
        return status
    except (OSError, ValueError) as error:
        return {"state": "invalid", "error": str(error)}


def current_attempt(output: Path, job: dict, sha: str, freeze_sha: str | None = None) -> Path | None:
    from scripts.phase2_metrics import analyze_run

    attempts = attempt_dirs(output, job["job_id"])
    if not attempts:
        return None
    attempt = attempts[0]
    old = status_for(attempt)
    if old.get("state") == "completed":
        try:
            effective = read_json(attempt / "effective.json")
            audit = analyze_run(attempt)["audit"]
            if (effective.get("matrix_sha256") == sha and effective.get("job_id") == job["job_id"]
                    and audit["valid"]):
                if effective.get("freeze_sha256") != freeze_sha:
                    raise Blocked("completed attempt uses a different freeze record; reuse that record or a new output directory")
                return attempt
            error = "; ".join(str(e) for e in audit["errors"]) or "saved attempt has wrong plan or job ID"
        except Blocked:
            raise
        except (OSError, ValueError, KeyError) as exc:
            error = str(exc)
        write_json(attempt / "status.json", old | {"state": "invalid", "error": error})
    elif old.get("state") == "running":
        write_json(attempt / "status.json", old | {"state": "failed", "ended_at": time.time(),
                                                   "error": "previous run interrupted before verification"})
    return None


def policy_args(job: dict, components: dict) -> tuple[list[str], list[str]]:
    _, task_gate, adaptive = GROUPS[job["group"]]
    params = job["parameters"]
    runner, scheduler = [], []
    if task_gate:
        component = components["task_gate"]
        options = component.get("config", {}) | {"working_set_budget": params["working_set_budget"]}
        if "restore_credit_tokens" in params:
            options["restore_credit_tokens"] = params["restore_credit_tokens"]
        runner += ["--task-gate", component["factory"], "--task-gate-config", json.dumps(options)]
        if "backfill_window" in params:
            runner += ["--backfill-window", str(params["backfill_window"]),
                       "--backfill-max-skips", str(params["backfill_max_skips"])]
    if job["group"] == "slot-aware":
        scheduler += ["--slots", str(params["np"]), "--erase-finished"]
    if adaptive:
        component = components["adaptive_k"]
        options = component.get("config", {}) | {
            key: params[key] for key in ("reuse_low", "reuse_high", "min_k", "max_k", "window_requests")
        } | {"initial_k": job["k"]}
        scheduler += ["--adaptive-k", component["factory"], "--adaptive-config", json.dumps(options)]
    return runner, scheduler


def run_attempt(attempt: Path, design: dict, job: dict, sha: str, environment: dict,
                components: dict, server: Path | None, model: Path | None, freeze_sha: str | None,
                approval: dict | None) -> dict:
    from scripts.phase2_metrics import analyze_run

    now = time.monotonic()
    status = {"state": "running", "started_at": time.time(), "matrix_sha256": sha, "job_id": job["job_id"]}
    write_json(attempt / "status.json", status)
    try:
        trace = design["traces"][job["trace"]]
        trace_path = attempt / "trace.json"
        write_json(trace_path, trace)
        resource = design["resource"]
        cfg = asdict(load_config(overrides=[f"{key}={json.dumps(value)}" for key, value in design["agent"].items()]
                                 + [f"llm.read_timeout_s={resource['network_timeout_s']}"]))
        cfg["llm"].pop("base_url")
        policy = GROUPS[job["group"]][0]
        common = {"trace_sha256": trace["trace_sha256"], "resource": resource, "agent_config": cfg,
                  "pins": design["pins"], "data_sha256": design["data_sha256"], "partition": design["partition"],
                  "environment": environment}
        effective = job | {"mode": design["mode"], "stage": design["stage"], "matrix_sha256": sha,
                           "policy": policy, "comparison": common, "freeze_sha256": freeze_sha,
                           "components": components, "approval_sha256": digest(approval) if approval else None,
                           "cost_estimate_usd": None}
        if design.get("profile_pilot") is True:
            effective |= {"profile_pilot": True,
                          "profile_reference_design_sha256": design["profile_reference_design_sha256"]}
        if "backfill_window" in job["parameters"]:
            diagnostic = design.get("k_diagnostic", {})
            if "strict_design_sha256" in diagnostic:
                effective["strict_backfill_control_sha256"] = diagnostic["strict_design_sha256"]
            elif not design.get("profile_pilot"):
                effective["adaptive_control_design_sha256"] = diagnostic["adaptive_control_design_sha256"]
        write_json(attempt / "effective.json", effective)
        runner, scheduler = policy_args(job, components)
        runner += ["--trace", str(trace_path), "--out-dir", str(attempt),
                   "--max-active-tasks", str(job["parameters"].get("agents", resource["agents"])),
                   "--task-queue-capacity", str(resource["task_queue_capacity"]),
                   "--tokenizer-url", f"http://127.0.0.1:{legacy.LLAMA_PORT}"]
        fixture = design["mode"] == "fixture"
        command = shlex.join([sys.executable, str(ROOT / "tests/fixtures/phase2_backend.py")]) if fixture else shlex.quote(str(server.resolve()))
        run_timeout = trace["tasks"][-1]["arrival_s"] + float(cfg["agent"]["task_timeout_s"]) + 30
        args = SimpleNamespace(llama_cmd=command, model="TEST FIXTURE" if fixture else str(model.resolve()),
                               network_timeout=resource["network_timeout_s"],
                               memory_interval=resource["memory_interval_s"], run_timeout_s=run_timeout)
        params = resource | design["agent"] | job["parameters"] | {"k": job["k"], "policy": policy}
        metadata = legacy.run_one(attempt, {"params": params, "repeat": job["replicate"]},
                                  [row["task_id"] for row in trace["tasks"]], args,
                                  phase2={"mode": design["mode"], "pins": design["pins"],
                                          "runner_args": runner, "scheduler_args": scheduler})
        effective["runtime"] = {field: metadata.get(field) for field in
                                ("model_sha256", "llama_version", "props", "runtime_verified", "source_base_commit",
                                 "gpu", "python_version", "os_platform")}
        effective["elapsed_wall_s"] = time.monotonic() - now
        if approval and isinstance(approval.get("instance_hourly_usd"), (float, int)):
            effective["cost_estimate_usd"] = effective["elapsed_wall_s"] / 3600 * approval["instance_hourly_usd"]
        write_json(attempt / "effective.json", effective)
        summary = analyze_run(attempt)
        write_json(attempt / "summary.json", summary)
        if metadata["runner_exit_code"] != 0:
            status |= {"state": "failed", "error": f"runner exit {metadata['runner_exit_code']}",
                       "interrupted": metadata.get("interrupted", False)}
        elif not summary["audit"]["valid"]:
            status |= {"state": "invalid", "error": "; ".join(map(str, summary["audit"]["errors"]))}
        else:
            status["state"] = "completed"
    except Blocked as error:
        status |= {"state": "blocked", "error": str(error)}
    except (OSError, ValueError, RuntimeError) as error:
        status |= {"state": "failed", "error": f"{type(error).__name__}: {error}"}
    except KeyboardInterrupt:
        status |= {"state": "failed", "error": "interrupted", "interrupted": True}
    finally:
        status["ended_at"] = time.time()
        status["duration_s"] = time.monotonic() - now
        if status["state"] == "running":
            status |= {"state": "failed", "error": "unexpected internal error"}
        write_json(attempt / "status.json", status)
    return status


def snapshot(out: Path, design: dict, sha: str, error: str | None = None) -> None:
    states = {}
    for job in design["jobs"]:
        paths = attempt_dirs(out, job["job_id"])
        states[job["job_id"]] = (status_for(paths[0]) | {"attempt": str(paths[0].relative_to(out))}
                                 if paths else {"state": "blocked" if error else "pending"})
    write_json(out / "matrix-state.json", {"design_sha256": sha, "blocked_reason": error, "jobs": states})


def filtered_jobs(args, design: dict) -> list[dict]:
    jobs = [job for job in design["jobs"] if
            (not getattr(args, "job", None) or job["job_id"] == args.job)
            and (not args.group or job["group"] == args.group)
            and (not args.mix or job["mix"] == args.mix)
            and (not args.arrival_rate or job["arrival_rate"] in args.arrival_rate)]
    if not jobs:
        raise ValueError("no experiment jobs match the requested filters")
    return jobs


def run(args, design: dict, sha: str) -> int:
    with exclusive_run():
        output = args.out.resolve()
        output.mkdir(parents=True, exist_ok=True)
        original = output / "plan.json"
        if original.exists():
            checked_plan(design, read_json(original))
        else:
            write_json(original, {"design_sha256": sha, "design": design})
        jobs = filtered_jobs(args, design)
        if output.exists() and any(attempt_dirs(output, job["job_id"]) for job in jobs) and not args.resume:
            raise Blocked("existing attempt history detected; use --resume to check it and preserve prior attempts")
        fixture = design["mode"] == "fixture"
        if fixture and any((args.approval, args.freeze, args.llama_server, args.model_file)):
            raise Blocked("smoke mode uses the isolated HTTP test fixture")
        freeze_sha = None
        failed = False
        try:
            if fixture:
                environment = {"backend": "TEST FIXTURE", "python": sys.version.split()[0]}
                components = {
                    "task_gate": {"kind": "fixture", "factory": "tests.fixtures.phase2_policies:OneAtATimeGate"},
                    "adaptive_k": {"kind": "fixture", "factory": "tests.fixtures.phase2_policies:IncreaseAfterFirstRequest"},
                } if any(j["group"] in {"working-set", "agentgate"} for j in design["jobs"]) else {}
                approve = None
            else:
                if design["stage"] == "final":
                    freeze_sha = final_freeze(args.freeze, sha)
                approve = authorization(args.approval, design, sha)
                if Path(approve.get("output_dir", "")).resolve() != output:
                    raise Blocked("GPU approval output_dir must match the experiment directory")
                components = component_refs(design, args.spec.resolve().parent, {job["group"] for job in design["jobs"]})
                environment = gpu_environment(design, args.spec.resolve().parent, args.llama_server, args.model_file)
            for port in (legacy.LLAMA_PORT, legacy.SCHEDULER_PORT):
                if legacy.port_open(port):
                    raise Blocked(f"TCP port {port} is already in use")
        except Blocked as error:
            snapshot(output, design, sha, str(error))
            raise
        ran = False
        invocation_wall_start = time.time()
        invocation_start = time.monotonic()
        approved_time_used = sum(
            status.get("duration_s", max(0, (status.get("ended_at") or invocation_wall_start) - status["started_at"]))
            for job in design["jobs"] for attempt in attempt_dirs(output, job["job_id"])
            if (status := status_for(attempt)).get("started_at") is not None
        )
        for job in jobs:
            if current_attempt(output, job, sha, freeze_sha):
                print(f"{job['job_id']} verified and skipped", flush=True)
                continue
            if approve:
                elapsed = time.monotonic() - invocation_start
                trace = design["traces"][job["trace"]]
                r = design["resource"]
                bound = (trace["tasks"][-1]["arrival_s"] + design["agent"]["agent.task_timeout_s"]
                         + 60 + 600 + r["drain_timeout_s"] + 15 + r["cooldown_s"])
                left = min(approve["max_runtime_s"] - approved_time_used - elapsed,
                           approve["expires_unix_s"] - time.time())
                if left < bound:
                    error = f"{job['job_id']} requires {bound:.0f}s reserved, approval leaves {left:.0f}s"
                    snapshot(output, design, sha, error)
                    raise Blocked(error)
            if ran and design["resource"]["cooldown_s"]:
                time.sleep(design["resource"]["cooldown_s"])
            attempt = output / "runs" / job["job_id"] / f"attempt-{time.time_ns()}"
            attempt.mkdir(parents=True)
            status = run_attempt(attempt, design, job, sha, environment, components,
                                 args.llama_server, args.model_file, freeze_sha, approve)
            print(f"{job['job_id']} {status['state']} {attempt}", flush=True)
            if status.get("error"):
                print(status["error"], file=sys.stderr, flush=True)
            snapshot(output, design, sha)
            ran = True
            failed |= status["state"] != "completed"
            if status.get("interrupted"):
                return 130
            if status["state"] == "blocked":
                snapshot(output, design, sha, status["error"])
                return 2
        snapshot(output, design, sha)
    return int(failed)


def estimate(design: dict, minutes_per_run: float, instance_hourly: float, size_gib: float,
             volume_monthly: float, *, retention_hours: float, setup_minutes: float) -> dict:
    numbers = (minutes_per_run, instance_hourly, size_gib, volume_monthly, retention_hours, setup_minutes)
    if any(not math.isfinite(v) or v < 0 for v in numbers) or minutes_per_run == 0:
        raise ValueError("cost inputs must be finite and nonnegative and minutes per run positive")
    count = len(design["jobs"])
    compute_hours = (count * minutes_per_run + setup_minutes + max(0, count - 1)
                     * design["resource"]["cooldown_s"] / 60) / 60
    compute = compute_hours * instance_hourly
    volume = (compute_hours + retention_hours) * size_gib * volume_monthly / 720
    return {"stage": design["stage"], "runs": count, "instance_hours": compute_hours, "instance_usd": compute,
            "ebs_gib": size_gib, "ebs_hours": compute_hours + retention_hours,
            "ebs_usd": volume, "total_compute_and_ebs_usd": compute + volume,
            "excludes": ["IPv4", "storage performance above gp3 baseline", "tax", "snapshots"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    cli = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "run", "estimate"):
        command = cli.add_parser(action)
        command.add_argument("--spec", required=True, type=Path)
        command.add_argument("--stage", required=True, choices=STAGES)
        command.add_argument("--group", choices=GROUPS)
        command.add_argument("--mix", choices=("short", "long", "mixed"))
        command.add_argument("--arrival-rate", action="append", choices=("light", "queued", "high"))
        if action in {"plan", "run"}:
            command.add_argument("--plan", type=Path, required=action == "run")
        if action == "run":
            command.add_argument("--out", type=Path, required=True)
            command.add_argument("--job", help="only run the specified job ID")
            command.add_argument("--resume", action="store_true")
            command.add_argument("--freeze", type=Path)
            command.add_argument("--approval", type=Path)
            command.add_argument("--llama-server", type=Path)
            command.add_argument("--model-file", type=Path)
        if action == "estimate":
            command.add_argument("--minutes-per-run", required=True, type=float)
            command.add_argument("--instance-hourly-usd", required=True, type=float)
            command.add_argument("--ebs-gib", required=True, type=float)
            command.add_argument("--ebs-monthly-usd-per-gib", required=True, type=float)
            command.add_argument("--settling-and-setup-minutes", default=0, type=float)
            command.add_argument("--retention-hours", default=0, type=float, help="retention after instance stops")
    args = parser.parse_args()
    try:
        design = make_design(args.spec, args.stage)
        sha = digest(design)
        if args.action == "plan":
            jobs = filtered_jobs(args, design)
            value = {"design_sha256": sha, "design": design}
            if args.plan:
                if args.plan.exists():
                    checked_plan(design, read_json(args.plan))
                else:
                    args.plan.parent.mkdir(parents=True, exist_ok=True)
                    write_json(args.plan, value)
            print(f"{len(jobs)} of {len(design['jobs'])} jobs, {len({job['trace'] for job in jobs})} paired traces, "
                  f"stage={args.stage}, sha256={sha}")
            for job in jobs:
                print(job["job_id"])
        elif args.action == "run":
            checked_plan(design, read_json(args.plan))
            return run(args, design, sha)
        else:
            estimate_data = estimate(design | {"jobs": filtered_jobs(args, design)}, args.minutes_per_run, args.instance_hourly_usd, args.ebs_gib,
                                     args.ebs_monthly_usd_per_gib, retention_hours=args.retention_hours,
                                     setup_minutes=args.settling_and_setup_minutes)
            print(json.dumps(estimate_data, indent=2))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"{'blocked' if isinstance(error, Blocked) else 'error'}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
