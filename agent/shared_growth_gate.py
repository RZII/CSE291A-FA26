"""Share one predicted growth reserve across tasks under serial model service.

This gate is intended for the K=1 diagnostic. The logical admission total is
the sum of current task prefixes (or initial input estimates) plus the largest
remaining growth estimate. ``working_set_tokens`` remains the individual
task's prefix plus growth; summing that field does not give the shared total.
These are software estimates, not resident KV measurements or hard guarantees.
"""

from dataclasses import dataclass

from agent.growth import GrowthEstimator
from agent.phase2_api import AdmissionDecision


def _tokens(value):
    return type(value) is int and value >= 0


@dataclass
class _Reservation:
    task_type: str
    prefix: int
    growth: int
    prefix_source: str = "initial_estimate"
    prepared_id: str | None = None
    prepared_step: int | None = None
    output_limit: int | None = None
    last_end_id: str | None = None


class SharedGrowthGate:
    """Keep all prefixes, sharing one future-growth reserve until task release."""

    def __init__(self, working_set_budget: int, growth_table_path: str):
        if type(working_set_budget) is not int or working_set_budget < 1:
            raise ValueError("working_set_budget must be a positive integer")
        self.budget = working_set_budget
        self.growth = GrowthEstimator.load(growth_table_path)
        self._active: dict[str, _Reservation] = {}

    @property
    def total_prefix_tokens(self):
        return sum(row.prefix for row in self._active.values())

    @property
    def shared_growth_tokens(self):
        return max((row.growth for row in self._active.values()), default=0)

    @property
    def total(self):
        return self.total_prefix_tokens + self.shared_growth_tokens

    def try_admit(self, offer, now_s: float) -> AdmissionDecision:
        if offer.task_id in self._active:
            raise ValueError(f"task already admitted: {offer.task_id}")
        estimate = self.growth.lookup(offer.task_type, step=1)
        prefix, growth = estimate["initial_tokens"], estimate["growth_tokens"]
        individual = prefix + growth
        total = self.total_prefix_tokens + prefix + max(self.shared_growth_tokens, growth)
        if not self._active and individual > self.budget:
            reason = "oversize_single"
        elif self.total <= self.budget and total <= self.budget:
            reason = "within_budget"
        else:
            return AdmissionDecision(False, individual, "budget", self.total)
        self._active[offer.task_id] = _Reservation(offer.task_type, prefix, growth)
        return AdmissionDecision(True, individual, reason, self.total)

    def observe(self, event: dict) -> dict:
        task_id = event["task_id"]
        if task_id not in self._active:
            raise KeyError(f"observation for inactive task: {task_id}")
        row = self._active[task_id]
        if event.get("task_type") != row.task_type:
            raise ValueError(f"task type mismatch for {task_id}")
        kind = event["event"]
        if kind == "request_prepared":
            return self._prepared(task_id, row, event)
        if kind == "request_end":
            return self._ended(task_id, row, event)
        if kind in {"request_error", "request_cancelled", "request_prepare_cancelled"}:
            row.prepared_id = row.prepared_step = row.output_limit = None
            return self._state(task_id, f"{kind}:reservation_retained")
        # Tool waiting never lends or restores the growth reserve.
        return self._state(task_id, "unchanged")

    def _prepared(self, task_id, row, event):
        step = event.get("step")
        if type(step) is not int or step < 1:
            raise ValueError(f"invalid request step for {task_id}")
        count = event.get("input_tokens")
        if _tokens(count):
            estimate = self.growth.lookup(row.task_type, step, current_context_tokens=count)
            row.prefix, row.growth = count, estimate["growth_tokens"]
            row.prefix_source = "measured_input"
            reason = f"request_prepared:{estimate['growth_source']}"
        else:
            estimate = self.growth.lookup(row.task_type, step)
            row.prefix = max(row.prefix, estimate["initial_tokens"])
            row.growth = max(row.growth, estimate["growth_tokens"])
            row.prefix_source = "conservative_input_estimate"
            reason = "request_prepared:input_count_unavailable" if count is None else "request_prepared:input_count_invalid"
        request_id = event.get("request_id")
        row.prepared_id = request_id if isinstance(request_id, str) and request_id else None
        row.prepared_step = step
        row.output_limit = event.get("output_token_limit") if _tokens(event.get("output_token_limit")) else None
        if row.prepared_id is None:
            reason += ":request_id_unavailable"
        return self._state(task_id, reason)

    def _ended(self, task_id, row, event):
        request_id = event.get("request_id")
        if isinstance(request_id, str) and request_id and request_id == row.last_end_id:
            return self._state(task_id, "request_end:duplicate_ignored")
        step = event.get("step")
        step_mismatch = step is not None and (type(step) is not int or step != row.prepared_step)
        if (not isinstance(request_id, str) or not request_id or request_id != row.prepared_id
                or step_mismatch):
            # Do not attach another request's output to this prefix. Preserve
            # the active pair so a later correctly paired terminal can finish.
            row.growth = max(row.growth, self.growth.table["fallback_growth_tokens"])
            return self._state(task_id, "request_end:request_pair_unavailable")
        decoded = event.get("predicted_n")
        if not _tokens(decoded) and isinstance(event.get("timings"), dict):
            decoded = event["timings"].get("predicted_n")
        if _tokens(decoded):
            row.prefix += decoded
            row.growth = max(0, row.growth - decoded)
            row.prefix_source = ("measured_input_plus_decoded" if row.prefix_source == "measured_input"
                                 else "input_estimate_plus_decoded")
            reason = "request_end:decoded_transferred"
            if row.output_limit is not None and decoded > row.output_limit:
                reason += ":decode_exceeds_output_limit"
        else:
            reserve = row.output_limit if row.output_limit is not None else self.growth.table["fallback_growth_tokens"]
            row.growth = max(row.growth, reserve)
            reason = "request_end:decode_count_unavailable" if decoded is None else "request_end:decode_count_invalid"
        row.last_end_id = request_id
        row.prepared_id = row.prepared_step = row.output_limit = None
        return self._state(task_id, reason)

    def release(self, offer, now_s: float) -> dict:
        if offer.task_id not in self._active:
            raise KeyError(f"task not admitted: {offer.task_id}")
        if offer.task_type != self._active[offer.task_id].task_type:
            raise ValueError(f"task type mismatch for {offer.task_id}")
        del self._active[offer.task_id]
        return self._state(offer.task_id, "task_terminal")

    def _state(self, task_id, reason):
        row = self._active.get(task_id)
        prefix, growth = (row.prefix, row.growth) if row else (0, 0)
        return {
            "working_set_tokens": prefix + growth,
            "total_working_set_tokens": self.total,
            "prefix_tokens": prefix,
            "remaining_growth_tokens": growth,
            "total_prefix_tokens": self.total_prefix_tokens,
            "shared_growth_tokens": self.shared_growth_tokens,
            "shared_active_tasks": len(self._active),
            "prefix_source": row.prefix_source if row else "released",
            "reason": reason,
        }
