"""TEST FIXTURE. Small deterministic HTTP backend, separate from real inference."""
import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
parser.add_argument("--version", action="store_true")
parser.add_argument("--port", type=int, default=8080)
parser.add_argument("-np", type=int, default=8)
parser.add_argument("-c", type=int, default=65536)
parser.add_argument("--service-s", type=float, default=0.12)
args, _ = parser.parse_known_args()
if args.version:
    print("TEST FIXTURE runtime")
    raise SystemExit

active = set()
lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def reply(self, obj):
        raw = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        with lock:
            busy = set(active)
        if self.path == "/health":
            self.reply({"status": "ok"})
        elif self.path == "/props":
            self.reply({"total_slots": args.np, "model_path": "TEST FIXTURE", "model_alias": "TEST FIXTURE",
                        "default_generation_settings": {"n_ctx": args.c}})
        elif self.path == "/slots":
            self.reply([{"id": i, "is_processing": i in busy, "n_prompt_tokens": 0,
                         "next_token": []} for i in range(args.np)])
        elif self.path == "/metrics":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(f"llamacpp:requests_processing {len(busy)}\nllamacpp:requests_deferred 0\n".encode())
        else:
            self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path in {"/v1/chat/completions/input_tokens", "/tokenize"}:
            self.reply({"input_tokens": len(json.dumps(body["messages"]).split())})
            return
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        with lock:
            slot = next(i for i in range(args.np) if i not in active)
            active.add(slot)
        try:
            time.sleep(args.service_s)
            tools = body.get("tools", [])
            tool_name = tools[0]["function"]["name"] if tools else None
            tool_arguments = {"python": {"code": "print(2)"}, "search": {"query": "fixture"},
                              "read_page": {"page": 1}}
            if tool_name in tool_arguments and all(m["role"] != "tool" for m in body["messages"]):
                delta = {"tool_calls": [{"index": 0, "id": "call-fixture", "type": "function",
                                         "function": {"name": tool_name,
                                                      "arguments": json.dumps(tool_arguments[tool_name])}}]}
                reason = "tool_calls"
            else:
                # Exercise both grading outcomes on the known historical mixed smoke.
                known_development_math = any(
                    m.get("role") == "user" and str(m.get("content")).startswith("If Ann is 9 years old")
                    for m in body["messages"])
                answer = 21 if known_development_math else 2
                delta, reason = {"content": f"Final answer: {answer}"}, "stop"
            chunks = ({"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]},
                      {"choices": [{"delta": delta, "finish_reason": None}]},
                      {"choices": [{"delta": {}, "finish_reason": reason}],
                       "timings": {"cache_n": 0, "prompt_n": 20, "predicted_n": 4},
                       "usage": {"prompt_tokens": 20, "completion_tokens": 4}})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
        except OSError:
            pass  # Simulate a backend which may finish after the HTTP client disconnects.
        finally:
            with lock:
                active.remove(slot)


ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
