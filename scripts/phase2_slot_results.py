"""Result tables for a slot pilot: one table per workload, one row per arm.

Every number is recomputed from the raw run logs with D's `analyze_run`. Usage:

    python -m scripts.phase2_slot_results --results <dir with plan.json, matrix-state.json, runs/> [more dirs]

Columns
    done        tasks that reached an answer / tasks offered; `fail` counts timeouts, failures and rejections
    correct     tasks graded correct
    steps       model requests made. Equal steps = equal work: an arm must not get faster by doing less.
    makespan    first arrival to last task finished (s); tasks/min = completed tasks per minute of makespan
    short/long  task latency, arrival to finish (s), p50 / p95; short = gsm8k + hotpotqa, long = longqa
    KV peak     most tokens held in the server's slots at any sample; GPU = peak GPU memory (MiB)
    lost/won    tasks correct only in the baseline arm / only in this arm (same tasks, same arrival times)
    policy ms   mean time the request policy took to pick the next request (and to clear a finished slot)
"""

import argparse
import json
import statistics
from pathlib import Path

from scripts.phase2_metrics import analyze_run
from scripts.phase2_plan import read_json

BASELINE = "fifo-k1"


def rows(results: Path) -> list:
    """One row per completed job of one results directory."""
    design = read_json(results / "plan.json")["design"]
    state = read_json(results / "matrix-state.json")
    # 多个目录一起传时用上一级目录名区分（<study>/results），否则同名 trace 会被并进一张表。
    label = results.resolve().parent.name if results.name == "results" else results.name
    table = []
    for job in design["jobs"]:
        position = state["jobs"][job["job_id"]]
        if position["state"] != "completed":
            print(f"skipped ({position['state']}): {label} {job['job_id']}")
            continue
        attempt = results / position["attempt"]
        summary = analyze_run(attempt)
        counts = summary["tasks"]["all"]["counts"]
        erase = [json.loads(line).get("policy_erase_ms") for line in (attempt / "scheduler.jsonl").open()]
        erase = [value for value in erase if value is not None]
        table.append({
            "results": label, "scenario": job["scenario"], "trace": job["trace"], "seed": design["seed"],
            "profile": job["profile"], "audit_valid": summary["audit"]["valid"], "audit_errors": summary["audit"]["errors"],
            "offered": counts["offered"], "answered": counts["answered"], "correct": counts["correct"],
            "not_completed": counts["timeout"] + counts["failed"] + counts["rejected"] + counts["cancelled"],
            "steps": len(summary["request_rows"]),
            "makespan_s": summary["throughput"]["makespan_s"],
            "completed_per_min": 60 * summary["throughput"]["completed_per_s"],
            "correct_per_min": 60 * summary["throughput"]["correct_per_s"],
            **{f"{group}_{q}": summary["tasks"][group]["latency"]["all"]["end_to_end_s"][q]
               for group in ("short", "long") for q in ("p50", "p95") if summary["tasks"][group]["counts"]["offered"]},
            "kv_tokens_peak": summary["resources"]["slot_tokens_peak"],
            "gpu_peak_mib": summary["resources"]["gpu_peak_mib"],
            "policy_decision_ms": summary["policy"]["request_decision_ms"]["mean"],
            "policy_decision_ms_max": summary["policy"]["request_decision_ms"]["max"],
            "policy_erase_ms": statistics.fmean(erase) if erase else None,
            "correct_tasks": sorted(row["task_id"] for row in summary["task_rows"] if row["correct"]),
        })
    return table


def number(value, spec):
    return "-" if value is None else format(value, spec)


def print_tables(table):
    groups = {}
    for row in table:
        groups.setdefault((row["results"], row["trace"], row["seed"]), []).append(row)
    for (results, trace, seed), group in groups.items():
        base = next((row for row in group if row["profile"] == BASELINE), None)
        print(f"\n{results} / {trace} (seed {seed}, {group[0]['offered']} tasks)")
        print(f"  {'arm':<26}{'done':>8}{'fail':>5}{'correct':>8}{'steps':>6}{'makespan':>9}{'tasks/min':>10}"
              f"{'short p50/p95':>15}{'long p50/p95':>15}{'KV peak':>8}{'GPU':>7}{'lost/won':>9}{'policy ms':>12}")
        for row in sorted(group, key=lambda row: (row["profile"] != BASELINE, row["makespan_s"])):
            flips = "-"
            if base and row is not base:
                mine, theirs = set(row["correct_tasks"]), set(base["correct_tasks"])
                flips = f"{len(theirs - mine)}/{len(mine - theirs)}"
            latency = [f"{number(row.get(f'{g}_p50'), '.0f')}/{number(row.get(f'{g}_p95'), '.0f')}" for g in ("short", "long")]
            policy = "-" if row["policy_decision_ms"] is None else (
                f"{row['policy_decision_ms']:.2f}+{number(row['policy_erase_ms'], '.1f')}")
            speed = f" ({(row['makespan_s'] / base['makespan_s'] - 1) * 100:+.0f}%)" if base and row is not base else ""
            print(f"  {row['profile']:<26}{row['answered']:>4}/{row['offered']:<3}{row['not_completed']:>5}{row['correct']:>8}"
                  f"{row['steps']:>6}{row['makespan_s']:>9.1f}{row['completed_per_min']:>10.2f}{latency[0]:>15}{latency[1]:>15}"
                  f"{row['kv_tokens_peak']:>8}{row['gpu_peak_mib']:>7.0f}{flips:>9}{policy:>12}{speed}")
    invalid = [(row["results"], row["trace"], row["profile"], row["audit_errors"][:2]) for row in table if not row["audit_valid"]]
    print(f"\naudit: {'all runs valid' if not invalid else invalid}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--results", type=Path, required=True, nargs="+")
    parser.add_argument("--json", action="store_true", help="print the rows as JSON instead of text")
    args = parser.parse_args(argv)
    table = [row for results in args.results for row in rows(results)]
    if args.json:
        print(json.dumps(table, indent=2))
    else:
        print_tables(table)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
