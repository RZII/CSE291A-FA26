import asyncio
import json
import os
import time

import httpx
import pytest

from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.client import LLMClient
from agent.events import EventLog
from agent.open_loop import AdmissionDecision, load_task_gate, run_open_loop
from agent.runner import run_task
from agent.tools.python import run_python


def schedule(*offsets):
    trace = ArrivalTrace(7, tuple(TaskOffer(f"gsm8k-dev{n}", "gsm8k", offset) for n, offset in enumerate(offsets)))
    tasks = {offer.task_id: {"id": offer.task_id, "type": offer.task_type} for offer in trace.tasks}
    return trace, tasks


def answer(text="42", correct=True):
    return {"status": "answered", "final_answer": text, "grade": {"correct": correct}}


def record(events, *, on_event=None):
    def emit(event, **fields):
        events.append({"event": event, **fields})
        if on_event:
            on_event(event, fields)
    return emit


def test_seeded_trace_is_stable_and_checked(tmp_path):
    _, tasks = schedule(0, 0, 0, 0)
    base = list(tasks.values())
    params = dict(seed=31, rate=0.3, distribution="poisson")
    trace = ArrivalTrace.generate(base, **params)
    assert trace == ArrivalTrace.generate(list(reversed(base)), **params)
    assert trace.trace_sha256 != ArrivalTrace.generate(base, **(params | {"seed": 32})).trace_sha256
    path = tmp_path / "trace.json"
    trace.save(path)
    assert trace == ArrivalTrace.load(path)
    with pytest.raises(FileExistsError):
        trace.save(path)
    corrupted = json.loads(path.read_text())
    corrupted["tasks"][-1]["arrival_s"] += 0.1
    path.write_text(json.dumps(corrupted))
    with pytest.raises(ValueError, match="digest mismatch"):
        ArrivalTrace.load(path)
    with pytest.raises(ValueError, match="duplicate"):
        ArrivalTrace.generate(base + base, **params)


def test_open_loop_arrives_during_active_task_and_rejects_only_when_waiting_queue_full():
    async def scenario():
        trace, tasks = schedule(0, 0.012, 0.025)
        first, second, third = [offer.task_id for offer in trace.tasks]
        release = asyncio.Event()
        events = []

        async def run(task, agent_id):
            if task["id"] == first:
                await release.wait()
            return answer("42", task["id"] == first)

        def on_event(event, row):
            if event == "task_terminal" and row["task_id"] == third:
                release.set()

        results = await run_open_loop(trace, tasks, run, record(events, on_event=on_event), max_active_tasks=1,
                                      queue_capacity=1, task_timeout_s=1)
        by_id = {result["task_id"]: result for result in results}
        assert [(by_id[t]["status"], by_id[t]["correct"]) for t in (first, second, third)] == [
            ("completed", True), ("completed", False), ("rejected", None),
        ]
        start = {r["task_id"]: r for r in events if r["event"] == "task_start"}
        terminal = {r["task_id"]: r for r in events if r["event"] == "task_terminal"}
        assert terminal[third]["elapsed_s"] <= terminal[first]["elapsed_s"] <= start[second]["elapsed_s"]
        assert start[second]["elapsed_s"] > start[second]["arrival_s"]
        assert terminal[second]["elapsed_s"] - terminal[second]["arrival_s"] >= 0.012
        assert len([r for r in events if r["event"] == "task_terminal"]) == len(trace.tasks)
        assert events[-1]["interrupted"] is False
    asyncio.run(scenario())


def test_running_and_pending_tasks_expire_at_their_absolute_deadline():
    async def scenario():
        trace, tasks = schedule(0, 0)
        events, cleanup = [], []

        async def run(task, agent_id):
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.append(task["id"])

        results = await run_open_loop(trace, tasks, run, record(events), max_active_tasks=1,
                                      queue_capacity=1, task_timeout_s=0.035)
        assert cleanup == [trace.tasks[0].task_id]
        assert {row["reason"] for row in results} == {"task_deadline", "admission_deadline"}
        assert {row["status"] for row in results} == {"timeout"}
        assert sum(row["event"] == "task_start" for row in events) == 1
    asyncio.run(scenario())


