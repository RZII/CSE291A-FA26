import json

import pytest

from agent.open_loop import make_trace
from scripts.phase2_metrics import analyze_run, audit_comparison, compare_runs
from scripts.phase2_plot import plot_runs


@pytest.fixture
def run_dir(tmp_path):
    trace = make_trace([("short-test", "gsm8k", 0.0), ("long-test", "longqa", 1.0)], 291)
    effective = {"mode": "fixture", "stage": "smoke", "scenario": "mixed", "arrival_rate": "queued",
                 "replicate": 0, "group": "agentgate", "k": 2, "policy": "kv-admission",
                 "comparison": {"trace_sha256": trace["trace_sha256"],
                                "agent_config": {"agent": {"task_timeout_s": 4}, "llm": {"max_tokens": 40}}}}
    clock = 1000.0
    lifecycle = [{"event": "run_start", "ts": clock, "elapsed_s": 0.0}]
    for planned, admission, terminal in zip(trace["tasks"], (0.25, None), (2.0, 5.0)):
        arrived = planned["arrival_s"]
        identity = {"agent_id": "agent-0" if admission is not None else None, **planned}
        lifecycle.append({"event": "task_arrival", "ts": clock + arrived, "elapsed_s": arrived, **identity})
        if admission is not None:
            lifecycle.append({"event": "task_start", "ts": clock + admission, "elapsed_s": admission, **identity})
            lifecycle.append({"event": "working_set_update", "elapsed_s": 0.3, "task_id": planned["task_id"],
                              "working_set_tokens": 150, "total_working_set_tokens": 200, "decision_ms": 0.2})
        lifecycle.append({"event": "task_terminal", "ts": clock + terminal, "elapsed_s": terminal,
                          "status": "completed" if admission is not None else "timeout",
                          "answered": admission is not None, "correct": True if admission is not None else None,
                          **identity})
    lifecycle.append({"event": "run_end", "ts": clock + 5, "elapsed_s": 5.0})
    ids = {"run_id": "synthetic", "task_id": "short-test", "agent_id": "agent-0", "request_id": "request", "step": 1}
    events = [
        {"event": "request_prepared", "ts": clock + 0.3, "input_tokens": 30, "output_token_limit": 40,
         "count_ms": 2.0, **ids},
        {"event": "request_sent", "ts": clock + 0.35, **ids},
        {"event": "request_end", "ts": clock + 1.6, "timings": {"cache_n": 0, "prompt_n": 30}, **ids},
        {"event": "task_end", "ts": clock + 2, "task_id": "short-test", "correct": True},
    ]
    scheduler = [{"timestamp_unix_s": clock + 0.4, "model_started_unix_s": clock + 0.6,
                  "queue_ms": 200.0, "model_request_ms": 1000.0, "total_ms": 1200.0,
                  "policy_k_at_admit": 2, "policy_k_current": 3, "policy_feedback_ts": clock + 1.6,
                  "policy_adjustment_reason": "fixture", "policy_feedback_window_valid": True, **ids}]
    for name, obj in (("trace.json", trace), ("effective.json", effective),
                      ("drain.json", {"verified_idle": True, "residual_requests": 0, "elapsed_s": 0.2})):
        (tmp_path / name).write_text(json.dumps(obj))
    for name, rows in (("events.jsonl", events), ("task_events.jsonl", lifecycle), ("scheduler.jsonl", scheduler)):
        (tmp_path / name).write_text("".join(json.dumps(row) + "\n" for row in rows))
    return tmp_path


def test_manual_terminal_makespan_waiting_k_and_missing_counts(run_dir):
    summary = analyze_run(run_dir)
    assert summary["audit"]["valid"], summary["audit"]["errors"]
    assert summary["throughput"]["makespan_s"] == 5.0
    assert summary["throughput"]["answered_per_s"] == 0.2
    assert summary["throughput"]["correct_per_s"] == 0.2
    assert summary["tasks"]["all"]["counts"]["offered"] == 2
    assert summary["tasks"]["all"]["counts"]["timeout"] == 1
    assert summary["tasks"]["long"]["latency"]["all"]["waiting_until_exit_s"]["max"] == 4.0
    assert summary["latency_request"]["queue_s"]["p95"] == 0.2
    assert summary["request_rows"][0]["cache_n"] == 0
    assert summary["request_rows"][0]["predicted_n"] is None
    assert summary["policy"]["k_changes"] == 1
    assert summary["policy"]["effective_feedback_windows"] == 1
    assert summary["policy"]["working_set_peak_tokens"] == 200
    assert summary["policy"]["runner_token_count_ms"]["mean"] == 2.0
    assert summary["resources"]["gpu_peak_mib"] is None


def test_missing_terminal_never_produces_rate_or_valid_comparison(run_dir):
    path = run_dir / "task_events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    path.write_text("".join(json.dumps(row) + "\n" for row in events
                            if (row.get("task_id"), row["event"]) != ("long-test", "task_terminal")))
    summary = analyze_run(run_dir)
    assert not summary["audit"]["valid"]
    assert summary["tasks"]["all"]["counts"]["missing_terminal"] == 1
    assert summary["throughput"]["answered_per_s"] is None
    assert summary["throughput"]["correct_per_s"] is None
    assert not compare_runs([run_dir])["valid"]


def test_backfill_comparison_allows_only_pinned_control_and_code_change(run_dir):
    summary = analyze_run(run_dir)
    run = summary["run"]
    strict = run | {"stage": "k-diagnostic", "mode": "gpu", "k": 1, "matrix_sha256": "strict",
                    "runtime": {"source_base_commit": "old", "gpu": "L4"},
                    "parameters": {"max_k": 1, "working_set_budget": 65536},
                    "comparison": run["comparison"] | {"pins": {"project_commit": "old", "gpu": "L4"}}}
    optimized = strict | {
        "matrix_sha256": "optimized", "strict_backfill_control_sha256": "strict",
        "parameters": strict["parameters"] | {"backfill_window": 2, "backfill_max_skips": 2},
        "comparison": strict["comparison"] | {"pins": {"project_commit": "new", "gpu": "L4"}},
        "runtime": {"source_base_commit": "new", "gpu": "L4"},
    }
    def errors(other):
        return audit_comparison([summary | {"run": strict}, summary | {"run": other}])[0]

    assert errors(optimized) == []
    assert any("pins" in e for e in errors(optimized | {"strict_backfill_control_sha256": "unmatched"}))
    assert any("runtime" in e for e in errors(optimized | {"runtime": {"gpu": "different"}}))


def test_fixture_plot_formats_and_separation(run_dir):
    pytest.importorskip("matplotlib")
    output = plot_runs([run_dir], run_dir / "plots")
    assert output.name == "test-fixture-figures"
    assert (output / "outcomes.pdf").read_bytes().startswith(b"%PDF")
    assert (output / "outcomes.png").read_bytes().startswith(b"\x89PNG")
    assert len(list(output.glob("adaptive-k-*.pdf"))) == 1
    manifest = json.loads((output / "manifest.json").read_text())
    assert manifest["fixture"] is True
