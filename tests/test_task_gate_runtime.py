import asyncio
import functools
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from agent.client import ChatResult
from agent.config import load_config
from agent.runner import run_batch, run_task
from agent.task_gate_runtime import TaskGateRuntime, TokenCounter
from agent.tools import Tool
from scripts.compare_task_gate import compare


def test_real_agent_path_uses_gate_and_releases_after_tool_wait(monkeypatch):
    async def scenario():
        decisions = []
        gate = TaskGateRuntime(50, decisions.append)
        first_in_tool = asyncio.Event()
        release_first = asyncio.Event()

        async def wait_tool():
            first_in_tool.set()
            await release_first.wait()
            return "finished"

        class FakeClient:
            def __init__(self, cfg):
                pass

            def build_body(self, messages, tools):
                return {"messages": messages, "tools": tools}

            async def chat(self, messages, tools, headers=None):
                if messages[1]["content"] == "first" and len(messages) == 2:
                    return ChatResult(
                        {"role": "assistant", "content": "", "tool_calls": [
                            {"id": "call", "function": {"name": "wait", "arguments": "{}"}}
                        ]},
                        "tool_calls", {"cache_n": 0, "prompt_n": 10, "predicted_n": 1}, {},
                        1, 1, 1, 1,
                    )
                return ChatResult(
                    {"role": "assistant", "content": "Final answer: 1"},
                    "stop", {"cache_n": 0, "prompt_n": 10, "predicted_n": 1}, {},
                    1, 1, 1, 1,
                )

            async def aclose(self):
                pass

        class FakeCounter:
            async def count(self, body):
                if body["messages"][1]["content"] != "first":
                    return 15
                return 40 if len(body["messages"]) == 2 else 60

        monkeypatch.setattr("agent.runner.LLMClient", FakeClient)
        monkeypatch.setattr("agent.runner.make_tools", lambda kind, cfg, task: [
            Tool("wait", "test tool", {"type": "object"}, wait_tool)
        ])
        counter = FakeCounter()
        cfg = load_config()
        tasks = [
            {"id": "a", "type": "gsm8k", "question": "first", "answer": "1"},
            {"id": "b", "type": "gsm8k", "question": "second", "answer": "1"},
        ]

        async def initial(task):
            return 40 if task["id"] == "a" else 15

        run = asyncio.create_task(run_batch(
            tasks, 2, functools.partial(run_task, cfg=cfg, gate=gate, counter=counter),
            gate=gate, estimate_initial=initial,
        ))
        await first_in_tool.wait()
        for _ in range(10):
            if gate.gate.waiting:
                break
            await asyncio.sleep(0)
        assert gate.gate.active == {"a": 40}
        assert gate.gate.waiting == (("b", 15),)
        release_first.set()
        results = await asyncio.wait_for(run, timeout=1)
        assert [r["status"] for r in results] == ["answered", "answered"]
        assert [d.task_id for d in decisions if d.event == "admitted"] == ["a", "b"]
        assert any(d.event == "updated" and d.task_id == "a" and d.estimate == 60 for d in decisions)
        assert gate.gate.active == {}

    asyncio.run(scenario())


def test_cancelled_waiter_is_removed_and_does_not_block_next():
    async def scenario():
        gate = TaskGateRuntime(10, lambda decision: None)
        gate.submit("a", 10)
        await gate.wait("a")
        gate.submit("b", 10)
        gate.submit("c", 1)
        waiter = asyncio.create_task(gate.wait("b"))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        gate.finish("a", "completed")
        await asyncio.wait_for(gate.wait("c"), timeout=1)
        gate.finish("c", "completed")
        assert gate.gate.active == {}
        assert gate.gate.waiting == ()

    asyncio.run(scenario())


def test_cancel_after_admission_releases_reservation():
    async def scenario():
        gate = TaskGateRuntime(10, lambda decision: None)
        gate.submit("a", 10)
        await gate.wait("a")
        gate.submit("b", 10)
        waiter = asyncio.create_task(gate.wait("b"))
        await asyncio.sleep(0)
        gate.finish("a", "completed")
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert gate.gate.active == {}

    asyncio.run(scenario())


def test_token_counter_checks_server_response():
    async def scenario():
        counter = TokenCounter("http://test")
        await counter.http.aclose()
        counter.http = httpx.AsyncClient(
            base_url="http://test",
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"input_tokens": 12})),
        )
        try:
            assert await counter.count({"messages": []}) == 12
        finally:
            await counter.aclose()

    asyncio.run(scenario())


