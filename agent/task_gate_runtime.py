"""Async adapter and llama.cpp token counter for the optional task gate."""

import asyncio
from collections.abc import Callable

import httpx

from agent.task_gate import GateDecision, TaskGate


class GateRecordingError(RuntimeError):
    """A gate decision could not be recorded; the run must stop."""


class TokenCounter:
    def __init__(self, base_url: str):
        self.http = httpx.AsyncClient(base_url=base_url, timeout=10.0)

    async def count(self, body: dict) -> int:
        response = await self.http.post("/v1/chat/completions/input_tokens", json=body)
        response.raise_for_status()
        count = response.json()["input_tokens"]
        if type(count) is not int or count < 0:
            raise ValueError("input_tokens must be a non-negative integer")
        return count

    async def aclose(self):
        await self.http.aclose()


class TaskGateRuntime:
    """Run on a single asyncio event loop; every admitted task must be finished."""

    def __init__(self, budget: int, record: Callable[[GateDecision], None]):
        self.gate = TaskGate(budget)
        self.record = record
        self._waiters: dict[str, asyncio.Future[None]] = {}

    def _apply(self, decisions: list[GateDecision]) -> None:
        for decision in decisions:
            try:
                self.record(decision)
            except Exception as error:
                raise GateRecordingError(f"could not record gate decision for {decision.task_id}") from error
            if decision.event == "admitted":
                self._waiters[decision.task_id].set_result(None)

    def submit(self, task_id: str, estimate: int) -> None:
        if task_id in self._waiters:
            raise ValueError(f"task already in gate: {task_id}")
        future = asyncio.get_running_loop().create_future()
        self._waiters[task_id] = future
        try:
            self._apply(self.gate.submit(task_id, estimate))
        except Exception:
            self._waiters.pop(task_id)
            raise

    async def wait(self, task_id: str) -> None:
        try:
            await asyncio.shield(self._waiters[task_id])
        except asyncio.CancelledError:
            if task_id in self.gate.active or any(tid == task_id for tid, _ in self.gate.waiting):
                self._apply(self.gate.finish(task_id, "cancelled"))
            self._waiters.pop(task_id)
            raise

    def update(self, task_id: str, estimate: int) -> None:
        self._apply(self.gate.update(task_id, estimate))

    def finish(self, task_id: str, status: str) -> None:
        self._apply(self.gate.finish(task_id, status))
        del self._waiters[task_id]
