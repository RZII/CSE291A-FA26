"""Rule-level tests using synthetic feedback, never performance evidence."""

import json
import math

import pytest

from agent.adaptive_k import AdaptiveKController


def controller(**options):
    return AdaptiveKController(window_requests=2, min_long_samples=2,
                               long_context_tokens=100, **options)


def feedback(policy, **overrides):
    values = {
        "request_id": "request",
        "k_current": policy.k_current, "status": 200, "error": None,
        "dispatched": True, "cancelled": False,
        "context_overflow": False, "step_id": 2,
        "policy_prompt_tokens": 100, "cache_n": 80, "prompt_n": 20,
        "requests_waiting": 1, "active_requests": 0, "active_tokens": 0,
        "request_budget_tokens": 1000, "queued_head_reservation_tokens": 100,
    }
    return values | overrides


def send(policy, **overrides):
    return policy.on_request_end(feedback(policy, **overrides))


def window(policy, **overrides):
    decisions = [send(policy, **overrides) for _ in range(policy.config["window_requests"])]
    assert decisions[-1]["feedback_window"]["closed"]
    return decisions[-1]


@pytest.mark.parametrize("options", [
    {"initial_k": 0}, {"initial_k": True}, {"initial_k": 5},
    {"min_k": 3}, {"max_k": 1}, {"min_k": 1.0},
    {"window_requests": 0}, {"window_requests": True},
    {"min_long_samples": 21}, {"min_long_samples": 0},
    {"long_context_tokens": -1}, {"consecutive_windows": 0},
    {"reuse_low": math.nan}, {"reuse_high": math.inf},
    {"reuse_low": True}, {"reuse_low": -0.1}, {"reuse_high": 1.1},
    {"reuse_low": 0.7, "reuse_high": 0.7},
])
def test_rejects_malformed_configuration(options):
    with pytest.raises(ValueError):
        AdaptiveKController(**options)


def test_defaults_match_phase2_proposal_and_evidence_is_serializable():
    policy = AdaptiveKController()
    decision = send(policy)
    assert policy.config == {
        "initial_k": 2, "min_k": 1, "max_k": 4,
        "reuse_low": 0.4, "reuse_high": 0.7,
        "window_requests": 20, "min_long_samples": 5,
        "long_context_tokens": 8192, "consecutive_windows": 2,
    }
    assert decision["feedback_window_valid"] is None
    assert decision["feedback_window"]["terminal_requests"] == 1
    json.dumps(decision, allow_nan=False)


def test_two_low_windows_lower_once_without_interrupting_inflight_requests():
    policy = controller(initial_k=4)
    first = window(policy, cache_n=20, prompt_n=80)
    assert first["k_current"] == 4
    assert first["feedback_window"]["low_streak"] == 1
    second = window(policy, cache_n=20, prompt_n=80, active_requests=4)
    assert second["k_current"] == 3
    assert second["reason"] == "decrease_low_reuse"
    assert second["feedback_window_valid"] is True
    assert second["feedback_window"]["reuse_ratio"] == 0.2
    assert second["feedback_window"]["low_streak"] == 0


def test_weighting_uses_tokens_not_mean_request_ratios():
    policy = controller()
    send(policy, cache_n=0, prompt_n=100)
    result = send(policy, cache_n=900, prompt_n=0, policy_prompt_tokens=900)
    assert result["feedback_window"]["reuse_ratio"] == 0.9
    assert result["reason"] == "hold_high_reuse_streak"
    window(policy)
    assert policy.k_current == 3


def test_threshold_equality_and_neutral_window_reset_streaks():
    policy = controller()
    assert window(policy, cache_n=40, prompt_n=60)["reason"] == "hold_reuse_between_thresholds"
    assert window(policy, cache_n=70, prompt_n=30)["reason"] == "hold_high_reuse_streak"
    assert window(policy, cache_n=50, prompt_n=50)["reason"] == "hold_reuse_between_thresholds"
    assert window(policy, cache_n=70, prompt_n=30)["reason"] == "hold_high_reuse_streak"
    assert policy.k_current == 2
    assert window(policy, cache_n=70, prompt_n=30)["reason"] == "increase_high_reuse"


