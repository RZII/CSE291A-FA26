"""Count logged opportunities without simulating a counterfactual schedule."""

import argparse
import json
from collections import Counter
from pathlib import Path

from agent.growth import GrowthEstimator


def opportunities(events, growth, budget, window):
    queued = {}
    counts, affected, heads = Counter(), set(), set()
    for e in events:
        task_id = e.get("task_id")
        if e["event"] == "task_arrival":
            queued[task_id] = e["task_type"]
        elif e["event"] in {"task_start", "task_terminal"}:
            queued.pop(task_id, None)
        elif e["event"] == "task_admission_decision" and not e["allowed"]:
            if e["reason"] != "budget":
                counts["non_budget_denials"] += 1
                continue
            if next(iter(queued), None) != task_id:
                raise ValueError("expected strict FIFO admission decisions")
            remaining = budget - e["total_working_set_tokens"]
            counts["budget_denials"] += 1
            counts["over_budget" if remaining < 0 else "head_does_not_fit"] += 1
            if e["task_type"] != "longqa":
                continue
            short_tasks = [(i, task) for i, (task, kind) in enumerate(queued.items())
                           if i and kind != "longqa"
                           and growth.lookup(kind, step=1)["estimated_working_set_tokens"] <= remaining]
            counts["long_head_denials"] += 1
            if any(i <= window for i, _ in short_tasks):
                counts["snapshot_with_short_fit_in_window"] += 1
                affected.update(task for i, task in short_tasks if i <= window)
                heads.add(task_id)
            if short_tasks:
                counts["snapshot_with_short_fit_anywhere"] += 1
    return dict(counts) | {"short_executions_with_fit_in_window": len(affected),
                          "blocked_long_executions_with_short_fit_in_window": len(heads)}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--results", type=Path, required=True)
    cli.add_argument("--growth", type=Path, required=True)
    cli.add_argument("--window", type=int, default=3)
    args = cli.parse_args()
    if args.window < 1:
        cli.error("--window must be positive")
    growth = GrowthEstimator.load(args.growth)
    plan = json.loads((args.results / "plan.json").read_text())["design"]
    state = json.loads((args.results / "matrix-state.json").read_text())["jobs"]
    stats = []
    for job in plan["jobs"]:
        row = state[job["job_id"]]
        if row["state"] != "completed":
            raise ValueError("analysis requires completed source runs")
        attempt = args.results / row["attempt"]
        with (attempt / "task_events.jsonl").open() as stream:
            counts = opportunities(map(json.loads, stream), growth, job["parameters"]["working_set_budget"],
                                   args.window)
        stats.append({"job": job["job_id"], "arrival_rate": job["arrival_rate"], "counts": counts})
    totals = {rate: sum((Counter(r["counts"]) for r in stats if r["arrival_rate"] == rate), Counter())
              for rate in ("light", "queued")}
    print(json.dumps({"window": args.window, "totals": totals, "runs": stats}, indent=2))


if __name__ == "__main__":
    main()
