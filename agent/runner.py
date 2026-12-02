"""Run many agents at once.

run_task(task, agent_id) is the entry point for other code (e.g. an experiment script).
It builds its own LLM client and tools, so agents share no state; the BM25 index is
the one shared object, and it is read-only.

run_batch() runs a task list with N agents pulling from one shared queue (closed loop:
an agent takes the next task as soon as it finishes one, so N agents stay busy).

    uv run python -m agent.runner --agents 4 gsm8k:0-4 hotpotqa:0-4
    uv run python -m agent.runner hotpotqa:0-49 --set tasks.hotpotqa_prompt=search_again
Writes logs/run_<time>/events.jsonl (format: agent/events.py), config.json (the config
actually used, overrides applied) and trajectories/<task_id>.json (full messages, for debugging).
"""

import argparse
import asyncio
import functools
import json
import random
import time
import traceback
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from agent.client import LLMClient
from agent.config import DEFAULT_PATH, Config, load_config
from agent.events import EventLog, Tracer
from agent.loop import run_agent
from agent.task_gate_runtime import GateRecordingError, TaskGateRuntime, TokenCounter
from agent.tasks import grade, long_answer, make_tools, select_tasks, system_prompt

LOGS = Path(__file__).resolve().parent.parent / "logs"


async def run_task(
    task: dict, agent_id: str, cfg: Config | None = None, log: EventLog | None = None,
    gate: TaskGateRuntime | None = None, counter: TokenCounter | None = None, growth_tokens: int = 0,
) -> dict:
    cfg = cfg or load_config()
    tracer = Tracer(log, agent_id, task["id"])
    client = LLMClient(cfg.llm)
    t_start = time.time()
    long = long_answer(task, cfg)
    tracer.emit("task_start", ts=t_start, task_type=task["type"], long_answer=long)
    try:
        async def update_estimate(messages, schemas):
            if gate is None or counter is None:
                raise RuntimeError("gate and token counter are required")
            count = await counter.count(client.build_body(messages, schemas))
            gate.update(task["id"], count + growth_tokens)

        res = await asyncio.wait_for(
            run_agent(
                task["question"], system_prompt(task["type"], cfg, long), make_tools(task["type"], cfg, task), client,
                cfg.agent.max_steps, tracer, before_request=update_estimate if gate is not None else None,
            ),
            cfg.agent.task_timeout_s or None,
        )
    except TimeoutError:  # task_timeout_s hit; the in-flight request (if any) is cancelled, so it has no request_end
        tracer.emit("task_end", status="timeout", steps=None, correct=False, pred=None, em=None, f1=None,
                    error=f"task exceeded {cfg.agent.task_timeout_s:g}s", final_context_tokens=None)
        return {"task_id": task["id"], "agent_id": agent_id, "status": "timeout", "steps": None,
                "grade": {"pred": None, "correct": False}, "error": "timeout", "t_start": t_start,
                "t_end": time.time(), "task": task}
    except Exception:
        tracer.emit("task_end", status="crash", error=traceback.format_exc())
        raise
    finally:
        await client.aclose()
    g = grade(task, res)
    last = res.step_results[-1].timings if res.step_results else None
    tracer.emit(
        "task_end", status=res.status, steps=res.steps, correct=g["correct"], pred=g["pred"],
        em=g.get("em"), f1=g.get("f1"), error=res.error,
        final_context_tokens=last["cache_n"] + last["prompt_n"] + last["predicted_n"] if last else 0,
    )
    return {
        "task_id": task["id"],
        "agent_id": agent_id,
        "status": res.status,
        "steps": res.steps,
        "grade": g,
        "error": res.error,
        "t_start": t_start,
        "t_end": time.time(),
        "task": task,
        "messages": res.messages,
        "requests": [{k: v for k, v in asdict(r).items() if k != "message"} for r in res.step_results],
    }


async def run_batch(
    tasks: list[dict], n_agents: int, run_fn=run_task, on_result=None,
    gate: TaskGateRuntime | None = None, estimate_initial=None, on_arrival=None,
) -> list[dict]:
    if gate is not None and estimate_initial is None:
        raise ValueError("estimate_initial is required when the task gate is enabled")
    if n_agents < 1:
        raise ValueError("n_agents must be positive")
    queue = list(reversed(tasks))  # pop() from the end = original order
    results = []
    estimate_lock = asyncio.Lock()

    async def agent(agent_id: str):
        while queue:  # no await between this check and pop(), so no two agents get the same task
            task = queue.pop()
            if on_arrival:
                on_arrival(task, agent_id)
            if gate is not None:
                async with estimate_lock:
                    estimate = await estimate_initial(task)
                    gate.submit(task["id"], estimate)
                await gate.wait(task["id"])
            gate_status = "cancelled"
            try:
                try:
                    r = await run_fn(task, agent_id)
                except GateRecordingError:
                    raise
                except Exception:  # a bug in one agent must not take down the batch
                    r = {"task_id": task["id"], "agent_id": agent_id, "status": "crash", "error": traceback.format_exc()}
                gate_status = {"answered": "completed", "timeout": "timeout"}.get(r.get("status"), "failed")
            finally:
                if gate is not None:
                    gate.finish(task["id"], gate_status)
            results.append(r)
            if on_result:
                on_result(r)

    if gate is None:
        await asyncio.gather(*(agent(f"agent-{i}") for i in range(n_agents)))
    else:
        async with asyncio.TaskGroup() as group:
            for i in range(n_agents):
                group.create_task(agent(f"agent-{i}"))
    return results