def test_overflow_is_immediate_resets_streaks_and_not_double_counted_at_boundary():
    policy = controller(initial_k=4)
    window(policy, cache_n=0, prompt_n=100)
    send(policy, cache_n=0, prompt_n=100)
    result = send(policy, context_overflow=True, cache_n=None, prompt_n=None,
                  error="backend_http_error", status=200)
    assert result["k_current"] == 3
    assert result["reason"] == "decrease_context_overflow"
    assert result["feedback_window"]["context_overflows"] == 1
    assert result["feedback_window"]["low_streak"] == 0
    assert window(policy, cache_n=0, prompt_n=100)["k_current"] == 3


def test_earlier_overflow_disables_later_window_lowering_and_recovery_needs_two_windows():
    policy = controller(initial_k=4)
    assert send(policy, context_overflow=True)["k_current"] == 3
    result = send(policy, cache_n=0, prompt_n=100)
    assert result["reason"] == "hold_window_overflow"
    assert result["k_current"] == 3
    assert window(policy)["k_current"] == 3
    assert window(policy)["k_current"] == 4


@pytest.mark.parametrize("missing", [
    {"cache_n": None}, {"prompt_n": None}, {"cache_n": -1},
    {"cache_n": True}, {"cache_n": 1.2}, {"cache_n": float("nan")},
    {"cache_n": 0, "prompt_n": 0},
])
def test_unavailable_long_telemetry_is_not_zero_or_sparse_fallback(missing):
    policy = controller()
    for _ in range(3):
        result = window(policy, **missing)
        assert result["reason"] == "hold_telemetry_unavailable"
        assert result["feedback_window_valid"] is False
        assert result["feedback_window"]["reuse_ratio"] is None
        assert result["feedback_window"]["missing_long_samples"] == 2
    assert policy.k_current == 2


def test_zero_reuse_is_valid_and_missing_window_breaks_low_streak():
    policy = controller()
    assert window(policy, cache_n=0, prompt_n=100)["feedback_window_valid"] is True
    assert window(policy, cache_n=None)["reason"] == "hold_telemetry_unavailable"
    assert window(policy, cache_n=0, prompt_n=100)["k_current"] == 2
    assert window(policy, cache_n=0, prompt_n=100)["k_current"] == 1


def test_short_workload_can_increase_and_insufficient_long_samples_do_not_lower():
    policy = controller(initial_k=1)
    assert window(policy, step_id=1)["feedback_window_valid"] is False
    result = window(policy, step_id=1)
    assert result["k_current"] == 2
    assert result["reason"] == "increase_insufficient_long_samples"
    # One valid long sample is below the minimum. Its low ratio is unreliable.
    send(policy, step_id=1)
    result = send(policy, cache_n=0, prompt_n=100)
    assert result["feedback_window"]["valid_long_samples"] == 1
    assert result["feedback_window"]["reuse_ratio"] is None
    send(policy, step_id=1)
    assert send(policy, cache_n=0, prompt_n=100)["k_current"] == 3


def test_initial_long_prompts_are_not_continuations_and_cutoff_is_inclusive():
    policy = controller()
    result = window(policy, step_id=1, policy_prompt_tokens=1000, cache_n=0, prompt_n=1000)
    assert result["feedback_window"]["long_candidates"] == 0
    assert result["reason"] == "hold_insufficient_long_samples_streak"
    result = window(policy, policy_prompt_tokens=99, cache_n=80, prompt_n=19)
    assert result["feedback_window"]["long_candidates"] == 0
    result = window(policy, policy_prompt_tokens=100, cache_n=70, prompt_n=30)
    assert result["feedback_window"]["valid_long_samples"] == 2