def test_token_counter_failure_is_not_treated_as_zero():
    async def scenario():
        counter = TokenCounter("http://test")
        await counter.http.aclose()
        counter.http = httpx.AsyncClient(
            base_url="http://test",
            transport=httpx.MockTransport(lambda req: httpx.Response(503)),
        )
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await counter.count({"messages": []})
        finally:
            await counter.aclose()

    asyncio.run(scenario())


def test_runner_cli_produces_comparable_offline_results(monkeypatch, tmp_path):
    import agent.runner as runner

    class FakeClient:
        def __init__(self, cfg):
            pass

        def build_body(self, messages, tools):
            return {"messages": messages, "tools": tools}

        async def chat(self, messages, tools, headers=None):
            return ChatResult(
                {"role": "assistant", "content": "Final answer: 1"},
                "stop", {"cache_n": 0, "prompt_n": 10, "predicted_n": 1}, {},
                1, 1, 1, 1,
            )

        async def aclose(self):
            pass

    class FakeCounter:
        def __init__(self, url):
            pass

        async def count(self, body):
            return 10

        async def aclose(self):
            pass

    tasks = [
        {"id": "a", "type": "gsm8k", "question": "first", "answer": "1"},
        {"id": "b", "type": "gsm8k", "question": "second", "answer": "1"},
    ]
    monkeypatch.setattr(runner, "LLMClient", FakeClient)
    monkeypatch.setattr(runner, "TokenCounter", FakeCounter)
    monkeypatch.setattr(runner, "select_tasks", lambda specs: tasks.copy())
    baseline = tmp_path / "baseline"
    gated = tmp_path / "gated"
    monkeypatch.setattr(sys, "argv", ["runner", "gsm8k:0-1", "--agents", "2", "--out", str(baseline)])
    runner.main()
    monkeypatch.setattr(sys, "argv", [
        "runner", "gsm8k:0-1", "--agents", "2", "--out", str(gated),
        "--task-gate-budget", "15", "--task-gate-growth-tokens", "0",
        "--task-gate-tokenizer-url", "http://test",
    ])
    runner.main()
    rows = compare([baseline, gated])
    assert [row["correct"] for row in rows] == [2, 2]
    assert rows[1]["budget"] == 15


def test_runner_with_http_token_counter_and_streamed_model(monkeypatch, tmp_path):
    import agent.runner as runner

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/chat/completions/input_tokens":
                assert body["messages"] and body["tools"]
                data = json.dumps({"input_tokens": 10}).encode()
                content_type = "application/json"
            elif self.path == "/v1/chat/completions":
                chunks = [
                    {"choices": [{"delta": {"content": "Final answer: 1"}, "finish_reason": "stop"}]},
                    {"choices": [], "timings": {"cache_n": 0, "prompt_n": 10, "predicted_n": 1}, "usage": {}},
                ]
                data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode() + b"data: [DONE]\n\n"
                content_type = "text/event-stream"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    out = tmp_path / "run"
    monkeypatch.setattr(runner, "select_tasks", lambda specs: [
        {"id": "a", "type": "gsm8k", "question": "first", "answer": "1"},
        {"id": "b", "type": "gsm8k", "question": "second", "answer": "1"},
    ])
    monkeypatch.setattr(sys, "argv", [
        "runner", "gsm8k:0-1", "--agents", "2", "--out", str(out),
        "--set", f"llm.base_url={url}", "--task-gate-budget", "15",
        "--task-gate-growth-tokens", "0", "--task-gate-tokenizer-url", url,
    ])
    try:
        runner.main()
        sweep = tmp_path / "sweep"
        subprocess.run([
            sys.executable, "-m", "scripts.run_task_gate_sweep", "gsm8k:0-1",
            "--out", str(sweep), "--budgets", "15", "--growth-tokens", "0",
            "--tokenizer-url", url, "--agents", "2", "--repeats", "1",
            "--set", f"llm.base_url={url}", "--execute",
        ], check=True, capture_output=True, text=True, timeout=30)
        report = subprocess.run([
            sys.executable, "-m", "scripts.compare_task_gate", "--sweep", str(sweep),
        ], check=True, capture_output=True, text=True, timeout=10)
        assert len(json.loads(report.stdout)["runs"]) == 2
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert compare([out])[0]["correct"] == 2
    gate_events = [json.loads(line) for line in (out / "task_gate.jsonl").read_text().splitlines()]
    assert [row["event"] for row in gate_events].count("updated") == 2
