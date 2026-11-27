"""Loopback integration checks for request cancellation and backend drain."""

import asyncio
import functools
import json
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent.arrival_trace import ArrivalTrace, TaskOffer
from agent.config import load_config
from agent.events import EventLog
from agent.open_loop import run_open_loop
from agent.runner import run_task
from scripts import run_experiment as harness

ROOT = Path(__file__).resolve().parents[1]


def test_client_timeout_preserves_residual_backend_work_and_drops_queued_request(tmp_path, monkeypatch):
    allow_backend_finish = threading.Event()
    processing = threading.Event()
    generations = []

    class BlockingRuntime(BaseHTTPRequestHandler):
        def reply(self, raw, content_type="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            busy = processing.is_set()
            if self.path == "/slots":
                self.reply(json.dumps([{"is_processing": busy}]).encode())
            elif self.path == "/metrics":
                self.reply(f"llamacpp:requests_processing {int(busy)}\nllamacpp:requests_deferred 0\n".encode(),
                           "text/plain")
            else:
                self.send_error(404)

        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            generations.append(req["messages"][-1]["content"])
            processing.set()
            try:
                if allow_backend_finish.wait(6):
                    self.reply(b'data: {"choices": []}\n\ndata: [DONE]\n\n', "text/event-stream")
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                processing.clear()

        def log_message(self, *_args):
            pass

    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        scheduler_port = reservation.getsockname()[1]
    with ThreadingHTTPServer(("127.0.0.1", 0), BlockingRuntime) as backend:
        backend_thread = threading.Thread(target=backend.serve_forever, daemon=True)
        backend_thread.start()
        monkeypatch.setattr(harness, "LLAMA_PORT", backend.server_port)
        monkeypatch.setattr(harness, "SCHEDULER_PORT", scheduler_port)
        proxy = f"http://127.0.0.1:{scheduler_port}"
        scheduler_log = tmp_path / "scheduler.jsonl"
        command = [sys.executable, str(ROOT / "scheduler.py"), "--phase2-status", "--k", "1", "--port",
                   str(scheduler_port), "--model-url", f"http://127.0.0.1:{backend.server_port}/v1/chat/completions",
                   "--log", str(scheduler_log), "--network-timeout", "5"]
        with (tmp_path / "scheduler.out").open("w") as output:
            scheduler = subprocess.Popen(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT)
            try:
                expires = time.monotonic() + 3
                while not harness.get_json(proxy + "/phase2/status") and time.monotonic() < expires:
                    if scheduler.poll() is not None:
                        break
                    time.sleep(0.015)
                assert harness.get_json(proxy + "/phase2/status") == {
                    "unfinished_requests": 0, "controller_error": False,
                }
                trace = ArrivalTrace(0, (TaskOffer("gsm8k-first", "gsm8k", 0.0),
                                         TaskOffer("gsm8k-second", "gsm8k", 0.1)))
                tasks = {row.task_id: {"id": row.task_id, "type": row.task_type,
                                      "question": row.task_id, "answer": "2"} for row in trace.tasks}
                config = load_config()
                config = replace(config, llm=replace(config.llm, base_url=proxy, read_timeout_s=3))
                agent_log_path = tmp_path / "events.jsonl"
                agent_log = EventLog(agent_log_path, "test-only", phase2=True)
                try:
                    results = asyncio.run(run_open_loop(
                        trace, tasks, functools.partial(run_task, cfg=config, log=agent_log), lambda *a, **k: None,
                        max_active_tasks=2, queue_capacity=1, task_timeout_s=0.5,
                    ))
                finally:
                    agent_log.close()
                assert {row["status"] for row in results} == {"timeout"}
                events = [json.loads(line) for line in agent_log_path.read_text().splitlines()]
                cancelled = {row["request_id"] for row in events if row["event"] == "request_cancelled"}
                assert len(cancelled) == 2
                assert generations == ["gsm8k-first"]

                blocked = harness.drain_backend(tmp_path, timeout_s=0.15, expected_slots=1)
                assert blocked["verified_idle"] is False
                assert blocked["residual_requests"] >= 1
                assert blocked["runtime_busy_slots"] == 1
                allow_backend_finish.set()

                drained = harness.drain_backend(tmp_path, timeout_s=3, expected_slots=1)
                assert drained["verified_idle"] is True
                assert drained["residual_requests"] == 0
                assert generations == ["gsm8k-first"]
                expires = time.monotonic() + 1
                while time.monotonic() < expires:
                    rows = [json.loads(line) for line in scheduler_log.read_text().splitlines()] if scheduler_log.exists() else []
                    if len(rows) >= 2:
                        break
                    time.sleep(0.015)
                assert {row["request_id"] for row in rows} == cancelled
                queued = next(row for row in rows if row["task_id"] == "gsm8k-second")
                assert queued["http_status"] == 499 and queued["model_started_unix_s"] is None
            finally:
                allow_backend_finish.set()
                harness.stop(scheduler, timeout_s=5)
                backend.shutdown()
                backend_thread.join(timeout=3)