def test_unknown_continuation_classification_holds_instead_of_short_fallback():
    policy = controller()
    assert window(policy, step_id=None)["reason"] == "hold_telemetry_unavailable"
    result = window(policy, policy_prompt_tokens=None, cache_n=None, prompt_n=None)
    assert result["feedback_window"]["unknown_continuations"] == 2
    assert result["reason"] == "hold_telemetry_unavailable"


@pytest.mark.parametrize("state,reason", [
    ({"requests_waiting": 0}, "no_backlog"),
    ({"requests_waiting": None}, "backlog_unknown"),
    ({"active_tokens": None}, "budget_unknown"),
    ({"queued_head_reservation_tokens": None}, "budget_unknown"),
    ({"request_budget_tokens": None}, "budget_unknown"),
    ({"active_tokens": 950}, "budget_insufficient"),
])
def test_increase_requires_queued_request_with_known_budget_fit(state, reason):
    policy = controller()
    window(policy)
    result = window(policy, **state)
    assert result["k_current"] == 2
    assert result["reason"] == f"hold_{reason}"
    # Prior qualifying windows remain evidence when backlog/budget later permits.
    assert window(policy)["k_current"] == 3


def test_budget_boundary_fits_and_configured_k_bounds_are_respected():
    policy = controller(initial_k=3, min_k=2, max_k=3)
    for _ in range(4):
        result = window(policy, active_tokens=900)
        assert result["k_current"] == 3
    assert result["reason"] == "hold_max_k"
    for _ in range(4):
        result = send(policy, context_overflow=True)
    assert result["k_current"] == 2
    assert result["reason"] == "hold_context_overflow_min_k"
    window(policy, cache_n=0, prompt_n=100)
    assert window(policy, cache_n=0, prompt_n=100)["k_current"] == 2


def test_ignores_undispatched_and_cancelled_callbacks_without_closing_windows():
    policy = controller()
    send(policy)
    for state in ({"dispatched": False}, {"cancelled": True}, {"model_cancelled": True}, {"status": 499},
                  {"error": "client_cancelled"}):
        result = send(policy, **state)
        evidence = result["feedback_window"]
        assert evidence["terminal_requests"] == 1
        assert evidence["counted"] is False
        assert evidence["closed"] is False
        assert result["feedback_window_valid"] is None
        assert policy.k_current == 2
    assert send(policy)["feedback_window"]["closed"]


def test_actual_dispatched_transport_error_counts_but_has_no_fabricated_reuse():
    policy = controller()
    send(policy)
    result = send(policy, status=502, error="connection reset", cache_n=None, prompt_n=None)
    assert result["feedback_window"]["terminal_requests"] == 2
    assert result["feedback_window"]["failed_requests"] == 1
    assert result["reason"] == "hold_telemetry_unavailable"


def test_dispatched_cancelled_overflow_lowers_k_without_counting_the_cancelled_request():
    policy = controller()
    window(policy)
    result = send(policy, cancelled=True, context_overflow=True)
    evidence = result["feedback_window"]
    assert result["k_current"] == 1
    assert result["reason"] == "decrease_context_overflow"
    assert evidence["terminal_requests"] == 0
    assert evidence["counted"] is False
    assert evidence["excluded_reason"] == "cancelled"
    assert evidence["context_overflows"] == 1
    assert evidence["increase_streak"] == 0
    assert window(policy)["reason"] == "hold_window_overflow"
    assert window(policy)["k_current"] == 1
    assert window(policy)["k_current"] == 2


def test_undispatched_overflow_is_not_a_runtime_observation():
    policy = controller()
    result = send(policy, dispatched=False, context_overflow=True)
    assert result["k_current"] == 2
    assert result["feedback_window"]["context_overflows"] == 0


