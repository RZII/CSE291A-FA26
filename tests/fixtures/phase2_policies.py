"""TEST FIXTURE. Minimal A/B adapters for contract and wiring checks."""
from agent.phase2_api import AdmissionDecision


class OneAtATimeGate:
    def __init__(self, working_set_budget):
        self.working_set_budget = working_set_budget
        self.active = set()

    def try_admit(self, offer, now_s):
        allowed = not self.active
        if allowed:
            self.active.add(offer.task_id)
        return AdmissionDecision(allowed, 1, "fixture_start" if allowed else "fixture_wait", len(self.active))

    def observe(self, event):
        return {"total_working_set_tokens": len(self.active)}

    def release(self, offer, now_s):
        self.active.remove(offer.task_id)
        return {"total_working_set_tokens": len(self.active)}


class IncreaseAfterFirstRequest:
    def __init__(self, initial_k, min_k, max_k, **options):
        self.max_k = max_k

    def on_request_end(self, feedback):
        k = feedback["k_current"]
        if k < self.max_k:
            return {"k_current": self.max_k, "reason": "fixture_increase",
                    "feedback_window_valid": feedback.get("cache_n") is not None}
        return {"k_current": k, "reason": None, "feedback_window_valid": None}
