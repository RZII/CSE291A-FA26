"""Production request-concurrency feedback for AgentGate.

The scheduler calls this component under its admission lock. Parsed overflow
signals apply immediately, while terminal callbacks follow reservation release.
Decisions affect subsequent admissions only. Token counts
describe software estimates and runtime observations, never allocator free space.
"""

from math import isfinite


def _integer(value, *, minimum=0):
    return type(value) is int and value >= minimum


class AdaptiveKController:
    """A bounded, windowed controller implementing the Phase 2 Part B rules.

    A continuation is step > 1 with input >= ``long_context_tokens``. Runtime
    cache/prompt counts determine reuse, weighted by their token denominator.
    Missing or malformed long-continuation telemetry disables reuse decisions
    for that window; it never becomes a zero or the short-workload fallback.
    """

    def __init__(
        self, initial_k=2, min_k=1, max_k=4, reuse_low=0.40,
        reuse_high=0.70, window_requests=20, min_long_samples=5,
        long_context_tokens=8192, consecutive_windows=2,
    ):
        for name, value in {
            "initial_k": initial_k, "min_k": min_k, "max_k": max_k,
            "window_requests": window_requests, "min_long_samples": min_long_samples,
            "long_context_tokens": long_context_tokens,
            "consecutive_windows": consecutive_windows,
        }.items():
            if not _integer(value, minimum=1):
                raise ValueError(f"{name} must be a positive integer")
        if not min_k <= initial_k <= max_k:
            raise ValueError("initial_k must be in [min_k, max_k]")
        if min_long_samples > window_requests:
            raise ValueError("min_long_samples cannot exceed window_requests")
        for name, value in (("reuse_low", reuse_low), ("reuse_high", reuse_high)):
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError(f"{name} must be a finite number")
        if not 0 <= reuse_low < reuse_high <= 1:
            raise ValueError("thresholds must satisfy 0 <= reuse_low < reuse_high <= 1")
        self.config = {
            "initial_k": initial_k, "min_k": min_k, "max_k": max_k,
            "reuse_low": reuse_low, "reuse_high": reuse_high,
            "window_requests": window_requests, "min_long_samples": min_long_samples,
            "long_context_tokens": long_context_tokens,
            "consecutive_windows": consecutive_windows,
        }
        self.k_current = initial_k
        self.low_streak = self.increase_streak = 0
        self.increase_mode = None
        self.window_index = 1
        self._signalled_overflows = set()
        self._new_window()

    def _new_window(self):
        self.count = self.long_candidates = self.valid_long_samples = 0
        self.missing_long_samples = self.unknown_continuations = 0
        self.cache_tokens = self.prompt_tokens = self.overflows = 0
        self.failed_requests = 0
        self.overflow_terminal_seen = False

    def _reset_streaks(self):
        self.low_streak = self.increase_streak = 0
        self.increase_mode = None

    def _observe_overflow(self):
        self.overflows += 1
        self._reset_streaks()
        if self.k_current > self.config["min_k"]:
            self.k_current -= 1
            return "decrease_context_overflow"
        return "hold_context_overflow_min_k"

    def _budget_check(self, feedback):
        waiting = feedback.get("requests_waiting")
        if not _integer(waiting):
            return False, "backlog_unknown"
        if waiting == 0:
            return False, "no_backlog"
        active = feedback.get("active_tokens")
        head = feedback.get("queued_head_reservation_tokens")
        budget = feedback.get("request_budget_tokens")
        if not all(_integer(value) for value in (active, head, budget)):
            return False, "budget_unknown"
        if active + head > budget:
            return False, "budget_insufficient"
        return True, "budget_fits"

    def _sample(self, feedback):
        step = feedback.get("step_id")
        if not _integer(step, minimum=1):
            self.unknown_continuations += 1
            return
        if step == 1:
            return
        cache, prompt = feedback.get("cache_n"), feedback.get("prompt_n")
        counters_valid = _integer(cache) and _integer(prompt) and cache + prompt > 0
        measured_input = cache + prompt if counters_valid else None
        estimated_input = feedback.get("policy_prompt_tokens")
        known_lengths = [value for value in (estimated_input, measured_input) if _integer(value)]
        if not known_lengths:
            self.unknown_continuations += 1
            return
        if max(known_lengths) < self.config["long_context_tokens"]:
            return
        self.long_candidates += 1
        if not counters_valid:
            self.missing_long_samples += 1
            return
        self.valid_long_samples += 1
        self.cache_tokens += cache
        self.prompt_tokens += prompt

    def _evidence(self, feedback, *, closed, counted, excluded_reason=None):
        available = self.missing_long_samples == 0 and self.unknown_continuations == 0
        valid = available and self.valid_long_samples >= self.config["min_long_samples"]
        denominator = self.cache_tokens + self.prompt_tokens
        ratio = self.cache_tokens / denominator if valid and denominator else None
        _, budget_reason = self._budget_check(feedback)
        return {
            "index": self.window_index, "closed": closed, "counted": counted,
            "excluded_reason": excluded_reason, "terminal_requests": self.count,
            "long_candidates": self.long_candidates,
            "valid_long_samples": self.valid_long_samples,
            "missing_long_samples": self.missing_long_samples,
            "unknown_continuations": self.unknown_continuations,
            "telemetry_available": available,
            "reuse_metric_valid": valid,
            "reuse_ratio": ratio, "cache_tokens": self.cache_tokens,
            "prompt_tokens": self.prompt_tokens,
            "context_overflows": self.overflows,
            "overflow_terminal_seen": self.overflow_terminal_seen,
            "pending_overflow_signals": len(self._signalled_overflows),
            "failed_requests": self.failed_requests,
            "low_streak": self.low_streak, "increase_streak": self.increase_streak,
            "increase_mode": self.increase_mode, "budget_check": budget_reason,
            "requests_waiting": feedback.get("requests_waiting"),
            "active_tokens": feedback.get("active_tokens"),
            "queued_head_reservation_tokens": feedback.get("queued_head_reservation_tokens"),
            "request_budget_tokens": feedback.get("request_budget_tokens"),
            "config": dict(self.config),
        }

    def _decision(self, feedback, reason, *, closed=False, counted=True, excluded_reason=None):
        evidence = self._evidence(feedback, closed=closed, counted=counted, excluded_reason=excluded_reason)
        return {
            "k_current": self.k_current, "reason": reason,
            "feedback_window_valid": evidence["reuse_metric_valid"] if closed else None,
            "feedback_window": evidence,
        }

    def _finish_window(self, feedback):
        evidence = self._evidence(feedback, closed=True, counted=True)
        if self.overflows or self.overflow_terminal_seen:
            self._reset_streaks()
            return "hold_window_overflow"
        if not evidence["telemetry_available"]:
            self._reset_streaks()
            return "hold_telemetry_unavailable"
        ratio = evidence["reuse_ratio"]
        if evidence["reuse_metric_valid"] and ratio < self.config["reuse_low"]:
            self.low_streak += 1
            self.increase_streak = 0
            self.increase_mode = None
            if self.low_streak < self.config["consecutive_windows"]:
                return "hold_low_reuse_streak"
            self._reset_streaks()
            if self.k_current == self.config["min_k"]:
                return "hold_min_k"
            self.k_current -= 1
            return "decrease_low_reuse"
        self.low_streak = 0
        if evidence["reuse_metric_valid"] and ratio < self.config["reuse_high"]:
            self.increase_streak = 0
            self.increase_mode = None
            return "hold_reuse_between_thresholds"
        if self.failed_requests:
            # Missing/failed transport must not look like a healthy short-only
            # workload. Keep the terminal denominator, but require clean windows
            # before increasing concurrency again.
            self.increase_streak = 0
            self.increase_mode = None
            return "hold_request_failures"
        mode = "high_reuse" if evidence["reuse_metric_valid"] else "insufficient_long_samples"
        self.increase_streak = self.increase_streak + 1 if self.increase_mode == mode else 1
        self.increase_mode = mode
        self.increase_streak = min(self.increase_streak, self.config["consecutive_windows"])
        if self.increase_streak < self.config["consecutive_windows"]:
            return f"hold_{mode}_streak"
        allowed, budget_reason = self._budget_check(feedback)
        if not allowed:
            return f"hold_{budget_reason}"
        self._reset_streaks()
        if self.k_current == self.config["max_k"]:
            return "hold_max_k"
        self.k_current += 1
        return f"increase_{mode}"

    def _validate_feedback(self, feedback):
        if not isinstance(feedback, dict):
            raise ValueError("feedback must be an object")
        k = feedback.get("k_current")
        if not _integer(k, minimum=1) or not self.config["min_k"] <= k <= self.config["max_k"]:
            raise ValueError("feedback k_current must be in the configured range")
        if k != self.k_current:
            raise ValueError("feedback k_current differs from the previous controller decision")
        for key in ("dispatched", "cancelled", "model_cancelled", "context_overflow",
                    "overflow_already_reported"):
            if feedback.get(key) is not None and type(feedback[key]) is not bool:
                raise ValueError(f"feedback {key} must be boolean or null")
        if feedback.get("overflow_already_reported") is True and feedback.get("context_overflow") is not True:
            raise ValueError("overflow_already_reported requires context_overflow=true")

    def on_context_overflow(self, feedback):
        """Apply one parsed model-overflow signal before its stream terminates.

        The scheduler delivers this signal at most once per dispatched request,
        without releasing its reservation or counting a terminal request. Its
        later terminal callback sets ``overflow_already_reported=true``. A
        concurrent client cancellation does not erase an observed model error.
        """
        self._validate_feedback(feedback)
        if feedback.get("dispatched") is not True or feedback.get("context_overflow") is not True:
            raise ValueError("overflow signal requires dispatched=true and context_overflow=true")
        if feedback.get("overflow_already_reported") is True:
            raise ValueError("overflow signal was already reported")
        request_id = feedback.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("overflow signal requires a request_id")
        if request_id in self._signalled_overflows:
            raise ValueError("overflow signal was already reported for request_id")
        if len(self._signalled_overflows) >= self.config["max_k"]:
            raise ValueError("pending overflow signals exceed maximum in-flight requests")
        self._signalled_overflows.add(request_id)
        reason = self._observe_overflow()
        return self._decision(feedback, reason, counted=False, excluded_reason="overflow_signal")

    def on_request_end(self, feedback):
        """Consume one terminal callback and return a serializable decision.

        ``dispatched`` and ``cancelled`` are preferred explicit signals.
        The legacy contract fallback excludes recognizable queue/cancel errors.
        All dispatched errors, including transport failures, count as terminals.
        Failed windows cannot increase K. A parsed overflow still takes effect
        when a dispatched request was concurrently cancelled, without counting
        that cancellation toward the terminal-window length. A previously
        delivered early overflow signal is never applied or counted twice.
        """
        self._validate_feedback(feedback)
        error = str(feedback.get("error") or "").lower()
        cancelled = (feedback.get("cancelled") is True or feedback.get("model_cancelled") is True
                     or feedback.get("status") == 499
                     or "client_cancelled" in error or "client_canceled" in error)
        dispatched = feedback.get("dispatched")
        if dispatched is None:
            queue_error = any(marker in error for marker in ("queue_expired", "queue_full", "connection_limit"))
            dispatched = not queue_error and feedback.get("status") is not None
        overflow = feedback.get("context_overflow") is True
        already_reported = feedback.get("overflow_already_reported") is True
        request_id = feedback.get("request_id")
        if already_reported:
            if not isinstance(request_id, str) or request_id not in self._signalled_overflows:
                raise ValueError("overflow_already_reported requires a matching prior request_id signal")
            if not dispatched:
                raise ValueError("a previously signalled overflow must be dispatched")
            self._signalled_overflows.remove(request_id)
        elif isinstance(request_id, str) and request_id in self._signalled_overflows:
            raise ValueError("terminal for a signalled request requires overflow_already_reported=true")
        if dispatched and overflow:
            # A stream can terminate in a later window than its early signal.
            # Mark that terminal window unsafe without counting the same parsed
            # overflow twice or reducing K for it a second time.
            self.overflow_terminal_seen = True
            self._reset_streaks()
        if not dispatched or cancelled:
            excluded = "cancelled" if cancelled else "not_dispatched"
            reason = (self._observe_overflow() if dispatched and overflow and not already_reported
                      else f"ignored_{excluded}")
            return self._decision(feedback, reason, counted=False, excluded_reason=excluded)
        self.count += 1
        if feedback.get("error") or not (_integer(feedback.get("status")) and 200 <= feedback["status"] < 300):
            self.failed_requests += 1
        self._sample(feedback)
        if overflow and not already_reported:
            reason = self._observe_overflow()
        elif overflow:
            reason = "hold_context_overflow_already_reported"
        else:
            reason = "collecting_window"
        closed = self.count == self.config["window_requests"]
        if closed:
            window_reason = self._finish_window(feedback)
            if not overflow:
                reason = window_reason
        decision = self._decision(feedback, reason, closed=closed)
        if closed:
            self.window_index += 1
            self._new_window()
        return decision