def test_failed_short_windows_count_terminals_but_cannot_increase_concurrency():
    policy = controller()
    window(policy, step_id=1)
    for _ in range(3):
        result = window(policy, step_id=1, status=502, error="connection reset",
                        cache_n=None, prompt_n=None)
        assert result["reason"] == "hold_request_failures"
        assert result["feedback_window"]["terminal_requests"] == 2
        assert result["feedback_window"]["failed_requests"] == 2
        assert result["feedback_window"]["increase_streak"] == 0
        assert result["k_current"] == 2
    assert window(policy, step_id=1)["k_current"] == 2
    assert window(policy, step_id=1)["k_current"] == 3


def test_failed_high_reuse_window_cannot_increase_but_low_reuse_can_still_lower():
    policy = controller()
    window(policy)
    assert window(policy, status=502, error="transport error")["reason"] == "hold_request_failures"
    assert policy.k_current == 2
    window(policy, status=502, error="transport error", cache_n=0, prompt_n=100)
    assert window(policy, cache_n=0, prompt_n=100)["k_current"] == 1


def test_high_and_sparse_window_streaks_are_separate():
    policy = controller()
    window(policy)
    result = window(policy, step_id=1)
    assert result["k_current"] == 2
    assert result["feedback_window"]["increase_streak"] == 1
    assert window(policy, step_id=1)["k_current"] == 3


def test_partial_evidence_keeps_window_index_and_closed_evidence_is_snapshot():
    policy = controller()
    first = send(policy)
    second = send(policy)
    third = send(policy)
    assert first["feedback_window"]["index"] == second["feedback_window"]["index"] == 1
    assert second["feedback_window"]["terminal_requests"] == 2
    assert third["feedback_window"]["index"] == 2
    assert third["feedback_window"]["terminal_requests"] == 1
    assert second["feedback_window"]["terminal_requests"] == 2
    json.dumps([first, second, third], allow_nan=False)


@pytest.mark.parametrize("state", [
    {"k_current": None}, {"k_current": True}, {"k_current": 5},
    {"k_current": 1}, {"context_overflow": 1},
    {"dispatched": 1}, {"cancelled": "false"}, {"model_cancelled": "false"},
])
def test_malformed_or_desynchronized_feedback_fails_explicitly(state):
    policy = controller()
    with pytest.raises(ValueError):
        send(policy, **state)


def test_legacy_contract_excludes_queue_error_without_explicit_dispatched_flag():
    policy = controller()
    result = send(policy, dispatched=None, status=504, error="queue_expired")
    assert result["feedback_window"]["counted"] is False
    assert result["feedback_window"]["terminal_requests"] == 0


def test_early_overflow_signal_lowers_before_terminal_without_counting_or_releasing():
    policy = controller(initial_k=4)
    window(policy)
    signal = policy.on_context_overflow(feedback(policy, context_overflow=True, active_requests=4))
    evidence = signal["feedback_window"]
    assert signal["k_current"] == 3
    assert signal["reason"] == "decrease_context_overflow"
    assert evidence["counted"] is False
    assert evidence["excluded_reason"] == "overflow_signal"
    assert evidence["terminal_requests"] == 0
    assert evidence["context_overflows"] == 1
    assert evidence["increase_streak"] == 0
    assert evidence["closed"] is False
    terminal = send(policy, context_overflow=True, overflow_already_reported=True,
                    error="context overflow", cache_n=None, prompt_n=None)
    assert terminal["k_current"] == 3
    assert terminal["reason"] == "hold_context_overflow_already_reported"
    assert terminal["feedback_window"]["terminal_requests"] == 1
    assert terminal["feedback_window"]["context_overflows"] == 1
    assert send(policy)["reason"] == "hold_window_overflow"