def test_a_task_admitted_late_gets_only_the_remaining_deadline():
    async def scenario():
        trace, tasks = schedule(0, 0)
        events = []
        first, second = trace.tasks

        async def run(task, agent_id):
            if task["id"] == first.task_id:
                await asyncio.sleep(0.08)
                return answer()
            await asyncio.Event().wait()

        await run_open_loop(trace, tasks, run, record(events), max_active_tasks=1, queue_capacity=1, task_timeout_s=0.12)
        start, end = [row for row in events if row.get("task_id") == second.task_id
                      and row["event"] in {"task_start", "task_terminal"}]
        assert end["reason"] == "task_deadline"
        assert end["elapsed_s"] >= 0.12
        assert end["elapsed_s"] - start["elapsed_s"] < 0.10
    asyncio.run(scenario())


def test_reply_observed_after_deadline_cannot_improve_correct_throughput():
    async def scenario():
        trace, tasks = schedule(0)
        events = []

        async def run(task, agent_id):
            time.sleep(0.025)  # A non-yielding operation crosses the deadline before its callback can run.
            return answer()

        result, = await run_open_loop(trace, tasks, run, record(events), max_active_tasks=1,
                                      queue_capacity=0, task_timeout_s=0.01)
        assert (result["status"], result["reason"], result["correct"]) == ("timeout", "task_deadline", None)
        assert result["deadline_overrun_s"] > 0
    asyncio.run(scenario())


def test_failure_empty_answer_self_cancellation_and_interrupted_arrivals():
    async def scenario():
        trace, tasks = schedule(0, 0, 0, 0)
        first, second, third, fourth = trace.tasks
        events = []

        async def run(task, agent_id):
            if task["id"] == first.task_id:
                raise RuntimeError("fixture")
            if task["id"] == second.task_id:
                raise asyncio.CancelledError
            if task["id"] == third.task_id:
                return answer("   ", False)
            return {"status": "truncated", "final_answer": "partial", "grade": {"correct": False}}

        results = await run_open_loop(trace, tasks, run, record(events), max_active_tasks=4,
                                      queue_capacity=0, task_timeout_s=0)
        assert {r["task_id"]: (r["status"], r["answered"], r["correct"]) for r in results} == {
            first.task_id: ("failed", False, None), second.task_id: ("cancelled", False, None),
            third.task_id: ("completed", False, None), fourth.task_id: ("failed", False, None),
        }

        trace, tasks = schedule(0, 30)
        events.clear()
        running = asyncio.Event()
        cleaned = asyncio.Event()

        async def block(task, agent_id):
            running.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        replay = asyncio.create_task(run_open_loop(trace, tasks, block, record(events), max_active_tasks=1,
                                                    queue_capacity=0, task_timeout_s=0))
        await running.wait()
        replay.cancel()
        with pytest.raises(asyncio.CancelledError):
            await replay
        assert cleaned.is_set()
        assert [(row["arrived"], row["status"]) for row in events if row["event"] == "task_terminal"] == [
            (True, "cancelled"), (False, "cancelled"),
        ]
        assert events[-1]["interrupted"] is True
    asyncio.run(scenario())


def test_gate_stays_reserved_across_tool_wait_and_receives_observations(tmp_path):
    async def scenario():
        trace, tasks = schedule(0, 0)
        events = []
        called = asyncio.Event()
        log = EventLog(tmp_path / "events.jsonl", "fixture", phase2=True)

        class Gate:
            owner = None
            seen = []

            def try_admit(self, offer, now_s):
                if self.owner:
                    return AdmissionDecision(False, reason="previous_task_open", total_working_set_tokens=9)
                self.owner = offer.task_id
                return AdmissionDecision(True, 9, "fits", 9)

            def observe(self, row):
                assert row["task_id"] == self.owner
                self.seen.append((row["event"], row["task_type"]))
                return {"total_working_set_tokens": 12}

            def release(self, offer, now_s):
                assert self.owner == offer.task_id
                self.owner = None
                return {"total_working_set_tokens": 0}

        gate = Gate()

        def on_event(event, row):
            if event == "task_admission_decision" and not row["allowed"]:
                called.set()

        async def run(task, agent_id):
            task_id = task["id"]
            log.write("tool_start", task_id=task_id)
            await called.wait()
            log.write("tool_end", task_id=task_id)
            return answer()

        try:
            results = await run_open_loop(trace, tasks, run, record(events, on_event=on_event), max_active_tasks=2,
                                          queue_capacity=1, task_timeout_s=1, gate=gate, agent_log=log)
        finally:
            log.close()
        assert [r["status"] for r in results] == ["completed", "completed"]
        assert gate.owner is None
        assert gate.seen == [("tool_start", "gsm8k"), ("tool_end", "gsm8k")] * 2
        assert any(r.get("total_working_set_tokens") == 12 for r in events)
    asyncio.run(scenario())
    with pytest.raises(ImportError):
        load_task_gate("unavailable_a_workingset_test:factory", {})


