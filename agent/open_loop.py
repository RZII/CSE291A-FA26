"""Replay scheduled arrivals while running the existing agent and scorer."""

import argparse
import asyncio
import functools
import importlib
import json
import math
import signal
import time
import traceback
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from copy import deepcopy
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path

from agent.phase2_clock import timestamp
from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.config import DEFAULT_PATH, load_config
from agent.events import EventLog
from agent.phase2_api import AdmissionDecision, TaskGate, check_estimates
from agent.runner import run_task
from agent.tasks import hotpotqa_index


OBSERVED_EVENTS = frozenset({
    "request_prepared", "request_prepare_cancelled", "request_sent", "request_end", "request_error",
    "request_cancelled", "tool_start", "tool_end", "tool_cancelled",
})


def make_trace(rows: Iterable[tuple[str, str, float]], seed: int) -> dict:
    trace = ArrivalTrace(seed, tuple(TaskOffer(*row) for row in rows))
    return trace.payload() | {"trace_sha256": trace.trace_sha256}


def load_task_gate(spec: str, options: dict) -> TaskGate:
    module, sep, factory = spec.partition(":")
    if not sep or not module or not factory:
        raise ValueError("task gate must have form MODULE:FACTORY")
    gate = getattr(importlib.import_module(module), factory)(**options)
    for name in ("try_admit", "release", "observe"):
        if not callable(getattr(gate, name, None)):
            raise ValueError(f"task gate {spec} lacks callable {name}")
    return gate


@dataclass
class Outcome:
    status: str
    result: dict | None = None
    reason: str | None = None
    error: str | None = None


def _outcome(result: dict) -> Outcome:
    raw = result["status"]
    failure = result.get("failure_kind")
    if raw == "answered":
        answer = result.get("final_answer")
        if isinstance(answer, str) and answer.strip() and type(result.get("grade", {}).get("correct")) is not bool:
            return Outcome("failed", result, "missing_grade", "nonempty answer has no boolean grade")
        return Outcome("completed", result)
    if raw == "timeout" or failure in ("timeout", "queue_expired"):
        return Outcome("timeout", result, failure or "task_deadline", result.get("error"))
    if raw == "cancelled":
        return Outcome("cancelled", result, "task_cancelled", result.get("error"))
    return Outcome("failed", result, failure or raw, result.get("error"))


