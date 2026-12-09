"""Apply the predeclared FIFO/KV selection and check C's GPU tuning candidates."""
from __future__ import annotations

import argparse
import math
import statistics
from pathlib import Path

from scripts.phase2_plan import Blocked, digest, file_hash, read_json, write_json

RATES = ("light", "queued")
PROFILE_KEYS = ("profile", "group", "k", "parameters")


def workload_cells(output: Path, expected_stage: str) -> tuple[dict, dict]:
    from scripts.phase2_metrics import analyze_run

    plan = read_json(output / "plan.json")
    state = read_json(output / "matrix-state.json")
    design = plan["design"]
    sha = plan["design_sha256"]
    if (design["mode"] != "gpu" or design["stage"] != expected_stage or sha != digest(design)
            or state["design_sha256"] != sha):
        raise Blocked(f"selection requires genuine {expected_stage} GPU matrix evidence")
    cells, paired = {}, {}
    for job in design["jobs"]:
        if job["mix"] != "mixed" or job["arrival_rate"] not in RATES:
            continue
        pos = state["jobs"][job["job_id"]]
        if pos["state"] != "completed":
            raise Blocked(f"missing completed GPU development cell: {job['job_id']}")
        attempt = (output / pos["attempt"]).resolve()
        if not attempt.is_relative_to(output.resolve()) or read_json(attempt / "status.json").get("state") != "completed":
            raise Blocked(f"invalid completed attempt reference: {job['job_id']}")
        effective = read_json(attempt / "effective.json")
        summary = analyze_run(attempt)
        if (not summary["audit"]["valid"] or effective["mode"] != "gpu" or effective["stage"] != expected_stage
                or effective["matrix_sha256"] != sha or any(effective[k] != v for k, v in job.items())):
            raise Blocked(f"failed GPU re-audit: {job['job_id']}")
        pair = job["arrival_rate"], job["replicate"]
        compared = effective["comparison"] | {"runtime": effective["runtime"]}
        compared["runtime"] = {k: v for k, v in compared["runtime"].items() if k != "source_base_commit"}
        if pair in paired and paired[pair] != compared:
            raise Blocked(f"noncomparable effective workload/runtime for {pair}")
        paired[pair] = compared
        counts = summary["tasks"]["all"]["counts"]
        row = {"offered": counts["offered"], "correct": counts["correct"], "timeout": counts["timeout"],
               "completed": counts["completed"], "failed": counts["failed"],
               "correct_per_s": summary["throughput"]["correct_per_s"],
               "long_timeout_rate": summary["tasks"]["long"]["rates"]["timeout"],
               "short_correct": summary["tasks"]["short"]["counts"]["correct"],
               "short_correctness": summary["tasks"]["short"]["rates"]["correctness"],
               "short_timeout_rate": summary["tasks"]["short"]["rates"]["timeout"],
               "short_success_p95": summary["tasks"]["short"]["latency"]["success"]["end_to_end_s"]["p95"],
               "feedback_windows": summary["policy"]["effective_feedback_windows"],
               "k_changes": summary["policy"]["k_changes"],
               "cost_estimate_usd": effective.get("cost_estimate_usd"), "replicate": job["replicate"],
               "artifact": str(attempt), "summary_sha256": digest(summary)}
        if (row["offered"] != len(design["traces"][job["trace"]]["tasks"])
                or row["correct_per_s"] is None or not math.isfinite(row["correct_per_s"])):
            raise Blocked(f"unusable terminal counts or makespan: {job['job_id']}")
        cells.setdefault(job["profile"], {"profile": {k: job[k] for k in PROFILE_KEYS},
                                           "rates": {r: [] for r in RATES}})["rates"][job["arrival_rate"]].append(row)
    if not cells:
        raise Blocked("no mixed development cells")
    for cell in cells.values():
        for rate in RATES:
            if sorted(row["replicate"] for row in cell["rates"][rate]) != list(range(design["repeats"])):
                raise Blocked(f"repetitions missing for {cell['profile']['profile']}/{rate}")
    return cells, paired


def mean(rows: list[dict], key: str):
    values = [row[key] for row in rows]
    return statistics.fmean(values) if values and all(v is not None for v in values) else None


def rank(cell: dict) -> tuple:
    rates = cell["rates"]
    return (-statistics.fmean(mean(rates[r], "correct_per_s") for r in RATES),
            statistics.fmean(mean(rates[r], "timeout") for r in RATES), cell["profile"]["k"])


def choose_baselines(cells: dict) -> dict:
    result = {}
    for group in ("fifo", "kv"):
        candidates = [cell for cell in cells.values() if cell["profile"]["group"] == group]
        if {cell["profile"]["k"] for cell in candidates} != {1, 2, 4}:
            raise Blocked(f"{group} development sweep needs K=1,2,4")
        result[group] = min(candidates, key=lambda cell: (*rank(cell), cell["profile"]["profile"]))["profile"]
    return result