def test_early_signal_at_minimum_and_later_terminal_count_exactly_once():
    policy = controller(initial_k=1)
    signal = policy.on_context_overflow(feedback(policy, context_overflow=True))
    assert signal["k_current"] == 1
    assert signal["reason"] == "hold_context_overflow_min_k"
    terminal = send(policy, context_overflow=True, overflow_already_reported=True)
    assert terminal["k_current"] == 1
    assert terminal["feedback_window"]["terminal_requests"] == 1
    assert terminal["feedback_window"]["context_overflows"] == 1


def test_cancelled_early_signal_still_lowers_and_cancelled_terminal_does_not_reapply():
    policy = controller(initial_k=4)
    signal = policy.on_context_overflow(feedback(policy, context_overflow=True, cancelled=True))
    assert signal["k_current"] == 3
    assert signal["feedback_window"]["context_overflows"] == 1
    terminal = send(policy, context_overflow=True, overflow_already_reported=True, cancelled=True)
    assert terminal["k_current"] == 3
    assert terminal["feedback_window"]["counted"] is False
    assert terminal["feedback_window"]["terminal_requests"] == 0
    assert terminal["feedback_window"]["context_overflows"] == 1
    assert terminal["feedback_window"]["excluded_reason"] == "cancelled"


@pytest.mark.parametrize("state", [
    {"dispatched": False}, {"dispatched": None}, {"context_overflow": False},
    {"k_current": 1}, {"k_current": 5}, {"cancelled": "false"},
    {"overflow_already_reported": True}, {"overflow_already_reported": 1},
    {"request_id": None}, {"request_id": ""},
])
def test_early_overflow_signal_rejects_invalid_or_already_delivered_feedback(state):
    policy = controller()
    with pytest.raises(ValueError):
        policy.on_context_overflow(feedback(policy, **({"context_overflow": True} | state)))
    assert policy.k_current == 2
    assert policy.count == policy.overflows == 0


def test_terminal_already_reported_flag_requires_an_actual_context_overflow():
    policy = controller()
    with pytest.raises(ValueError, match="requires context_overflow"):
        send(policy, overflow_already_reported=True)
    assert policy.count == policy.overflows == 0


def test_delayed_overflow_terminal_contaminates_new_window_without_counting_signal_twice():
    policy = controller(initial_k=4)
    signal = policy.on_context_overflow(feedback(policy, context_overflow=True))
    assert signal["feedback_window"]["index"] == 1
    assert window(policy, request_id="other")["reason"] == "hold_window_overflow"
    terminal = send(policy, context_overflow=True, overflow_already_reported=True)
    assert terminal["feedback_window"]["index"] == 2
    assert terminal["feedback_window"]["context_overflows"] == 0
    assert terminal["feedback_window"]["overflow_terminal_seen"] is True
    result = send(policy)
    assert result["reason"] == "hold_window_overflow"
    assert result["k_current"] == 3
    assert result["feedback_window"]["terminal_requests"] == 2
    assert window(policy)["k_current"] == 3
    assert window(policy)["k_current"] == 4


def test_duplicate_early_signal_and_forged_or_duplicate_reported_terminal_are_rejected():
    policy = controller(initial_k=4)
    policy.on_context_overflow(feedback(policy, context_overflow=True))
    with pytest.raises(ValueError, match="already reported"):
        policy.on_context_overflow(feedback(policy, context_overflow=True))
    assert policy.k_current == 3
    assert policy.overflows == 1
    with pytest.raises(ValueError, match="matching prior request_id"):
        send(policy, request_id="different", context_overflow=True, overflow_already_reported=True)
    with pytest.raises(ValueError, match="requires overflow_already_reported"):
        send(policy, context_overflow=True)
    assert policy.count == 0
    terminal = send(policy, context_overflow=True, overflow_already_reported=True)
    assert terminal["feedback_window"]["terminal_requests"] == 1
    assert terminal["feedback_window"]["pending_overflow_signals"] == 0
    with pytest.raises(ValueError, match="matching prior request_id"):
        send(policy, context_overflow=True, overflow_already_reported=True)
    assert policy.count == policy.overflows == 1