def main():
    p = argparse.ArgumentParser()
    p.add_argument("specs", nargs="+", help="e.g. gsm8k:0-49 hotpotqa:0-49")
    p.add_argument("--agents", type=int, default=4)
    p.add_argument("--seed", type=int, default=0, help="shuffle seed for the task order")
    p.add_argument("--config", default=str(DEFAULT_PATH))
    p.add_argument("--out", help="run directory (default logs/run_<time>); the experiment script sets it")
    p.add_argument("--set", action="append", default=[], metavar="SECTION.FIELD=VALUE", help="override one config field")
    p.add_argument("--task-gate-budget", type=int, help="enable task gate with this logical token budget")
    p.add_argument("--task-gate-growth-tokens", type=int, help="fixed growth allowance in tokens")
    p.add_argument("--task-gate-tokenizer-url", help="llama.cpp server URL for input token counting")
    args = p.parse_args()

    gate_args = (args.task_gate_budget, args.task_gate_growth_tokens, args.task_gate_tokenizer_url)
    if any(value is not None for value in gate_args):
        if any(value is None for value in gate_args):
            p.error("task gate requires --task-gate-budget, --task-gate-growth-tokens and --task-gate-tokenizer-url")
        if args.task_gate_budget <= 0 or args.task_gate_growth_tokens < 0:
            p.error("task gate budget must be positive and growth allowance must be non-negative")

    cfg = load_config(args.config, args.set)
    tasks = select_tasks(args.specs)
    random.Random(args.seed).shuffle(tasks)  # interleave short and long tasks
    if len({task["id"] for task in tasks}) != len(tasks) and args.task_gate_budget is not None:
        p.error("task gate requires unique task IDs in a run")
    out = Path(args.out) if args.out else LOGS / f"run_{datetime.now():%Y%m%d-%H%M%S}"
    run_id = out.name
    if args.task_gate_budget is not None:
        out.mkdir(parents=True, exist_ok=False)
        (out / "trajectories").mkdir()
    else:
        (out / "trajectories").mkdir(parents=True, exist_ok=bool(args.out))
    log = EventLog(out / "events.jsonl", run_id)
    gate_config = None if args.task_gate_budget is None else {
        "budget": args.task_gate_budget, "growth_tokens": args.task_gate_growth_tokens,
        "tokenizer_url": args.task_gate_tokenizer_url,
    }
    (out / "config.json").write_text(json.dumps({
        "agents": args.agents, "seed": args.seed, **asdict(cfg), "task_gate": gate_config,
    }, indent=2))
    (out / "task_manifest.json").write_text(json.dumps([
        {"id": task["id"], "type": task["type"]} for task in tasks
    ], indent=2, ensure_ascii=False))

    lifecycle = (out / "task_lifecycle.jsonl").open("w", encoding="utf-8")

    def arrival(task: dict, agent_id: str):
        lifecycle.write(json.dumps({
            "event": "arrival", "ts": time.time(), "task_id": task["id"], "agent_id": agent_id,
        }) + "\n")
        lifecycle.flush()

    def save(r: dict):
        lifecycle.write(json.dumps({
            "event": "result", "ts": time.time(), "task_id": r["task_id"],
            "agent_id": r["agent_id"], "status": r["status"], "correct": r.get("grade", {}).get("correct", False),
        }) + "\n")
        lifecycle.flush()
        (out / "trajectories" / f"{r['task_id']}.json").write_text(json.dumps(r, indent=2, ensure_ascii=False))
        correct = r.get("grade", {}).get("correct")
        print(f"{r['agent_id']:<8} {r['task_id']:<36} status={r['status']:<9} steps={r.get('steps', '-')} correct={correct}", flush=True)

    t0 = time.time()
    async def execute():
        if gate_config is None:
            return await run_batch(
                tasks, args.agents, functools.partial(run_task, cfg=cfg, log=log), save, on_arrival=arrival,
            )
        counter = TokenCounter(args.task_gate_tokenizer_url)
        with (out / "task_gate.jsonl").open("w", encoding="utf-8") as gate_log:
            def record(decision):
                gate_log.write(json.dumps({"ts": time.time(), **asdict(decision)}, ensure_ascii=False) + "\n")
                gate_log.flush()

            gate = TaskGateRuntime(args.task_gate_budget, record)

            async def estimate_initial(task):
                client = LLMClient(cfg.llm)
                try:
                    messages = [
                        {"role": "system", "content": system_prompt(task["type"], cfg, long_answer(task, cfg))},
                        {"role": "user", "content": task["question"]},
                    ]
                    schemas = [tool.schema() for tool in make_tools(task["type"], cfg, task)]
                    return await counter.count(client.build_body(messages, schemas)) + args.task_gate_growth_tokens
                finally:
                    await client.aclose()

            try:
                run_fn = functools.partial(
                    run_task, cfg=cfg, log=log, gate=gate, counter=counter,
                    growth_tokens=args.task_gate_growth_tokens,
                )
                return await run_batch(tasks, args.agents, run_fn, save, gate, estimate_initial, arrival)
            finally:
                await counter.aclose()

    try:
        results = asyncio.run(execute())
    finally:
        log.close()
        lifecycle.close()
    (out / "run_complete.json").write_text(json.dumps({
        "wall_seconds": time.time() - t0, "task_count": len(results),
    }, indent=2))
    n_correct = sum(r.get("grade", {}).get("correct", False) for r in results)
    print(f"\n{len(results)} tasks, {args.agents} agents, {time.time() - t0:.1f}s wall | "
          f"status {dict(Counter(r['status'] for r in results))} | correct {n_correct}/{len(results)} | -> {out}")


if __name__ == "__main__":
    main()
