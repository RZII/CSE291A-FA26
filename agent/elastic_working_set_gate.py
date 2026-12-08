"""Reserve the observed prefix while a completed model step waits on a tool."""

from agent.working_set_gate import WorkingSetGate


class ElasticWorkingSetGate(WorkingSetGate):
    """Discount only predicted future growth, and only during tool execution."""

    def __init__(self, working_set_budget: int, growth_table_path: str, restore_credit_tokens: int | None = None):
        super().__init__(working_set_budget, growth_table_path)
        if restore_credit_tokens is not None and (
                type(restore_credit_tokens) is not int or not 0 <= restore_credit_tokens <= self.budget):
            raise ValueError("restore credit must be a nonnegative integer within the working-set budget")
        self.restore_credit_tokens = restore_credit_tokens
        self._prepared: dict[str, tuple[str, int]] = {}
        self._retained: dict[str, int] = {}
        self._before_tool: dict[str, int] = {}

    def observe(self, event: dict) -> dict:
        task_id = event["task_id"]
        task_type, previous = self._active[task_id]
        if event.get("task_type") != task_type:
            raise ValueError(f"task type mismatch for {task_id}")
        kind = event["event"]

        if kind == "request_prepared":
            self._restore(task_id, task_type)
            result = super().observe(event)
            self._discard_request(task_id)
            request_id, tokens = event.get("request_id"), event.get("input_tokens")
            if isinstance(request_id, str) and type(tokens) is int:
                self._prepared[task_id] = (request_id, tokens)
            return result
        if kind == "request_end":
            prepared = self._prepared.pop(task_id, None)
            decoded = event.get("predicted_n")
            if (prepared is not None and event.get("request_id") == prepared[0]
                    and type(decoded) is int and decoded >= 0):
                self._retained[task_id] = prepared[1] + decoded
        elif kind in {"request_error", "request_cancelled", "request_prepare_cancelled"}:
            self._discard_request(task_id)
        elif kind == "tool_start":
            retained = self._retained.get(task_id)
            if self.restore_credit_tokens is not None and retained is not None:
                if task_id in self._before_tool:
                    return self._state(task_id, "unchanged")
                outstanding = sum(full - self._active[parked][1] for parked, full in self._before_tool.items())
                remaining = self.restore_credit_tokens - outstanding
                retained = max(retained, previous - remaining)
            if retained is not None and 0 < retained < previous:
                self._before_tool[task_id] = previous
                self._active[task_id] = (task_type, retained)
                return self._state(task_id, "tool_wait:retained_context")
        elif kind in {"tool_end", "tool_cancelled"} and self._restore(task_id, task_type):
            return self._state(task_id, "tool_wait:restore_estimate")
        return self._state(task_id, "unchanged")

    def release(self, offer, now_s: float) -> dict:
        state = super().release(offer, now_s)
        self._discard_request(offer.task_id)
        self._before_tool.pop(offer.task_id, None)
        return state

    def _discard_request(self, task_id: str):
        self._prepared.pop(task_id, None)
        self._retained.pop(task_id, None)

    def _restore(self, task_id: str, task_type: str) -> bool:
        full = self._before_tool.pop(task_id, None)
        if full is None:
            return False
        self._active[task_id] = (task_type, full)
        return True
