"""Task-level working-set admission for the Phase 2 open-loop runner."""

from agent.growth import GrowthEstimator
from agent.phase2_api import AdmissionDecision


class WorkingSetGate:
    """Reserve estimates for started tasks until the runner releases them."""

    def __init__(self, working_set_budget: int, growth_table_path: str):
        if type(working_set_budget) is not int or working_set_budget < 1:
            raise ValueError("working_set_budget must be a positive integer")
        self.budget = working_set_budget
        self.growth = GrowthEstimator.load(growth_table_path)
        self._active: dict[str, tuple[str, int]] = {}

    @property
    def total(self) -> int:
        return sum(estimate for _, estimate in self._active.values())

    def try_admit(self, offer, now_s: float) -> AdmissionDecision:
        if offer.task_id in self._active:
            raise ValueError(f"task already admitted: {offer.task_id}")
        estimate = self.growth.lookup(offer.task_type, step=1)
        tokens = estimate["estimated_working_set_tokens"]
        total = self.total
        if not self._active and tokens > self.budget:
            reason = "oversize_single"
        elif total <= self.budget and total + tokens <= self.budget:
            reason = "within_budget"
        else:
            return AdmissionDecision(False, tokens, "budget", total)
        self._active[offer.task_id] = (offer.task_type, tokens)
        return AdmissionDecision(True, tokens, reason, self.total)

    def observe(self, event: dict) -> dict:
        task_id = event["task_id"]
        if task_id not in self._active:
            raise KeyError(f"observation for inactive task: {task_id}")
        task_type, previous = self._active[task_id]
        if event.get("task_type") != task_type:
            raise ValueError(f"task type mismatch for {task_id}")
        if event["event"] != "request_prepared":
            return self._state(task_id, "unchanged")

        step = event.get("step")
        if type(step) is not int or step < 1:
            raise ValueError(f"invalid request step for {task_id}")
        count = event.get("input_tokens")
        if count is None:
            estimate = self.growth.lookup(task_type, step=step)
            tokens = max(previous, estimate["estimated_working_set_tokens"])
            reason = "input_count_unavailable"
        else:
            estimate = self.growth.lookup(task_type, step=step, current_context_tokens=count)
            tokens = estimate["estimated_working_set_tokens"]
            reason = f"request_prepared:{estimate['growth_source']}"
        self._active[task_id] = (task_type, tokens)
        return self._state(task_id, reason)

    def release(self, offer, now_s: float) -> dict:
        if offer.task_id not in self._active:
            raise KeyError(f"task not admitted: {offer.task_id}")
        task_type, _ = self._active[offer.task_id]
        if offer.task_type != task_type:
            raise ValueError(f"task type mismatch for {offer.task_id}")
        del self._active[offer.task_id]
        return {
            "working_set_tokens": 0,
            "total_working_set_tokens": self.total,
            "reason": "task_terminal",
        }

    def _state(self, task_id: str, reason: str) -> dict:
        return {
            "working_set_tokens": self._active[task_id][1],
            "total_working_set_tokens": self.total,
            "reason": reason,
        }