def test_a_broken_gate_invalidates_replay_and_releases_reservations(tmp_path):
    async def scenario():
        trace, tasks = schedule(0, 30)
        log = EventLog(tmp_path / "events.jsonl", "fixture", phase2=True)
        events = []
        active = set()

        class BrokenGate:
            def try_admit(self, offer, now_s):
                active.add(offer.task_id)
                return AdmissionDecision(True)

            def observe(self, event):
                raise ValueError("fixture adapter error")

            def release(self, offer, now_s):
                active.remove(offer.task_id)

        async def run(task, agent_id):
            log.write("request_prepared", task_id=task["id"])
            await asyncio.Event().wait()

        try:
            with pytest.raises(RuntimeError, match="task gate observe failed"):
                await run_open_loop(trace, tasks, run, record(events), max_active_tasks=1, queue_capacity=1,
                                    task_timeout_s=1, gate=BrokenGate(), agent_log=log)
        finally:
            log.close()
        assert not active
        assert len([r for r in events if r["event"] == "task_terminal"]) == 2
        assert events[-1]["interrupted"] is True
    asyncio.run(scenario())


def test_real_agent_cancellation_closes_stream_and_logs_request_terminal(tmp_path, monkeypatch):
    async def scenario():
        read = asyncio.Event()
        stream_closed = asyncio.Event()

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                read.set()
                await asyncio.Event().wait()
                yield b""

            async def aclose(self):
                stream_closed.set()

        async def handler(request):
            if request.url.path.endswith("input_tokens"):
                return httpx.Response(200, json={"input_tokens": 321})
            assert request.headers["X-Task-Type"] == "gsm8k"
            assert request.headers["X-Step-ID"] == "1"
            return httpx.Response(200, stream=Body())

        class FakeClient(LLMClient):
            def __init__(self, cfg):
                self.cfg = cfg
                self.http = httpx.AsyncClient(base_url=cfg.base_url, transport=httpx.MockTransport(handler))

        monkeypatch.setattr("agent.runner.LLMClient", FakeClient)
        trace, tasks = schedule(0)
        tasks[trace.tasks[0].task_id].update(question="1+1?", answer="2")
        events = []
        log_path = tmp_path / "events.jsonl"
        log = EventLog(log_path, "fixture", phase2=True)

        async def run(task, agent_id):
            return await run_task(task, agent_id, log=log, tokenizer_url="http://runtime")

        try:
            results = await run_open_loop(trace, tasks, run, record(events), max_active_tasks=1,
                                          queue_capacity=0, task_timeout_s=0.07)
        finally:
            log.close()
        assert results[0]["status"] == "timeout"
        assert read.is_set() and stream_closed.is_set()
        logged = [json.loads(line) for line in log_path.read_text().splitlines()]
        prepared = next(row for row in logged if row["event"] == "request_prepared")
        cancelled = next(row for row in logged if row["event"] == "request_cancelled")
        assert prepared["input_tokens"] == 321
        assert cancelled["request_id"] == prepared["request_id"]
    asyncio.run(scenario())


def test_python_tool_cancellation_reaps_subprocess(tmp_path):
    async def scenario():
        pid_path = tmp_path / "tool-pid"
        code = f"import os, time\nwith open({str(pid_path)!r}, 'w') as f: f.write(str(os.getpid()))\ntime.sleep(30)"
        task = asyncio.create_task(run_python(code, 60, 4000))
        async with asyncio.timeout(3):
            while not pid_path.exists() or not pid_path.read_text():
                await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_path.read_text()), 0)
    asyncio.run(scenario())