def check_candidates(tuning: dict, fixed: dict) -> dict:
    checks = {}
    for name, cell in tuning.items():
        checks[name] = by_rate = {}
        for rate in RATES:
            candidate_rows, baseline_rows = cell["rates"][rate], fixed["rates"][rate]
            values = [(mean(rows, key), key) for key in ("correct", "long_timeout_rate", "short_success_p95")
                      for rows in (candidate_rows, baseline_rows)]
            missing = [key for value, key in values if value is None]
            if missing:
                by_rate[rate] = {"passed": False, "missing": sorted(set(missing))}
                continue
            correct, fixed_correct, long_rate, fixed_long, p95, fixed_p95 = [value for value, _ in values]
            # Count-derived rates can accumulate floating-point error at exact boundaries.
            by_rate[rate] = {"passed": correct >= fixed_correct and long_rate <= fixed_long + 0.05 + 1e-12
                             and p95 <= fixed_p95 * 1.10 + 1e-12, "correct_delta": correct - fixed_correct,
                             "long_timeout_rate_delta": long_rate - fixed_long, "short_success_p95_s": p95,
                             "fixed_short_success_p95_s": fixed_p95}
    eligible = [cell for name, cell in tuning.items() if all(checks[name][r]["passed"] for r in RATES)]
    if eligible:
        chosen = min(eligible, key=lambda cell: (rank(cell)[0], cell["profile"]["parameters"].get("working_set_budget", 0),
                                                cell["profile"]["parameters"].get("reuse_low", 0)))
        return {"status": "eligible", "chosen": chosen["profile"], "checks": checks}
    return {"status": "no-eligible-candidate", "chosen": None, "checks": checks}


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=("baselines", "tuning", "k-diagnostic"))
    cli.add_argument("--development", type=Path, required=True)
    cli.add_argument("--tuning", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    try:
        cells, comparison = workload_cells(args.development, "development")
        inputs = {"development_plan_sha256": file_hash(args.development / "plan.json")}
        baseline = choose_baselines(cells)
        dev_design = read_json(args.development / "plan.json")["design"]
        control = {k: dev_design[k] for k in ("resource", "agent", "pins", "data_sha256")}
        evidence = {"status": "selected", "stage": "development", "mode": "gpu", **baseline,
                    "development_split": dev_design["split"].get("development"), "control": control,
                    "candidates": cells, "inputs": inputs,
                    "rule": "mean correct-task throughput with equal light/queued weights; ties: mean timeouts, smaller K, profile ID"}
        if args.command in {"tuning", "k-diagnostic"}:
            if not args.tuning:
                cli.error("tuning requires --tuning with valid GPU attempts")
            tuning, tuning_comparison = workload_cells(args.tuning, args.command)
            # A/B integration may advance the code commit. Compare effective workload,
            # data, runtime, and all other environment settings, then record both pins.
            def controls(pairs):
                return {pair: row | {"pins": {k: v for k, v in row["pins"].items() if k != "project_commit"}}
                        for pair, row in pairs.items()}

            historical_match = controls(comparison) == controls(tuning_comparison)
            tuning_plan = read_json(args.tuning / "plan.json")
            diagnostic_mode = tuning_plan["design"].get("k_diagnostic", {}).get("adaptive_backfill")
            own_fifo = args.command == "k-diagnostic" and diagnostic_mode in {"restore-credit", "shared-growth"}
            fifo_profile = baseline["fifo"]["profile"]
            if diagnostic_mode == "shared-growth":
                fifo_profile = "fifo-k1"
            if own_fifo:
                fixed = tuning.pop(fifo_profile)
            else:
                if not historical_match:
                    raise Blocked("C tuning differs from the fixed-K development replay inputs, environment or controls")
                fixed = cells[fifo_profile]
            evidence = check_candidates(tuning, fixed) | {
                "stage": args.command, "mode": "gpu", "candidates": tuning, "baseline": fixed["profile"],
                "development_split": dev_design["split"].get("development"), "control": control,
                "inputs": inputs | {"tuning_plan_sha256": file_hash(args.tuning / "plan.json")}}
            if args.command == "k-diagnostic":
                evidence |= {"status": "diagnostic", "chosen": None}
            if own_fifo:
                evidence |= {"same_matrix_fifo": fixed, "historical_runtime_matches": historical_match}
        if args.output.exists():
            raise ValueError(f"selection evidence already exists: {args.output}")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_json(args.output, evidence)
        print(f"{evidence['status']} {args.output}")
    except (OSError, KeyError, ValueError) as error:
        cli.exit(2, f"blocked: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
