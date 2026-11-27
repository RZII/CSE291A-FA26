"""Task admission interface shared by the replay and team adapters."""

from dataclasses import asdict, dataclass
from typing import Protocol

from agent.arrival_trace import TaskOffer


def check_estimates(values: dict):
    for name in ("working_set_tokens", "total_working_set_tokens"):
        value = values.get(name)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"gate {name} must be a nonnegative integer or null")
    if values.get("reason") is not None and not isinstance(values["reason"], str):
        raise ValueError("gate reason must be text or null")


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    working_set_tokens: int | None = None
    reason: str | None = None
    total_working_set_tokens: int | None = None

    def __post_init__(self):
        check_estimates(asdict(self))
        if type(self.allowed) is not bool:
            raise ValueError("gate admission decision must contain a boolean allowed")


class TaskGate(Protocol):
    """Synchronous hooks on one event loop; allowed decisions reserve immediately."""

    def try_admit(self, offer: TaskOffer, now_s: float) -> AdmissionDecision: ...

    def release(self, offer: TaskOffer, now_s: float) -> dict | None: ...

    def observe(self, event: dict) -> dict | None: ...
