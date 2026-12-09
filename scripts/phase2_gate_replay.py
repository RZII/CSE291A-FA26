"""Counterfactual admission replay on the published serial development requests.

Run the production open-loop queue and task gates on a virtual clock. Recorded
token counts, tool waits, model work and trajectories are fixed. Only arrival,
task admission and serialized request queueing are rescheduled. This cannot
predict answer changes, cache residency or GPU speed under a new ordering.
"""

import asyncio
import json
import math
import selectors
import tarfile
from collections import defaultdict
from statistics import fmean
from types import SimpleNamespace

from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.open_loop import OBSERVED_EVENTS, run_open_loop
from agent.shared_growth_gate import SharedGrowthGate
from agent.working_set_gate import WorkingSetGate
from scripts.phase2_metrics import distribution
from scripts.phase2_plan import checked_plan, file_hash, read_json
from scripts.phase2_reproduce_growth import DELIVERY, FROZEN_TABLE, MANIFEST


class VirtualClock(selectors.SelectSelector):
    """All replay work uses callbacks or timers. No sockets or real waits."""

    now = 0.0

    def select(self, timeout=None):
        if timeout is None:
            raise RuntimeError("no remaining event can advance this replay")
        self.now += timeout
        return []


def replay_loop():
    clock = VirtualClock()
    loop = asyncio.SelectorEventLoop(clock)
    loop.time = lambda: clock.now
    return loop


def serial_work(scheduler):
    """Separate intrinsic worker cost from waiting behind the preceding request."""
    work = {}
    previous_end = 0.0
    for row in sorted(scheduler, key=lambda r: r["model_started_unix_s"]):
        start = row["model_started_unix_s"]
        end = start + row["model_request_ms"] / 1000
        received = row["timestamp_unix_s"]
        if (row["k"] != 1 or row["http_status"] != 200 or start < previous_end - .001
                or not all(map(math.isfinite, (start, end, received))) or end < start or received > start):
            raise ValueError("serial replay requires successful non-overlapping K=1 records")
        # Include the original dispatch and KV estimation cost on the serial worker.
        work[row["request_id"]] = (received, end - max(received, previous_end), end)
        previous_end = end
    if len(work) != len(scheduler):
        raise ValueError("duplicate scheduler request")
    return work


async def replay(trace, rows, gate, backfill):
    lifecycle = rows["task_events"]
    starts = {e["task_id"]: e["ts"] for e in lifecycle if e["event"] == "task_start"}
    ends = {e["task_id"]: e["ts"] for e in lifecycle if e["event"] == "task_terminal"}
    streams = defaultdict(list)
    for event in rows["events"]:
        if event["event"] in OBSERVED_EVENTS:
            streams[event["task_id"]].append(event)
    work = serial_work(rows["scheduler"])
    requests = [e["request_id"] for events in streams.values() for e in events if e["event"] == "request_end"]
    if set(requests) != work.keys() or len(requests) != len(work):
        raise ValueError("scheduler requests do not match the recorded task streams")
    worker = asyncio.Lock()
    observer = SimpleNamespace(observer=None)
    log = []

    async def run(task, agent_id):
        task_id = task["id"]
        last = starts[task_id]
        for event in streams[task_id]:
            if event["event"] == "request_end":
                received, cost, finished = work[event["request_id"]]
                await asyncio.sleep(max(0., received - last))
                async with worker:
                    await asyncio.sleep(cost)
                last = finished
            await asyncio.sleep(max(0., event["ts"] - last))
            last = event["ts"]
            if observer.observer:
                observer.observer(event)
        await asyncio.sleep(max(0., ends[task_id] - last))
        return {"status": "answered"}  # Timing only. No generated answer or grade.

    tasks = {t.task_id: {"id": t.task_id, "type": t.task_type} for t in trace.tasks}
    config = lifecycle[0]
    await run_open_loop(trace, tasks, run, lambda name, **args: log.append({"event": name, **args}),
                        max_active_tasks=config["max_active_tasks"], queue_capacity=config["task_queue_capacity"],
                        task_timeout_s=config["task_timeout_s"], gate=gate, agent_log=observer,
                        backfill_window=backfill, backfill_max_skips=backfill)
    if gate and gate.total:
        raise ValueError("leaked working-set reservation")
    terminals = [r for r in log if r["event"] == "task_terminal"]
    if len(terminals) != len(trace.tasks) or any(r["status"] != "completed" for r in terminals):
        raise ValueError("incomplete replay, inspect deadlines before comparing latency")
    entry = [r["elapsed_s"] - r["arrival_s"] for r in log
             if r["event"] == "task_start" and r["task_type"] != "longqa"]
    short = [r["elapsed_s"] - r["arrival_s"] for r in terminals if r["task_type"] != "longqa"]
    states = [r for r in log if r.get("total_working_set_tokens") is not None]
    over_s = sum(b["elapsed_s"] - a["elapsed_s"] for a, b in zip(states, states[1:])
                 if a["total_working_set_tokens"] > gate.budget)
    return {"mean_short_entry_s": fmean(entry), "short_p95_s": distribution(short)["p95"],
            "makespan_s": max(r["elapsed_s"] for r in terminals) - trace.tasks[0].arrival_s,
            "logical_peak_tokens": max((r["total_working_set_tokens"] for r in states), default=None),
            "observed_prefix_peak_tokens": max((r["total_prefix_tokens"] for r in states
                                                if "total_prefix_tokens" in r), default=None),
            "logical_over_budget_s": over_s if gate else None,
            "refusals": sum(r.get("allowed") is False for r in states),
            "backfills": sum(r["event"] == "task_backfill" for r in log)}


