"""Table for the slot pilot: official per-run metrics, the team's gate, and the ranking metric.

Every number comes from D's `analyze_run`; the gate is C's `check_candidates`. Usage:

    python -m scripts.phase2_slot_results --results <dir with plan.json, matrix-state.json, runs/>
"""

import argparse
import json
import statistics
from pathlib import Path

from scripts.phase2_metrics import analyze_run
from scripts.phase2_plan import read_json
from scripts.phase2_selection import RATES, check_candidates

BASELINE = "fifo-k1"


def cells(results: Path) -> dict:
    """profile -> {"profile": ..., "rates": {rate: [one row per repeat]}}, the shape check_candidates expects."""
    design = read_json(results / "plan.json")["design"]
    state = read_json(results / "matrix-state.json")
    table = {}
    for job in sorted(design["jobs"], key=lambda job: job["replicate"]):
        position = state["jobs"][job["job_id"]]
        if position["state"] != "completed":
            raise SystemExit(f"not completed: {job['job_id']}")
        summary = analyze_run(results / position["attempt"])
        short, long = summary["tasks"]["short"], summary["tasks"]["long"]
        row = {"replicate": job["replicate"], "audit_valid": summary["audit"]["valid"],
               "audit_errors": summary["audit"]["errors"],
               "correct": summary["tasks"]["all"]["counts"]["correct"],
               "timeout": summary["tasks"]["all"]["counts"]["timeout"],
               "makespan_s": summary["throughput"]["makespan_s"],
               "correct_per_s": summary["throughput"]["correct_per_s"],
               "long_timeout_rate": long["rates"]["timeout"],
               "short_success_p95": short["latency"]["success"]["end_to_end_s"]["p95"],
               "long_success_p95": long["latency"]["success"]["end_to_end_s"]["p95"]}
        cell = table.setdefault(job["profile"], {"profile": {key: job[key] for key in ("profile", "group", "k", "parameters")},
                                                 "rates": {rate: [] for rate in RATES}})
        cell["rates"][job["arrival_rate"]].append(row)
    return table


def mean(rows, key):
    return statistics.fmean(row[key] for row in rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--json", action="store_true", help="print the full table as JSON instead of text")
    args = parser.parse_args(argv)
    table = cells(args.results)
    baseline = table[BASELINE]
    gate = check_candidates({name: cell for name, cell in table.items() if name != BASELINE}, baseline)
    ranking = {name: statistics.fmean(mean(cell["rates"][rate], "correct_per_s") for rate in RATES)
               for name, cell in table.items()}
    if args.json:
        print(json.dumps({"cells": table, "gate": gate["checks"], "ranking_correct_per_s": ranking}, indent=2))
        return 0
    for rate in RATES:
        print(f"\n{rate}: mean over {len(baseline['rates'][rate])} repeats")
        print(f"  {'profile':<22} {'correct per run':<16} {'makespan s':>10} {'short p95 s':>11} {'long p95 s':>10} "
              f"{'timeouts':>8}  gate")
        for name, cell in table.items():
            rows = cell["rates"][rate]
            passed = "(baseline)" if name == BASELINE else ("pass" if gate["checks"][name][rate]["passed"] else "FAIL")
            print(f"  {name:<22} {str([row['correct'] for row in rows]):<16} {mean(rows, 'makespan_s'):>10.1f} "
                  f"{mean(rows, 'short_success_p95'):>11.1f} {mean(rows, 'long_success_p95'):>10.1f} "
                  f"{mean(rows, 'timeout'):>8.1f}  {passed}")
    print("\ncorrect tasks per minute, mean of light and queued (the team's ranking metric)")
    for name, value in sorted(ranking.items(), key=lambda item: -item[1]):
        print(f"  {name:<22} {value * 60:6.3f}  ({(value / ranking[BASELINE] - 1) * 100:+.1f}% vs {BASELINE})")
    invalid = [(name, rate, row["replicate"], row["audit_errors"][:3]) for name, cell in table.items()
               for rate in RATES for row in cell["rates"][rate] if not row["audit_valid"]]
    print(f"\naudit: {'all runs valid' if not invalid else invalid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
