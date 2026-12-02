"""FIFO admission for estimates of unfinished tasks' working sets.

The gate is a synchronous state machine. Its caller owns task execution and must
serialize calls, start admitted tasks, and report every terminal state.
"""

from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class GateDecision:
    event: str
    task_id: str
    estimate: int
    active_total: int
    budget: int
    reason: str


class TaskGate:
    def __init__(self, budget: int):
        self._validate_tokens(budget, "budget", positive=True)
        self.budget = budget
        self._active: dict[str, int] = {}
        self._waiting: deque[tuple[str, int]] = deque()

    @staticmethod
    def _validate_tokens(value: int, name: str, *, positive: bool = False) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < int(positive):
            raise ValueError(f"{name} must be a {'positive' if positive else 'non-negative'} integer")

    @property
    def active_total(self) -> int:
        return sum(self._active.values())

    @property
    def active(self) -> dict[str, int]:
        return self._active.copy()

    @property
    def waiting(self) -> tuple[tuple[str, int], ...]:
        return tuple(self._waiting)

    def submit(self, task_id: str, estimate: int) -> list[GateDecision]:
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id must be a non-empty string")
        self._validate_tokens(estimate, "estimate")
        if task_id in self._active or any(tid == task_id for tid, _ in self._waiting):
            raise ValueError(f"task already in gate: {task_id}")
        self._waiting.append((task_id, estimate))
        decisions = [self._decision("queued", task_id, estimate, "arrival")]
        decisions.extend(self._admit_waiting())
        if self._waiting and self._waiting[0][0] != task_id:
            decisions.append(self._decision("waiting", task_id, estimate, "fifo"))
        return decisions

    def update(self, task_id: str, estimate: int) -> list[GateDecision]:
        self._validate_tokens(estimate, "estimate")
        if task_id not in self._active:
            raise KeyError(f"task is not active: {task_id}")
        self._active[task_id] = estimate
        decisions = [self._decision("updated", task_id, estimate, "estimate_changed")]
        decisions.extend(self._admit_waiting())
        return decisions

    def finish(self, task_id: str, status: str) -> list[GateDecision]:
        if status not in {"completed", "failed", "cancelled", "timeout"}:
            raise ValueError("status must be completed, failed, cancelled or timeout")
        if task_id in self._active:
            estimate = self._active.pop(task_id)
        else:
            for entry in self._waiting:
                if entry[0] == task_id:
                    if status not in {"cancelled", "timeout"}:
                        raise ValueError("a waiting task can only be cancelled or timed out")
                    self._waiting.remove(entry)
                    estimate = entry[1]
                    break
            else:
                raise KeyError(f"task is not in gate: {task_id}")
        decisions = [self._decision("finished", task_id, estimate, status)]
        decisions.extend(self._admit_waiting())
        return decisions

    def _decision(self, event: str, task_id: str, estimate: int, reason: str) -> GateDecision:
        return GateDecision(event, task_id, estimate, self.active_total, self.budget, reason)

    def _admit_waiting(self) -> list[GateDecision]:
        decisions = []
        while self._waiting:
            task_id, estimate = self._waiting[0]
            if not self._active and estimate > self.budget:
                reason = "oversize_single"
            elif self.active_total <= self.budget and self.active_total + estimate <= self.budget:
                reason = "within_budget"
            else:
                decisions.append(self._decision("waiting", task_id, estimate, "budget"))
                break
            self._waiting.popleft()
            self._active[task_id] = estimate
            decisions.append(self._decision("admitted", task_id, estimate, reason))
        return decisions
