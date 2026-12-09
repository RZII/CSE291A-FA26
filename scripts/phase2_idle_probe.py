"""Exercise the four runtime combinations on local synthetic conversations.

This is a functional check, not a scored benchmark. Never opens the evaluation
datasets. Starts a fresh local model and scheduler for each arm.
"""

import argparse
import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.client import LLMClient
from agent.config import load_config
from agent.events import EventLog, Tracer
from agent.open_loop import run_open_loop
from agent.shared_growth_gate import SharedGrowthGate
from scripts.phase2_cache_profile import rows, save_intervals
from scripts.phase2_reproduce_growth import FROZEN_TABLE, ROOT
from scripts.run_experiment import drain_backend, get_json, port_open, stop, wait_until


async def conversations(path, shared):
    names = ("apple", "mountain", "river")
    tasks = {name: {"id": name, "type": "gsm8k"} for name in names}
    trace = ArrivalTrace(291, tuple(TaskOffer(name, "gsm8k", 0) for name in names))
    gate = SharedGrowthGate(65536, str(FROZEN_TABLE)) if shared else None
    events = EventLog(path / "events.jsonl", path.name, phase2=True)
    cfg = replace(load_config().llm, base_url="http://127.0.0.1:8000", max_tokens=8)
    barrier = asyncio.Barrier(len(names))
    lifecycle, outputs = [], {}

    async def run(task, agent):
        name = task["id"]
        tracer = Tracer(events, agent, name, task["type"])
        client = LLMClient(cfg)
        messages = [{"role": "user", "content": name + (" " + name) * 512 + ". Reply only OK."}]
        try:
            for step in (1, 2, 3):
                rid, headers = tracer.new_request(step)
                count = await client.count_input_tokens("http://127.0.0.1:8080", messages, [])
                tracer.emit("request_prepared", step, request_id=rid, input_tokens=count,
                            output_token_limit=cfg.max_tokens)
                tracer.emit("request_sent", step, request_id=rid)
                result = await client.chat(messages, headers=headers)
                tracer.emit("request_end", step, request_id=rid, timings=result.timings,
                            predicted_n=result.timings["predicted_n"])
                outputs[name, step] = result.message["content"]
                messages.extend([result.message, {"role": "user", "content": "Reply only OK again."}])
                await barrier.wait()
        except BaseException:
            await barrier.abort()
            raise
        finally:
            await client.aclose()
        return {"status": "answered"}

    try:
        await run_open_loop(trace, tasks, run, lambda kind, **row: lifecycle.append({"event": kind, **row}),
                            max_active_tasks=3, queue_capacity=3, task_timeout_s=90, gate=gate,
                            agent_log=events, backfill_window=2 if shared else 0, backfill_max_skips=2 if shared else 0)
    finally:
        events.close()
    terminal = [r for r in lifecycle if r["event"] == "task_terminal"]
    if len(outputs) != 9 or any(r["status"] != "completed" for r in terminal) or len(terminal) != 3:
        raise RuntimeError(f"local probe failed: {terminal}")
    if gate and gate.total:
        raise RuntimeError("unreleased reservation")
    return hashlib.sha256(json.dumps(sorted(outputs.items())).encode()).hexdigest()


def probe(path, server, model, shared, retain):
    path.mkdir(parents=True)
    if port_open(8000) or port_open(8080):
        raise RuntimeError("local probe requires unused ports 8000 and 8080")
    llama = [str(server), "-m", str(model), "--jinja", "--host", "127.0.0.1", "--port", "8080",
             "-c", "8192", "-np", "4", "-kvu", "--metrics", "--cache-ram", "512", "-lv", "4"]
    if retain:
        llama.append("--no-cache-idle-slots")
    schedule = [sys.executable, str(ROOT / "scheduler.py"), "--k", "1", "--phase2-status",
                "--log", str(path / "scheduler.jsonl")]
    if shared:
        schedule.extend(["--policy", "kv-admission", "--kv-budget", "8192", "--adaptive-k",
                         "agent.adaptive_k:AdaptiveKController", "--adaptive-config",
                         json.dumps({"initial_k": 1, "min_k": 1, "max_k": 1})])
    runtime = proxy = None
    with (path / "llama.log").open("w") as log, (path / "scheduler.log").open("w") as proxy_log:
        try:
            runtime = subprocess.Popen(llama, stdout=log, stderr=subprocess.STDOUT)
            wait_until(lambda: (get_json("http://127.0.0.1:8080/health") or {}).get("status") == "ok",
                       90, "llama-server", runtime)
            proxy = subprocess.Popen(schedule, stdout=proxy_log, stderr=subprocess.STDOUT)
            wait_until(lambda: port_open(8000), 10, "scheduler", proxy)
            digest = asyncio.run(conversations(path, shared))
            drain = drain_backend(path, 10, 4)
        finally:
            stop(proxy)
            stop(runtime)
    requests = rows((path / "scheduler.jsonl").read_text())
    if (not drain["verified_idle"] or drain["controller_error"] or len(requests) != 9
            or any(row["http_status"] != 200 or row["k"] != 1 for row in requests)
            or shared and any(row.get("policy_reason") != "within_budget" for row in requests)):
        raise RuntimeError("local request, reservation or drain check failed")
    log = (path / "llama.log").read_text()
    if ("idle slots will be saved to prompt cache" in log) == retain:
        raise RuntimeError("runtime idle-slot behavior differs from requested arm")
    saves = save_intervals(log.splitlines())
    return {"arm": path.name, "requests": len(requests), "verified_idle": True,
            "saves": len(saves), "outside_block_saves": sum(not s["inside_update_block"] for s in saves),
            "response_digest": digest}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--server", type=Path, required=True)
    cli.add_argument("--model", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    for shared in (False, True):
        for retain in (False, True):
            name = ("shared" if shared else "fifo") + ("-retain" if retain else "-stock")
            print(json.dumps(probe(args.out / name, args.server, args.model, shared, retain)), flush=True)
