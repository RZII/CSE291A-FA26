"""Compare completed closed-loop development runs; does not select final parameters."""

import argparse
import json
import math
import statistics
from collections import Counter
from pathlib import Path


def percentile(values: list[float], quantile: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    return values[math.ceil(quantile * len(values)) - 1]


def read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def summarize_run(path: Path) -> dict:
    config = json.loads((path / "config.json").read_text())
    manifest = json.loads((path / "task_manifest.json").read_text())
    complete = json.loads((path / "run_complete.json").read_text())
    task_ids = [task["id"] for task in manifest]
    if not task_ids or len(set(task_ids)) != len(task_ids):
        raise ValueError(f"{path}: task manifest must contain unique tasks")
    if complete["task_count"] != len(task_ids) or complete["wall_seconds"] <= 0:
        raise ValueError(f"{path}: run is incomplete or has invalid duration")
    events = read_jsonl(path / "task_lifecycle.jsonl")
    arrivals = {}
    results = {}
    for event in events:
        event_type = event["event"]
        if event_type not in {"arrival", "result"}:
            raise ValueError(f"{path}: unknown lifecycle event {event_type}")
        table = arrivals if event_type == "arrival" else results
        if event["task_id"] in table:
            raise ValueError(f"{path}: duplicate {event_type} for {event['task_id']}")
        table[event["task_id"]] = event
    if set(arrivals) != set(task_ids) or set(results) != set(task_ids):
        raise ValueError(f"{path}: task manifest and lifecycle records do not match")
    for task_id in task_ids:
        if results[task_id]["ts"] < arrivals[task_id]["ts"]:
            raise ValueError(f"{path}: result precedes arrival for {task_id}")
        if type(results[task_id]["correct"]) is not bool:
            raise ValueError(f"{path}: invalid correctness for {task_id}")

    waiting = {}
    if config["task_gate"] is not None:
        queued = {}
        for event in read_jsonl(path / "task_gate.jsonl"):
            task_id = event["task_id"]
            if event["event"] == "queued":
                if task_id in queued:
                    raise ValueError(f"{path}: duplicate gate entry for {task_id}")
                queued[task_id] = event["ts"]
            elif event["event"] == "admitted":
                if task_id not in queued or task_id in waiting or event["ts"] < queued[task_id]:
                    raise ValueError(f"{path}: invalid gate admission for {task_id}")
                waiting[task_id] = event["ts"] - queued[task_id]
        if set(queued) != set(task_ids) or set(waiting) != set(task_ids):
            raise ValueError(f"{path}: missing gate records")

    by_type = {}
    for kind in sorted({task["type"] for task in manifest}):
        ids = [task["id"] for task in manifest if task["type"] == kind]
        success_latency = [
            results[tid]["ts"] - arrivals[tid]["ts"] for tid in ids if results[tid]["correct"]
        ]
        by_type[kind] = {
            "tasks": len(ids),
            "correct": sum(results[tid]["correct"] for tid in ids),
            "statuses": dict(Counter(results[tid]["status"] for tid in ids)),
            "correct_task_latency_p95_seconds": percentile(success_latency, 0.95),
        }
    return {
        "path": str(path),
        "budget": config["task_gate"]["budget"] if config["task_gate"] else None,
        "correct": sum(row["correct"] for row in results.values()),
        "wall_seconds": complete["wall_seconds"],
        "correct_per_minute": sum(row["correct"] for row in results.values()) * 60 / complete["wall_seconds"],
        "mean_gate_wait_seconds": statistics.mean(waiting.values()) if waiting else None,
        "by_type": by_type,
        "_config": config,
        "_manifest": manifest,
    }


def compare(paths: list[Path]) -> list[dict]:
    runs = [summarize_run(path) for path in paths]
    if not runs:
        raise ValueError("at least one run is required")
    first = runs[0]
    baseline_config = {k: v for k, v in first["_config"].items() if k != "task_gate"}
    manifest = first["_manifest"]
    gate_settings = None
    for run in runs:
        if run["_manifest"] != manifest:
            raise ValueError(f"{run['path']}: task manifest or task order differs")
        if {k: v for k, v in run["_config"].items() if k != "task_gate"} != baseline_config:
            raise ValueError(f"{run['path']}: non-gate runner configuration differs")
        settings = run["_config"]["task_gate"]
        if settings is not None:
            settings = {k: v for k, v in settings.items() if k != "budget"}
            if gate_settings is not None and settings != gate_settings:
                raise ValueError(f"{run['path']}: gate settings other than budget differ")
            gate_settings = settings
        del run["_config"]
        del run["_manifest"]
    return runs


def mean_if_complete(values: list[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return statistics.mean(present) if len(present) == len(values) and present else None


def aggregate(runs: list[dict]) -> list[dict]:
    groups: dict[int | None, list[dict]] = {}
    for run in runs:
        groups.setdefault(run["budget"], []).append(run)
    summaries = []
    for budget, rows in groups.items():
        by_type = {}
        for kind in rows[0]["by_type"]:
            type_rows = [row["by_type"][kind] for row in rows]
            latencies = [row["correct_task_latency_p95_seconds"] for row in type_rows]
            by_type[kind] = {
                "mean_correct": statistics.mean(row["correct"] for row in type_rows),
                "mean_correct_task_p95_seconds": mean_if_complete(latencies),
                "statuses_total": dict(sum((Counter(row["statuses"]) for row in type_rows), Counter())),
            }
        waits = [row["mean_gate_wait_seconds"] for row in rows]
        summaries.append({
            "budget": budget,
            "runs": len(rows),
            "mean_correct": statistics.mean(row["correct"] for row in rows),
            "mean_correct_per_minute": statistics.mean(row["correct_per_minute"] for row in rows),
            "mean_gate_wait_seconds": mean_if_complete(waits),
            "by_type": by_type,
        })
    return summaries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="*", help="completed development run directories")
    parser.add_argument("--sweep", type=Path, help="directory created by run_task_gate_sweep")
    args = parser.parse_args()
    if bool(args.runs) == bool(args.sweep):
        parser.error("provide either run directories or --sweep")
    paths = args.runs
    if args.sweep:
        plan = json.loads((args.sweep / "plan.json").read_text())
        names = [cell["name"] for cell in plan]
        if not names or len(set(names)) != len(names) or any(Path(name).name != name for name in names):
            raise ValueError("invalid run names in sweep plan")
        paths = [args.sweep / name for name in names]
    runs = compare(paths)
    print(json.dumps({"runs": runs, "summary": aggregate(runs)}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
