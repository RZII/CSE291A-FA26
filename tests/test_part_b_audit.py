"""Synthetic replay/tampering checks; no inference service is required."""

import json
from pathlib import Path

import pytest

from agent import adaptive_k
from agent.adaptive_k import AdaptiveKController
from scripts.phase2_part_b_audit import audit_run, file_hash, main


def write_json(path, value):
    path.write_text(json.dumps(value) + "\n")


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.fixture
def pilot(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    manifest = tmp_path / "development.json"
    write_json(manifest, {"partition": "development", "frozen": False,
                          "tasks": [{"task_id": "dev-a", "task_type": "longqa"}]})
    table = tmp_path / "growth.json"
    estimate = {"tokens": 100, "sample_count": 5, "source": "development_p90",
                "reason": "sufficient_unique_tasks"}
    write_json(table, {"schema_version": 1, "kind": "development-context-growth",
                       "partition": "development", "pilot_only": True,
                       "manifest_sha256": file_hash(manifest),
                       "minimum_samples": 5, "fallback_initial_tokens": 500,
                       "fallback_growth_tokens": 500,
                       "estimates": {"longqa": {"initial": estimate, "steps": {"2": estimate}}}})
    write_json(run / "effective.json", {"components": {"adaptive_k": {
        "factory": "agent.adaptive_k:AdaptiveKController", "kind": "production",
        "path": "agent/adaptive_k.py", "sha256": file_hash(adaptive_k.__file__),
    }}})
    policy = AdaptiveKController(window_requests=2, min_long_samples=2, long_context_tokens=100)
    scheduler, events = [], []
    for n in range(4):
        feedback = {"run_id": "pilot", "task_id": "dev-a", "task_type": "longqa",
                    "request_id": f"r{n}", "step": "2", "step_id": 2,
                    "status": 200, "error": None, "ts": n + 1,
                    "k_current": policy.k_current, "cache_n": 80, "prompt_n": 20,
                    "predicted_n": 10, "context_overflow": False,
                    "dispatched": True, "cancelled": False,
                    "policy_prompt_tokens": 100, "policy_output_reservation_tokens": 20,
                    "policy_reservation_tokens": 120, "requests_waiting": 1,
                    "active_requests": 0, "active_tokens": 0,
                    "request_budget_tokens": 1000, "queued_head_reservation_tokens": 120}
        decision = policy.on_request_end(feedback)
        row = {key: feedback[key] for key in ("run_id", "task_id", "task_type", "request_id", "step", "error")}
        row.update(http_status=200, model_started_unix_s=n + 0.1, policy_feedback=feedback,
                   policy_feedback_ts=feedback["ts"], policy_k_previous=feedback["k_current"],
                   policy_k_current=decision["k_current"], policy_adjustment_reason=decision["reason"],
                   policy_feedback_window_valid=decision["feedback_window_valid"],
                   policy_feedback_window=decision["feedback_window"],
                   policy_reason="within_budget", policy_active_requests_at_admit=1,
                   policy_active_tokens_at_admit=120, policy_budget_tokens=1000, policy_k_at_admit=2)
        row.update({f"policy_{key}": feedback[key]
                    for key in ("cache_n", "prompt_n", "predicted_n", "context_overflow")})
        scheduler.append(row)
        events.append({"event": "request_prepared", "task_id": "dev-a", "request_id": f"r{n}",
                       "step": 2, "step_id": 2, "input_tokens": 100, "ts": n + 0.1})
    # File order is completion/log order, which may differ from feedback order.
    write_rows(run / "scheduler.jsonl", list(reversed(scheduler)))
    write_rows(run / "events.jsonl", events)
    return run, table, manifest


def audit(pilot, **options):
    return audit_run(*pilot, allow_unfrozen=True, **options)


def test_replay_verifies_real_decisions_and_keeps_inputs_unchanged(pilot):
    inputs = [*pilot, pilot[0] / "scheduler.jsonl", pilot[0] / "events.jsonl"]
    files = [path for path in inputs if path.is_file()]
    before = {path: file_hash(path) for path in files}
    result, lookups, replay = audit(pilot, require_feedback_windows=2, require_k_changes=1)
    assert result["valid"], result["errors"]
    assert result["coverage"]["valid_closed_windows"] == 2
    assert result["coverage"]["k_changes"] == 1
    assert result["admissions"]["reserved_tokens_peak"] == 120
    assert result["controller_source"]["sha256"] == file_hash(adaptive_k.__file__)
    assert all(row["matches"] for row in replay)
    assert len(lookups) == 4
    assert result["performance_claim"] is False
    assert before == {path: file_hash(path) for path in files}


@pytest.mark.parametrize("key,value", [
    ("policy_k_current", 1), ("policy_k_previous", 1),
    ("policy_adjustment_reason", "forged_reason"),
    ("policy_feedback_window_valid", False),
])
def test_tampered_logged_decision_fails_replay(pilot, key, value):
    path = pilot[0] / "scheduler.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0][key] = value
    write_rows(path, rows)
    result, _, _ = audit(pilot)
    assert not result["valid"]
    assert any("replay mismatch" in error for error in result["errors"])


def test_missing_feedback_and_controller_errors_are_never_silently_omitted(pilot):
    path = pilot[0] / "scheduler.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    del rows[0]["policy_feedback"]
    rows[0]["policy_controller_error"] = "synthetic failure"
    write_rows(path, rows)
    result, _, replay = audit(pilot)
    assert not result["valid"]
    assert len(replay) == 4
    assert result["coverage"]["replayed_rows"] == 3
    assert any("controller error" in error for error in result["errors"])
    assert any("missing feedback" in error for error in result["errors"])


def test_development_allowlist_refuses_an_unapproved_task(pilot):
    path = pilot[0] / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    events.append({"event": "task_start", "task_id": "not-allowlisted"})
    write_rows(path, events)
    result, _, _ = audit(pilot)
    assert not result["valid"]
    assert any("outside development allowlist" in error for error in result["errors"])


def test_manifest_must_explicitly_be_development_and_pilot_allowed(pilot):
    with pytest.raises(ValueError, match="allow-unfrozen"):
        audit_run(*pilot)
    manifest = json.loads(pilot[2].read_text())
    manifest["partition"] = "test"
    write_json(pilot[2], manifest)
    with pytest.raises(ValueError, match="development partition"):
        audit(pilot)


def test_growth_lookups_ignore_all_future_runtime_data_and_preserve_missing_counts(pilot):
    _, before, _ = audit(pilot)
    path = pilot[0] / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    events.extend([
        {"event": "request_end", "task_id": "dev-a", "step": 99,
         "timings": {"cache_n": 0, "prompt_n": 99999999, "predicted_n": 99999999}},
        {"event": "task_end", "task_id": "dev-a", "final_context_tokens": 99999999},
    ])
    write_rows(path, events)
    _, after, _ = audit(pilot)
    assert before == after
    events[0]["input_tokens"] = None
    events[0]["count_error"] = "runtime unavailable"
    write_rows(path, events)
    result, missing, _ = audit(pilot)
    assert result["valid"], result["errors"]
    assert missing[0]["observed_input_tokens"] is None
    assert missing[0]["estimate"]["current_context_tokens"] is None
    assert missing[0]["estimate"]["initial_tokens"] == 100
    assert missing[0]["count_error"] == "runtime unavailable"
    assert missing[0]["future_events_used"] is False


def test_source_hash_budget_violation_and_observation_requirements_fail(pilot):
    path = pilot[0] / "effective.json"
    effective = json.loads(path.read_text())
    effective["components"]["adaptive_k"]["sha256"] = "0" * 64
    write_json(path, effective)
    path = pilot[0] / "scheduler.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["policy_active_tokens_at_admit"] = 1001
    write_rows(path, rows)
    result, _, _ = audit(pilot, require_feedback_windows=3, require_k_changes=2)
    assert not result["valid"]
    for text in ("SHA256", "reservation exceeds", "require 3", "require 2"):
        assert any(text in error for error in result["errors"])


def test_cli_writes_fresh_artifacts_and_refuses_to_overwrite(pilot, tmp_path):
    output = tmp_path / "audit"
    args = ["--run", str(pilot[0]), "--growth-table", str(pilot[1]),
            "--development-manifest", str(pilot[2]), "--output", str(output), "--allow-unfrozen",
            "--require-feedback-windows", "2", "--require-k-changes", "1"]
    assert main(args) == 0
    assert json.loads((output / "audit.json").read_text())["valid"] is True
    assert len((output / "growth-lookups.jsonl").read_text().splitlines()) == 4
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2


def add_immediate_signal(pilot):
    path = pilot[0] / "scheduler.jsonl"
    rows = sorted([json.loads(line) for line in path.read_text().splitlines()],
                  key=lambda row: row["policy_feedback"]["ts"])
    policy = AdaptiveKController(**rows[0]["policy_feedback_window"]["config"])
    signal_feedback = rows[0]["policy_feedback"] | {"ts": 0.5, "context_overflow": True}
    rows[0]["policy_overflow_signal"] = {
        "feedback": signal_feedback,
        "decision": policy.on_context_overflow(signal_feedback), "duration_ms": 0.1,
    }
    for n, row in enumerate(rows):
        feedback = row["policy_feedback"]
        feedback["k_current"] = policy.k_current
        if n == 0:
            feedback.update(context_overflow=True, overflow_already_reported=True)
            row["policy_context_overflow"] = True
        decision = policy.on_request_end(feedback)
        row.update(policy_k_previous=feedback["k_current"], policy_k_current=decision["k_current"],
                   policy_adjustment_reason=decision["reason"],
                   policy_feedback_window_valid=decision["feedback_window_valid"],
                   policy_feedback_window=decision["feedback_window"])
    write_rows(path, list(reversed(rows)))
    return rows


def test_replays_immediate_overflow_before_terminal_and_counts_k_drop_once(pilot):
    add_immediate_signal(pilot)
    result, _, replay = audit(pilot, require_k_changes=1)
    assert result["valid"], result["errors"]
    assert result["coverage"]["immediate_overflow_signals"] == 1
    assert result["coverage"]["replayed_terminal_rows"] == 4
    assert result["coverage"]["counted_terminals"] == 4
    assert result["coverage"]["k_changes"] == 1
    assert result["k_changes"][0]["kind"] == "overflow_signal"
    assert result["k_changes"][0]["previous"] == 2
    assert result["k_changes"][0]["current"] == 1
    assert replay[0]["kind"] == "overflow_signal"
    assert replay[0]["decision"]["feedback_window"]["terminal_requests"] == 0


def test_tampered_immediate_signal_or_missing_prior_signal_fails(pilot):
    rows = add_immediate_signal(pilot)
    rows[0]["policy_overflow_signal"]["decision"]["reason"] = "forged_signal"
    write_rows(pilot[0] / "scheduler.jsonl", rows)
    result, _, _ = audit(pilot)
    assert any("policy_overflow_signal.decision" in error for error in result["errors"])
    del rows[0]["policy_overflow_signal"]
    write_rows(pilot[0] / "scheduler.jsonl", rows)
    result, _, _ = audit(pilot)
    assert not result["valid"]
    assert any("replay failed" in error for error in result["errors"])


def test_growth_table_must_bind_the_supplied_manifest_hash(pilot):
    table = json.loads(pilot[1].read_text())
    table["manifest_sha256"] = "wrong-manifest"
    write_json(pilot[1], table)
    result, _, _ = audit(pilot)
    assert not result["valid"]
    assert any("growth table manifest SHA256" in error for error in result["errors"])
