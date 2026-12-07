"""Production Adaptive K checks against a controlled loopback runtime."""

import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.events import EventLog
from agent.open_loop import run_open_loop
from agent.working_set_gate import WorkingSetGate
from scripts.phase2_metrics import make_timeline, policy_metrics


ROOT = Path(__file__).resolve().parents[1]


def wait_until(check, message, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.01)
    raise AssertionError(message)


class ControlledRuntime:
    def __init__(self, names, *, tokens=30, overflow=(), delayed_eof=()):
        self.tokens = tokens
        self.overflow = set(overflow)
        self.delayed_eof = set(delayed_eof)
        self.started = {name: threading.Event() for name in names}
        self.counted = {name: threading.Event() for name in names}
        self.finish = {name: threading.Event() for name in names}
        self.allow_eof = {name: threading.Event() for name in names}
        self.lock = threading.Lock()
        self.active = set()
        self.peak_active = 0

    def handler(self):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def reply(self, body, content_type="application/json"):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                assert self.path == "/slots"
                with state.lock:
                    active = len(state.active)
                self.reply(json.dumps([{"is_processing": n < active, "n_prompt_tokens": 0}
                                       for n in range(4)]).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name = body["messages"][-1]["content"]
                if self.path == "/v1/chat/completions/input_tokens":
                    state.counted[name].set()
                    self.reply(json.dumps({"input_tokens": state.tokens}).encode())
                    return
                assert self.path == "/v1/chat/completions"
                with state.lock:
                    state.active.add(name)
                    state.peak_active = max(state.peak_active, len(state.active))
                state.started[name].set()
                try:
                    assert state.finish[name].wait(6), f"test did not release {name}"
                    if name in state.overflow:
                        event = {"error": {"code": 500, "message": "Context size has been exceeded.",
                                           "type": "server_error"}}
                    else:
                        event = {"choices": [], "timings": {"cache_n": 0, "prompt_n": state.tokens,
                                                              "predicted_n": 1}}
                    raw = b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"
                    if name in state.delayed_eof:
                        first, last = raw.split(b"data: [DONE]", 1)
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(first)
                        self.wfile.flush()
                        assert state.allow_eof[name].wait(6), "test did not release delayed stream EOF"
                        self.wfile.write(b"data: [DONE]" + last)
                        self.wfile.flush()
                        return
                    with state.lock:
                        state.active.discard(name)
                    self.reply(raw, "text/event-stream")
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    with state.lock:
                        state.active.discard(name)

        return Handler


@contextmanager
def running_scheduler(tmp_path, runtime, *, initial_k=2, max_k=2, budget=1000,
                      window_requests=20, queue_capacity=8):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    server = ThreadingHTTPServer(("127.0.0.1", 0), runtime.handler())
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = {"initial_k": initial_k, "min_k": 1, "max_k": max_k,
              "reuse_low": 0.4, "reuse_high": 0.7, "window_requests": window_requests,
              "min_long_samples": 1, "long_context_tokens": 8192, "consecutive_windows": 2}
    log = tmp_path / "scheduler.jsonl"
    command = [sys.executable, str(ROOT / "scheduler.py"), "--phase2-status", "--port", str(port),
               "--k", str(initial_k), "--policy", "kv-admission", "--kv-budget", str(budget),
               "--kv-headroom", "1", "--kv-margin-tokens", "0", "--queue-capacity", str(queue_capacity),
               "--adaptive-k", "agent.adaptive_k:AdaptiveKController", "--adaptive-config", json.dumps(config),
               "--model-url", f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
               "--log", str(log), "--network-timeout", "5"]
    with (tmp_path / "scheduler.out").open("w") as output:
        process = subprocess.Popen(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT)
        origin = f"http://127.0.0.1:{port}"
        try:
            def ready():
                assert process.poll() is None, (tmp_path / "scheduler.out").read_text()
                try:
                    with urllib.request.urlopen(origin + "/phase2/status", timeout=0.1) as response:
                        return json.load(response)["controller_error"] is False
                except OSError:
                    return False
            wait_until(ready, "production scheduler did not become ready")
            yield origin, port, log
        finally:
            for event in runtime.finish.values():
                event.set()
            for event in runtime.allow_eof.values():
                event.set()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


def request_parts(name):
    body = {"model": "controlled-test", "messages": [{"role": "user", "content": name}],
            "max_tokens": 20, "stream": True}
    headers = {"Content-Type": "application/json", "X-Run-ID": "part-b-integration",
               "X-Task-ID": name, "X-Task-Type": "gsm8k", "X-Agent-ID": name,
               "X-Request-ID": name, "X-Step-ID": "1"}
    return json.dumps(body).encode(), headers


def send_request(origin, name):
    body, headers = request_parts(name)
    request = urllib.request.Request(origin + "/v1/chat/completions", data=body, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=6)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, response.read()


def rows_by_id(log):
    if not log.exists():
        return {}
    return {row["request_id"]: row for row in map(json.loads, log.read_text().splitlines())}


def test_working_set_gate_and_adaptive_scheduler_with_open_loop(tmp_path):
    async def scenario(origin, scheduler_log, runtime):
        offers = tuple(TaskOffer(name, "gsm8k", 0) for name in ("first", "second"))
        trace = ArrivalTrace(0, offers)
        tasks = {item.task_id: {"id": item.task_id, "type": item.task_type} for item in offers}
        gate = WorkingSetGate(415, str(ROOT / "role_b/growth-historical.json"))
        agent_log = EventLog(tmp_path / "agent-events.jsonl", "integration", phase2=True)
        events = []

        async def run(task, agent_id):
            task_id = task["id"]
            agent_log.write("request_prepared", task_id=task_id, agent_id=agent_id,
                            step=1, input_tokens=runtime.tokens, output_token_limit=20, count_error=None)
            status, _ = await asyncio.to_thread(send_request, origin, task_id)
            assert status == 200
            return {"status": "answered", "final_answer": "ok", "grade": {"correct": True}}

        replay = asyncio.create_task(run_open_loop(
            trace, tasks, run, lambda event, **fields: events.append({"event": event, **fields}),
            max_active_tasks=2, queue_capacity=2, task_timeout_s=5, gate=gate, agent_log=agent_log,
        ))
        try:
            assert await asyncio.to_thread(runtime.started["first"].wait, 2)
            async with asyncio.timeout(2):
                while not any(e["event"] == "task_admission_decision" and e["task_id"] == "second"
                              and not e["allowed"] for e in events):
                    await asyncio.sleep(0.01)
            assert not runtime.started["second"].is_set()
            assert any(e["event"] == "working_set_update" and e["source"] == "request_prepared"
                       and e["working_set_tokens"] == 158 for e in events)
            runtime.finish["first"].set()
            assert await asyncio.to_thread(runtime.started["second"].wait, 2)
            runtime.finish["second"].set()
            results = await replay
            assert [r["status"] for r in results] == ["completed", "completed"]
            assert gate.total == 0
            first_terminal = next(e["elapsed_s"] for e in events
                                  if e["event"] == "task_terminal" and e["task_id"] == "first")
            second_start = next(e["elapsed_s"] for e in events
                                if e["event"] == "task_start" and e["task_id"] == "second")
            assert first_terminal <= second_start
            await asyncio.to_thread(wait_until, lambda: len(rows_by_id(scheduler_log)) == 2,
                                    "scheduler feedback was not logged")
            rows = rows_by_id(scheduler_log)
            assert set(rows) == {"first", "second"}
            assert all(row["policy_feedback_window"]["counted"] for row in rows.values())
            assert all(row["policy_k_current"] == 2 for row in rows.values())
        finally:
            if not replay.done():
                replay.cancel()
                await asyncio.gather(replay, return_exceptions=True)
            agent_log.close()

    runtime = ControlledRuntime(("first", "second"))
    with running_scheduler(tmp_path, runtime) as (origin, _port, log):
        asyncio.run(scenario(origin, log, runtime))


def test_stream_overflow_lowers_future_k_without_interrupting_inflight(tmp_path):
    runtime = ControlledRuntime(("overflow", "inflight", "queued"), overflow=("overflow",))
    with running_scheduler(tmp_path, runtime) as (origin, _port, log), ThreadPoolExecutor(3) as pool:
        overflow = pool.submit(send_request, origin, "overflow")
        assert runtime.started["overflow"].wait(2)
        inflight = pool.submit(send_request, origin, "inflight")
        assert runtime.started["inflight"].wait(2)
        queued = pool.submit(send_request, origin, "queued")
        wait_until(lambda: status_count(origin) == 3, "third request was not queued")

        runtime.finish["overflow"].set()
        status, response = overflow.result(timeout=3)
        assert status == 200 and b"Context size has been exceeded" in response
        wait_until(lambda: "overflow" in rows_by_id(log), "overflow feedback was not logged")
        row = rows_by_id(log)["overflow"]
        signal = row["policy_overflow_signal"]
        assert (signal["feedback"]["k_current"], signal["decision"]["k_current"]) == (2, 1)
        assert (row["policy_k_previous"], row["policy_k_current"]) == (1, 1)
        assert row["policy_feedback"]["overflow_already_reported"] is True
        assert row["policy_context_overflow"] is True
        assert row["policy_adjustment_reason"]
        assert isinstance(row["policy_feedback_window"], dict)
        assert not inflight.done()
        assert not runtime.started["queued"].wait(0.12)

        runtime.finish["inflight"].set()
        assert inflight.result(timeout=3)[0] == 200
        assert runtime.started["queued"].wait(2)
        runtime.finish["queued"].set()
        assert queued.result(timeout=3)[0] == 200
        wait_until(lambda: "queued" in rows_by_id(log), "queued request was not logged")
        assert rows_by_id(log)["queued"]["policy_k_at_admit"] == 1


def test_overflow_signal_reduces_k_before_delayed_stream_eof(tmp_path):
    names = ("overflow", "inflight", "queued")
    runtime = ControlledRuntime(names, overflow=("overflow",), delayed_eof=("overflow",))
    forwarded_error = threading.Event()

    def observe_error_line(origin):
        body, headers = request_parts("overflow")
        request = urllib.request.Request(origin + "/v1/chat/completions", data=body, headers=headers)
        with urllib.request.urlopen(request, timeout=6) as response:
            line = response.readline()
            assert b"Context size has been exceeded" in line
            forwarded_error.set()  # The scheduler processed this signal before forwarding the line.
            return response.status, line + response.read()

    with running_scheduler(tmp_path, runtime) as (origin, _port, log), ThreadPoolExecutor(3) as pool:
        overflow = pool.submit(observe_error_line, origin)
        assert runtime.started["overflow"].wait(2)
        inflight = pool.submit(send_request, origin, "inflight")
        assert runtime.started["inflight"].wait(2)
        queued = pool.submit(send_request, origin, "queued")
        wait_until(lambda: status_count(origin) == 3, "third request was not queued")
        runtime.finish["overflow"].set()
        assert forwarded_error.wait(2)
        assert not overflow.done()

        runtime.finish["inflight"].set()
        assert inflight.result(timeout=3)[0] == 200
        wait_until(lambda: "inflight" in rows_by_id(log), "inflight completion was not logged")
        assert rows_by_id(log)["inflight"]["policy_k_current"] == 1
        # The overflow request still holds its reservation until its delayed EOF.
        assert not runtime.started["queued"].wait(0.12)
        with runtime.lock:
            assert "overflow" in runtime.active

        runtime.allow_eof["overflow"].set()
        assert overflow.result(timeout=3)[0] == 200
        assert runtime.started["queued"].wait(2)
        runtime.finish["queued"].set()
        assert queued.result(timeout=3)[0] == 200
        wait_until(lambda: len(rows_by_id(log)) == 3, "requests were not logged")
        completed_rows = list(rows_by_id(log).values())
        signal = rows_by_id(log)["overflow"]["policy_overflow_signal"]
        assert signal["feedback"]["active_requests"] == 2
        assert signal["feedback"]["active_tokens"] == 100
        assert signal["decision"]["k_current"] == 1
        assert signal["decision"]["reason"] == "decrease_context_overflow"
        assert signal["feedback"]["ts"] < rows_by_id(log)["inflight"]["policy_feedback_ts"]
        timeline = make_timeline([], [], [], completed_rows, {"k": 2},
                                 min(row["timestamp_unix_s"] for row in completed_rows))
        measured = policy_metrics(completed_rows, [], timeline, {"k": 2}, [])
        assert measured["k_changes"] == 1
        assert measured["adjustment_reasons"]["decrease_context_overflow"] == 1
        assert [row["event"] for row in timeline if row.get("decision_reason") == "decrease_context_overflow"] == [
            "context_overflow_signal",
        ]


def test_increased_k_preserves_request_token_budget(tmp_path):
    names = ("first", "second", "third", "fourth")
    runtime = ControlledRuntime(names)
    # Each reservation is 30 input + 20 output; 90 tokens can fit only one.
    with running_scheduler(tmp_path, runtime, initial_k=1, budget=90, window_requests=1) as (
        origin, _port, log
    ), ThreadPoolExecutor(4) as pool:
        futures = {}
        for name in names:
            futures[name] = pool.submit(send_request, origin, name)
            if name in ("first", "second"):
                assert runtime.counted[name].wait(2)
            wait_until(lambda: status_count(origin) == len(futures), "request was not queued")
        assert runtime.started["first"].wait(2)
        runtime.finish["first"].set()
        assert futures["first"].result(timeout=3)[0] == 200
        assert runtime.started["second"].wait(2)
        assert runtime.counted["third"].wait(2)
        # The counter response is followed by /slots and publishing the head reservation.
        time.sleep(0.05)
        runtime.finish["second"].set()
        assert futures["second"].result(timeout=3)[0] == 200
        wait_until(lambda: "second" in rows_by_id(log), "second feedback was not logged")
        assert rows_by_id(log)["second"]["policy_k_current"] == 2
        assert runtime.started["third"].wait(2)
        assert not runtime.started["fourth"].wait(0.12)
        runtime.finish["third"].set()
        assert futures["third"].result(timeout=3)[0] == 200
        assert runtime.started["fourth"].wait(2)
        runtime.finish["fourth"].set()
        assert futures["fourth"].result(timeout=3)[0] == 200
        wait_until(lambda: len(rows_by_id(log)) == 4, "completed requests were not logged")
        rows = rows_by_id(log).values()
        assert all(row["policy_active_tokens_at_admit"] <= 90 for row in rows)
        assert runtime.peak_active == 1


def test_queued_cancellation_and_rejections_do_not_complete_feedback_windows(tmp_path):
    names = ("first", "cancelled", "third", "rejected1", "rejected2")
    runtime = ControlledRuntime(names)
    with running_scheduler(tmp_path, runtime, initial_k=1, window_requests=2, queue_capacity=1) as (
        origin, port, log
    ), ThreadPoolExecutor(2) as pool:
        first = pool.submit(send_request, origin, "first")
        assert runtime.started["first"].wait(2)
        body, headers = request_parts("cancelled")
        headers.update({"Host": f"127.0.0.1:{port}", "Content-Length": str(len(body))})
        raw = ("POST /v1/chat/completions HTTP/1.1\r\n" +
               "".join(f"{key}: {value}\r\n" for key, value in headers.items()) + "\r\n").encode() + body
        cancelled = socket.create_connection(("127.0.0.1", port), timeout=2)
        try:
            cancelled.sendall(raw)
            assert runtime.counted["cancelled"].wait(2)
            third = pool.submit(send_request, origin, "third")
            # Both worker threads are occupied; third remains in the bounded queue.
            wait_until(lambda: status_count(origin) == 3, "third request was not queued")
            assert send_request(origin, "rejected1")[0] == 429
            assert send_request(origin, "rejected2")[0] == 429
        finally:
            cancelled.close()
        wait_until(lambda: "cancelled" in rows_by_id(log), "queued cancellation was not logged")
        assert not runtime.started["cancelled"].is_set()
        assert not runtime.started["third"].wait(0.08)
        runtime.finish["first"].set()
        assert first.result(timeout=3)[0] == 200
        assert runtime.started["third"].wait(2)
        runtime.finish["third"].set()
        assert third.result(timeout=3)[0] == 200
        wait_until(lambda: len(rows_by_id(log)) == 5, "terminal outcomes were not logged")
        rows = rows_by_id(log)
        assert rows["cancelled"]["http_status"] == 499
        for name in ("cancelled", "rejected1", "rejected2"):
            assert rows[name]["model_started_unix_s"] is None
            assert rows[name]["policy_feedback_window"]["closed"] is False
            assert rows[name]["policy_feedback_window_valid"] is None
        assert not rows["first"]["policy_feedback_window"]["closed"]
        assert rows["third"]["policy_feedback_window"]["closed"]
        assert all(row["policy_k_current"] == 1 for row in rows.values())


def status_count(origin):
    with urllib.request.urlopen(origin + "/phase2/status", timeout=0.2) as response:
        return json.load(response)["unfinished_requests"]