async def run_open_loop(
    trace: ArrivalTrace,
    tasks: dict[str, dict],
    run_fn: Callable[[dict, str], Awaitable[dict]],
    emit: Callable[..., None],
    *,
    max_active_tasks: int,
    queue_capacity: int,
    task_timeout_s: float,
    gate: TaskGate | None = None,
    backfill_window: int = 0,
    backfill_max_skips: int = 0,
    agent_log: EventLog | None = None,
    on_result: Callable[[dict], None] | None = None,
    setup_s: float | None = None,
) -> list[dict]:
    """Replay offsets with optional bounded backfill and a cap on unfinished agents.

    `run_fn` is cancelled at the absolute arrival-based deadline. The caller
    may observe backend work beyond this coroutine's return via the scheduler
    and runtime drain probes. Synchronous hooks must be cheap and nonblocking.
    """
    if (type(max_active_tasks) is not int or max_active_tasks < 1
            or type(queue_capacity) is not int or queue_capacity < 0):
        raise ValueError("max_active_tasks must be positive and queue_capacity must be nonnegative")
    if not math.isfinite(task_timeout_s) or task_timeout_s < 0:
        raise ValueError("task timeout must be finite and nonnegative")
    if (type(backfill_window) is not int or backfill_window < 0
            or type(backfill_max_skips) is not int or backfill_max_skips < 0
            or bool(backfill_window) != bool(backfill_max_skips) or (backfill_window and gate is None)):
        raise ValueError("backfill needs a task gate and positive window and skip limit together")
    if any(tasks.get(offer.task_id, {}).get("type") != offer.task_type for offer in trace.tasks):
        raise ValueError("task inputs do not match the trace")

    loop = asyncio.get_running_loop()
    epoch = loop.time()
    wall_epoch = timestamp()
    arrivals = deque(trace.tasks)
    queued: deque[TaskOffer] = deque()
    active: dict[TaskOffer, asyncio.Task[Outcome]] = {}
    offered: set[TaskOffer] = set()
    results: list[dict] = []
    terminal: set[TaskOffer] = set()
    slots: dict[TaskOffer, str] = {}
    wake = asyncio.Event()
    gate_failure: Exception | None = None
    offers_by_id = {offer.task_id: offer for offer in trace.tasks}
    last_terminal = epoch
    protected_head = None
    head_skips = 0
    backfill_config = ({"backfill_window": backfill_window, "backfill_max_skips": backfill_max_skips}
                       if backfill_window else {})

    def write(event: str, offer: TaskOffer | None = None, *, elapsed_s=None, **fields):
        elapsed = loop.time() - epoch if elapsed_s is None else elapsed_s
        identity = (asdict(offer) | {"agent_id": slots.get(offer)}) if offer else {}
        emit(event, ts=wall_epoch + elapsed, elapsed_s=elapsed, **identity, **fields)

    def record_gate_state(offer: TaskOffer, source: str, state: dict | None, decision_ms: float):
        if state is not None and not isinstance(state, dict):
            raise ValueError("gate observation/release must return an object or null")
        state = state or {}
        check_estimates(state)
        shared = {key: state[key] for key in ("prefix_tokens", "remaining_growth_tokens",
                                             "total_prefix_tokens", "shared_growth_tokens",
                                             "shared_active_tasks", "prefix_source") if key in state}
        write("working_set_update", offer, source=source, active_tasks=len(active), decision_ms=decision_ms,
              working_set_tokens=state.get("working_set_tokens"),
              total_working_set_tokens=state.get("total_working_set_tokens"), reason=state.get("reason"),
              **shared)

    def observe(event: dict):
        nonlocal gate_failure
        if event["event"] not in OBSERVED_EVENTS or gate_failure is not None:
            return
        offer = offers_by_id[event["task_id"]]
        started = loop.time()
        try:
            state = gate.observe(deepcopy(event) | {"elapsed_s": started - epoch, "arrival_s": offer.arrival_s,
                                                    "task_type": offer.task_type})
            record_gate_state(offer, event["event"], state, (loop.time() - started) * 1000)
        except Exception as error:
            gate_failure = error
        finally:
            wake.set()

    def finish(offer: TaskOffer, outcome: Outcome):
        nonlocal last_terminal
        if offer in terminal:
            raise RuntimeError(f"duplicate terminal for {offer.task_id}")
        terminal.add(offer)
        last_terminal = loop.time()
        result = outcome.result or {}
        answer = result.get("final_answer")
        answered = outcome.status == "completed" and isinstance(answer, str) and bool(answer.strip())
        correct = result.get("grade", {}).get("correct") if answered else None
        fields = dict(status=outcome.status, answered=answered, correct=correct, arrived=offer in offered,
                      agent_status=result.get("status"), error=outcome.error, reason=outcome.reason,
                      active_tasks=len(active))
        if task_timeout_s and offer in offered:
            fields["deadline_overrun_s"] = max(0.0, last_terminal - deadline(offer))
        write("task_terminal", offer, elapsed_s=last_terminal - epoch, **fields)
        results.append(asdict(offer) | {"agent_id": slots.get(offer)} | fields)
        if result and on_result is not None:
            on_result(result)

    def deadline(offer: TaskOffer) -> float | None:
        return epoch + offer.arrival_s + task_timeout_s if task_timeout_s else None

    async def execute(offer: TaskOffer) -> Outcome:
        due = deadline(offer)
        try:
            if due is not None and loop.time() >= due:
                return Outcome("timeout", reason="task_deadline")
            async with asyncio.timeout_at(due) as timeout:
                result = await run_fn(tasks[offer.task_id], slots[offer])
            if timeout.expired() or (due is not None and loop.time() >= due):
                return Outcome("timeout", result, reason="task_deadline")
            return _outcome(result)
        except TimeoutError as error:
            return Outcome("timeout", reason="task_deadline" if timeout.expired() else "task_timeout",
                           error=str(error) or None)
        except Exception:
            return Outcome("failed", reason="task_exception", error=traceback.format_exc())

    def release(offer: TaskOffer):
        if gate is not None:
            started = loop.time()
            state = gate.release(offer, started - epoch)
            record_gate_state(offer, "task_terminal", state, (loop.time() - started) * 1000)

    def reap_finished():
        for offer, task in list(active.items()):
            if task.done():
                del active[offer]
                try:
                    result = Outcome("cancelled", reason="task_cancelled") if task.cancelled() else task.result()
                    finish(offer, result)
                finally:
                    release(offer)

    def expire_queued(now: float):
        # Shared timeout plus arrival ordering also orders the queue deadlines.
        while queued and (due := deadline(queued[0])) is not None and now >= due:
            finish(queued.popleft(), Outcome("timeout", reason="admission_deadline"))

    def attempt_admission(offer: TaskOffer, now: float) -> AdmissionDecision:
        # A granted attempt owns the reservation. A refusal has not reserved anything.
        decision = gate.try_admit(offer, now - epoch)
        if not isinstance(decision, AdmissionDecision):
            raise ValueError("task gate must return AdmissionDecision")
        try:
            write("task_admission_decision", offer, active_tasks=len(active),
                  decision_ms=(loop.time() - now) * 1000, **asdict(decision))
        except Exception:
            if decision.allowed:
                gate.release(offer, loop.time() - epoch)
            raise
        return decision

    def dispatch():
        nonlocal protected_head, head_skips
        while queued and len(active) < max_active_tasks:
            now = loop.time()
            expire_queued(now)
            if not queued:
                break
            head = offer = queued[0]
            if protected_head != head:
                protected_head, head_skips = head, 0
            offset = 0
            if gate is not None:
                decision = attempt_admission(head, now)
                if not decision.allowed:
                    if decision.reason != "budget" or head_skips >= backfill_max_skips:
                        break
                    for position, candidate in enumerate(islice(queued, 1, backfill_window + 1), 1):
                        scan_now = loop.time()
                        if (due := deadline(head)) is not None and scan_now >= due:
                            break
                        # This is a real attempt, never a probe. Commit the first grant.
                        if attempt_admission(candidate, scan_now).allowed:
                            offer, offset = candidate, position
                            break
                    if not offset:
                        break
                if (due := deadline(offer)) is not None and loop.time() >= due:
                    queued.remove(offer)
                    try:
                        finish(offer, Outcome("timeout", reason="admission_deadline"))
                    finally:
                        release(offer)
                    continue
            queued.remove(offer)
            slots[offer] = f"agent-{len(slots)}"
            task = asyncio.create_task(execute(offer), name=offer.task_id)
            active[offer] = task
            task.add_done_callback(lambda _: wake.set())
            if offset:
                head_skips += 1
                write("task_backfill", offer, blocked_head_task_id=head.task_id,
                      queue_offset=offset, head_skips=head_skips)
                if head_skips == backfill_max_skips:
                    write("task_backfill_limit", head, head_skips=head_skips)
            write("task_start", offer, active_tasks=len(active))

    interrupted = True
    original_observer = agent_log.observer if agent_log else None
    if agent_log is not None and gate is not None:
        if original_observer is not None:
            raise ValueError("the replay owns the gate's agent event observer")
        agent_log.observer = observe
    write("run_start", elapsed_s=0.0, trace_sha256=trace.trace_sha256, seed=trace.seed, offered_count=len(trace.tasks),
          max_active_tasks=max_active_tasks, task_queue_capacity=queue_capacity, task_timeout_s=task_timeout_s,
          runner_setup_s=setup_s, task_gate_enabled=gate is not None, **backfill_config)
    try:
        while arrivals or queued or active:
            wake.clear()
            reap_finished()
            if gate_failure is not None:
                raise RuntimeError("task gate observe failed") from gate_failure
            expire_queued(loop.time())
            dispatch()
            while arrivals and epoch + arrivals[0].arrival_s <= loop.time():
                offer = arrivals.popleft()
                offered.add(offer)
                write("task_arrival", offer, active_tasks=len(active))
                queued.append(offer)
                dispatch()
                if len(queued) > queue_capacity:
                    finish(queued.pop(), Outcome("rejected", reason="task_queue_full"))
            next_arrival = epoch + arrivals[0].arrival_s if arrivals else None
            next_expiry = deadline(queued[0]) if queued else None
            clocks = [value for value in (next_arrival, next_expiry) if value is not None]
            if queued and not active and not clocks:
                raise RuntimeError("task gate denied admission without an active task or a next deadline")
            if clocks or active:
                try:
                    async with asyncio.timeout_at(min(clocks) if clocks else None):
                        await wake.wait()
                except TimeoutError:
                    pass
        interrupted = False
    finally:
        try:
            if interrupted:
                # Preserve denominators for diagnostics and mark the run ineligible.
                # Do not manufacture actual arrival timestamps for future offers.
                outstanding = list(active.items())
                for _, task in outstanding:
                    if not task.done():
                        task.cancel()
                if outstanding:
                    await asyncio.gather(*(task for _, task in outstanding), return_exceptions=True)
                for offer, _ in outstanding:
                    del active[offer]
                    if offer not in terminal:
                        finish(offer, Outcome("cancelled", reason="run_interrupted"))
                    try:
                        release(offer)
                    except Exception as error:
                        write("gate_cleanup_error", offer, error=f"{type(error).__name__}: {error}")
                for offer in trace.tasks:
                    if offer not in terminal:
                        finish(offer, Outcome("cancelled", reason="run_interrupted"))
        finally:
            if agent_log is not None:
                agent_log.observer = original_observer
            write("run_end", interrupted=interrupted, terminal_count=len(terminal),
                  arrived_count=len(offered), cancellation_cleanup_s=max(0.0, loop.time() - last_terminal))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--out-dir", "--out", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--set", action="append", default=[], metavar="SECTION.FIELD=VALUE")
    parser.add_argument("--max-active-tasks", type=int, required=True)
    parser.add_argument("--task-queue-capacity", type=int, required=True)
    parser.add_argument("--task-gate", metavar="MODULE:FACTORY")
    parser.add_argument("--task-gate-config", default="{}", metavar="JSON")
    parser.add_argument("--backfill-window", type=int, default=0)
    parser.add_argument("--backfill-max-skips", type=int, default=0)
    parser.add_argument("--tokenizer-url", help="llama.cpp origin for runtime prompt token counts")
    args = parser.parse_args()
    started = time.monotonic()
    try:
        trace = ArrivalTrace.load(args.trace)
        tasks = trace.resolve_tasks()
        cfg = load_config(args.config, args.set)
        options = json.loads(args.task_gate_config)
        if not isinstance(options, dict):
            raise ValueError("--task-gate-config must be a JSON object")
        if options and not args.task_gate:
            raise ValueError("--task-gate-config requires --task-gate")
        if args.task_gate and not args.tokenizer_url:
            raise ValueError("--task-gate requires --tokenizer-url for per-request context updates")
        gate = load_task_gate(args.task_gate, options) if args.task_gate else None
        if any(offer.task_type == "hotpotqa" for offer in trace.tasks):
            hotpotqa_index(cfg.tasks.hotpotqa_corpus)
    except (OSError, ValueError, KeyError, TypeError, ImportError, AttributeError) as error:
        parser.error(str(error))

    out = args.out_dir
    out.mkdir(parents=True, exist_ok=True)
    trajectories = out / "trajectories"
    trajectories.mkdir(exist_ok=False)
    config = {"trace_sha256": trace.trace_sha256, "seed": trace.seed, "workload_mode": "open_loop",
              "max_active_tasks": args.max_active_tasks, "task_queue_capacity": args.task_queue_capacity,
              "task_gate": args.task_gate, "task_gate_config": options, "tokenizer_url": args.tokenizer_url,
              **asdict(cfg)}
    if args.backfill_window or args.backfill_max_skips:
        config.update(backfill_window=args.backfill_window, backfill_max_skips=args.backfill_max_skips)
    with (out / "config.json").open("x", encoding="utf-8") as config_file:
        json.dump(config, config_file, indent=2)
        config_file.write("\n")
    event_log = EventLog(out / "events.jsonl", out.name, phase2=True)
    task_log = EventLog(out / "task_events.jsonl", out.name, phase2=True)

    def save_result(result: dict):
        with (trajectories / f"{result['task_id']}.json").open("x", encoding="utf-8") as output:
            json.dump(result, output, ensure_ascii=False, indent=2)
            output.write("\n")

    async def replay():
        loop = asyncio.get_running_loop()
        replay_task = asyncio.current_task()
        loop.add_signal_handler(signal.SIGTERM, replay_task.cancel)
        try:
            return await run_open_loop(
                trace, tasks, functools.partial(run_task, cfg=cfg, log=event_log, tokenizer_url=args.tokenizer_url),
                task_log.write, max_active_tasks=args.max_active_tasks, queue_capacity=args.task_queue_capacity,
                task_timeout_s=cfg.agent.task_timeout_s, gate=gate, agent_log=event_log,
                backfill_window=args.backfill_window, backfill_max_skips=args.backfill_max_skips,
                on_result=save_result, setup_s=time.monotonic() - started,
            )
        finally:
            loop.remove_signal_handler(signal.SIGTERM)

    try:
        results = asyncio.run(replay())
    except asyncio.CancelledError:
        raise SystemExit(143) from None
    finally:
        event_log.close()
        task_log.close()
    print(f"{len(results)}/{len(trace.tasks)} task terminals in {out}")


if __name__ == "__main__":
    main()
