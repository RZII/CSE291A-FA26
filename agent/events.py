"""Event log: one JSON object per line, one file per run (events.jsonl).

Every event has: ts (Unix seconds), event, run_id, agent_id, task_id, step (null for
task-level events). Event types and their extra fields:

    task_start    task_type, long_answer (tasks.response_length)
    request_sent  request_id
    first_token   request_id, ts_first_delta   (ts = first SSE chunk = server's 1st token)
    request_end   request_id, finish_reason, timings (raw llama.cpp), usage (raw)
    request_error request_id, error, kind (agent/client.py error_kind), http_status
    tool_start    tool, call_id
    tool_end      tool, call_id, ok, output_chars, delay_s
    task_end      status, steps, correct, pred, em, f1, final_context_tokens, error
                  (status "timeout": agent.task_timeout_s hit; steps is null, the last request has no end)

Each request also carries X-Run-ID / X-Task-ID / X-Agent-ID / X-Request-ID / X-Step-ID headers
(the names 2号's scheduler requires), so the scheduler logs the same request_id. The event
format itself is not yet aligned with 4号.
"""

import json
import uuid
from dataclasses import dataclass
from pathlib import Path

from agent.phase2_clock import timestamp


class EventLog:
    def __init__(self, path: Path, run_id: str, *, phase2=False, observer=None):
        self.run_id = run_id
        self.phase2 = phase2
        self.observer = observer
        self.f = open(path, "x" if phase2 else "a", encoding="utf-8")

    def write(self, event: str, ts: float | None = None, **fields):
        row = {"ts": ts if ts is not None else timestamp(), "event": event, "run_id": self.run_id, **fields}
        self.f.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.f.flush()  # a crash leaves only complete lines; `tail -f` works
        if self.observer is not None:
            self.observer(row)

    def close(self):
        self.f.close()


@dataclass
class Tracer:
    """One task's view of the log: fills in agent_id / task_id. log=None -> events are dropped."""

    log: EventLog | None
    agent_id: str
    task_id: str
    task_type: str | None = None

    @property
    def phase2(self) -> bool:
        return bool(self.log and self.log.phase2)

    def emit(self, event: str, step: int | None = None, ts: float | None = None, **fields):
        if self.log:
            if self.phase2:
                fields.setdefault("step_id", step)
            self.log.write(event, ts, agent_id=self.agent_id, task_id=self.task_id, step=step, **fields)

    def new_request(self, step: int) -> tuple[str, dict]:
        request_id = uuid.uuid4().hex
        headers = {
            "X-Run-ID": self.log.run_id if self.log else "-",
            "X-Task-ID": self.task_id,
            "X-Agent-ID": self.agent_id,
            "X-Request-ID": request_id,
            "X-Step-ID": str(step),
        }
        if self.phase2 and self.task_type is not None:
            headers["X-Task-Type"] = self.task_type
        return request_id, headers


NO_TRACE = Tracer(None, "-", "-")