def development_inputs():
    table = read_json(FROZEN_TABLE)
    path = DELIVERY / "replay-evidence.tar.gz"
    if (file_hash(path) != table["development_evidence"]["archive_sha256"]
            or file_hash(MANIFEST) != table["manifest_sha256"]):
        raise ValueError("development replay or manifest does not match the frozen table")
    allowed = {t["task_id"] for t in read_json(MANIFEST)["tasks"]}
    with tarfile.open(path) as archive:
        plan = json.load(archive.extractfile("results/plan.json"))
        design = plan["design"]
        states = json.load(archive.extractfile("results/matrix-state.json"))
        if (checked_plan(design, plan) != states["design_sha256"] or design["stage"] != "development"
                or design["partition"] != "development" or design["mode"] != "gpu"):
            raise ValueError("expected the published development matrix")
        sources = {}
        for job in design["jobs"]:
            if job["mix"] != "mixed" or job["profile"] not in ("fifo-k1", "kv-k1-b65536-m256-h900"):
                continue
            state = states["jobs"][job["job_id"]]
            raw = design["traces"][job["trace"]]
            trace = ArrivalTrace(raw["seed"], tuple(TaskOffer(**row) for row in raw["tasks"]))
            if (state["state"] != "completed" or trace.trace_sha256 != raw["trace_sha256"]
                    or not {t.task_id for t in trace.tasks} <= allowed or len(trace.tasks) != 20):
                raise ValueError("missing or mismatched development run")
            sources["results/" + state["attempt"]] = (job, trace, {})
        for member in archive:
            prefix, _, name = member.name.rpartition("/")
            if prefix in sources and name in ("scheduler.jsonl", "events.jsonl", "task_events.jsonl"):
                sources[prefix][2][name.removesuffix(".jsonl")] = [
                    json.loads(line) for line in archive.extractfile(member) if line.strip()]
    if len(sources) != 12:
        raise ValueError("expected six paired FIFO and six paired KV runs")
    return sources.values()


def evaluate():
    results = []
    for job, trace, rows in development_inputs():
        recorded = [r for r in rows["task_events"] if r["event"] == "task_terminal"]
        short = [r["elapsed_s"] - r["arrival_s"] for r in recorded if r["task_type"] != "longqa"]
        record = {"source": job["job_id"], "load": job["arrival_rate"], "profile": job["profile"],
                  "recorded_short_p95_s": distribution(short)["p95"],
                  "recorded_makespan_s": max(r["elapsed_s"] for r in recorded) - trace.tasks[0].arrival_s}
        for name, factory, backfill in (("ungated", None, 0), ("strict", WorkingSetGate, 0),
                                        ("bounded", WorkingSetGate, 2), ("shared", SharedGrowthGate, 2)):
            gate = factory(65536, str(FROZEN_TABLE)) if factory else None
            with asyncio.Runner(loop_factory=replay_loop) as runner:
                record[name] = runner.run(replay(trace, rows, gate, backfill))
        results.append(record)
    return {"kind": "offline-fixed-work-k1-replay", "growth_sha256": file_hash(FROZEN_TABLE),
            "runs": sorted(results, key=lambda r: r["source"])}


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2, allow_nan=False))
