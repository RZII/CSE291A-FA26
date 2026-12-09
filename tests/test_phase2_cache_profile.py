import io
import json
import tarfile

import pytest

from scripts.phase2_cache_profile import distribution, main, profile_archive, profile_run, save_intervals


def jsonl(items):
    return "".join(json.dumps(row) + "\n" for row in items)


def fixture_files(k=1):
    scheduler, events, lifecycle = [], [], []
    for n, start, service, prompt, decode in ((0, 10., 200., 50., 30.), (1, 10.3, 100., 20., 50.)):
        rid, task = f"r{n}", f"task{n}"
        kind = "longqa" if n == 0 else "gsm8k"
        scheduler.append({"request_id": rid, "task_id": task, "task_type": kind, "step": "2",
                          "model_started_unix_s": start, "model_request_ms": service,
                          "timestamp_unix_s": start - .2, "queue_ms": 200,
                          "policy_estimate_ms": 10, "policy_decision_ms": .01})
        events.extend([
            {"event": "request_prepared", "task_id": task, "request_id": rid, "count_ms": 15},
            {"event": "request_sent", "task_id": task, "request_id": rid, "ts": start - .2},
            {"event": "first_token", "task_id": task, "request_id": rid, "ts": start + .1},
            {"event": "request_end", "task_id": task, "request_id": rid,
             "timings": {"prompt_ms": prompt, "predicted_ms": decode, "prompt_n": 10,
                         "cache_n": 100, "predicted_n": 3}},
        ])
        lifecycle.extend([
            {"event": "task_start", "task_id": task, "task_type": kind, "elapsed_s": n * .1, "arrival_s": 0},
            {"event": "task_terminal", "task_id": task, "task_type": kind, "elapsed_s": n * .1 + .2,
             "arrival_s": 0, "status": "completed", "correct": True},
        ])
    return {
        "scheduler.jsonl": jsonl(scheduler), "events.jsonl": jsonl(events),
        "task_events.jsonl": jsonl(lifecycle),
        "experiment.json": json.dumps({"condition": {"params": {"k": k}}, "started": 9.9}),
        "llama.log": """0.00.010.000 updating prompt cache
0.00.015.000 prompt_save:  - saving prompt with length 7, total state size = 10.000 MiB
0.00.020.000
0.00.030.000 prompt cache update took 20.00 ms
0.00.040.000 prompt_save:  - saving prompt with length 100, total state size = 100.000 MiB
0.00.140.000
0.00.310.000 updating prompt cache
0.00.310.001 prompt cache update took 0.00 ms
0.00.320.000 prompt_save:  - saving prompt with length 100, total state size = 100.000 MiB
0.00.350.000
0.00.450.000 unrelated retained text
""",
    }


def test_save_proxy_uses_nearest_blank_timestamp_and_counts_outside_saves():
    saves = save_intervals(fixture_files()["llama.log"].splitlines())
    assert len(saves) == 3
    assert [row["inside_update_block"] for row in saves] == [True, False, False]
    assert saves[1]["next_line_sanitized_blank"] is True
    assert saves[1]["elapsed_proxy_ms"] == pytest.approx(100)
    assert saves[2]["elapsed_proxy_ms"] == pytest.approx(30)
    assert saves[1]["next_timestamp_line"] == 6


def test_save_without_following_timestamp_preserves_missing_value():
    saves = save_intervals(["0.00.040.000 prompt_save:  - saving prompt with length 1, total state size = 1.000 MiB"])
    assert saves[0]["elapsed_proxy_ms"] is None
    assert saves[0]["next_timestamp_line"] is None


def test_serial_cache_alignment_explains_residual_without_double_counting_block_save():
    result = profile_run("mixed-queued-r0--fifo-k1", fixture_files())
    assert result["alignment"]["serial_k1"] is True
    assert result["alignment"]["unmatched_operations"] == {}
    assert result["cache"]["all_save_lines"] == 3
    assert result["cache"]["inside_update_save_lines"] == 1
    assert result["cache"]["outside_update_save_lines"] == 2
    assert result["cache"]["updates_reported_ms"] == 20
    assert result["cache"]["outside_save_elapsed_proxy_ms"] == pytest.approx(130)
    assert result["cache"]["combined_cache_report_plus_proxy_fraction_of_residual"] == pytest.approx(1)
    first, second = result["requests"]
    assert first["service_minus_prompt_decode_ms"] == 120
    assert first["cache_update_reported_ms"] == 20
    assert first["outside_save_proxy_ms"] == pytest.approx(100)
    assert first["ttft_minus_scheduler_queue_ms"] == pytest.approx(100)
    assert second["backlogged_dispatch_gap_ms"] == pytest.approx(100)
    assert second["residual_minus_cache_report_and_save_proxy_ms"] == pytest.approx(0)
    assert len(result["tasks"]) == 2


def test_concurrent_runs_keep_cache_totals_without_assigning_request_identity():
    result = profile_run("mixed-queued-r0--kv-k2-b65536-m256-h900", fixture_files(k=2))
    assert result["alignment"]["serial_k1"] is False
    assert result["cache"]["outside_update_save_lines"] == 2
    assert result["cache"]["combined_cache_report_plus_proxy_fraction_of_residual"] is None
    assert all(row["outside_save_proxy_ms"] is None for row in result["requests"])
    assert all("aligned_request_id" not in row for row in result["cache"]["save_intervals"])


def test_claimed_k1_with_overlapping_service_does_not_silently_align():
    files = fixture_files()
    scheduler = [json.loads(line) for line in files["scheduler.jsonl"].splitlines()]
    scheduler[0]["model_request_ms"] = 500
    files["scheduler.jsonl"] = jsonl(scheduler)
    result = profile_run("mixed-queued-r0--fifo-k1", files)
    assert result["alignment"]["serial_k1"] is False
    assert result["alignment"]["observed_service_overlaps"] == 1
    assert result["warnings"]


def test_clock_fit_does_not_assume_first_dispatch_has_zero_http_startup_delay():
    files = fixture_files()
    scheduler = [json.loads(line) for line in files["scheduler.jsonl"].splitlines()]
    scheduler[0]["model_started_unix_s"] -= .02
    scheduler[0]["model_request_ms"] += 20
    files["scheduler.jsonl"] = jsonl(scheduler)
    result = profile_run("mixed-queued-r0--fifo-k1", files)
    assert result["alignment"]["unmatched_operations"] == {}
    fit = result["alignment"]["clock_fit"]
    assert fit["matched_intervals"] == fit["intervals"] == 4
    assert fit["fitted_offset_s"] > fit["initial_offset_s"]


def test_distribution_does_not_turn_missing_values_into_zero():
    assert distribution([None, float("nan")])["n"] == 0
    assert distribution([0, 1, 2])["p95"] == pytest.approx(1.9)
    assert distribution([0, 1, 2])["sum"] == 3


def test_archive_profile_cli_preserves_source_and_refuses_overwrite(tmp_path):
    archive = tmp_path / "replay.tar.gz"
    prefix = "results/runs/mixed-queued-r0--fifo-k1/attempt-1/"
    with tarfile.open(archive, "w:gz") as stream:
        for name, text in fixture_files().items():
            encoded = text.encode()
            member = tarfile.TarInfo(prefix + name)
            member.size = len(encoded)
            stream.addfile(member, io.BytesIO(encoded))
    before = archive.read_bytes()
    result = profile_archive(archive)
    assert result["rounds"] == 1
    assert result["groups"]["fifo-k1-bnone-queued"]["cache"]["outside_update_save_lines"]["mean"] == 2
    output = tmp_path / "out" / "profile.json"
    assert main(["--archive", str(archive), "--output", str(output)]) == 0
    assert json.loads(output.read_text())["rounds"] == 1
    assert archive.read_bytes() == before
    with pytest.raises(FileExistsError):
        main(["--archive", str(archive), "--output", str(output)])
    small = tmp_path / "summary.json"
    assert main(["--archive", str(archive), "--output", str(small), "--summary-only"]) == 0
    summary = json.loads(small.read_text())
    assert "runs" not in summary and "request_id" not in small.read_text()
    assert summary["serial_runs_aligned"] == 1
    assert summary["groups"]["fifo-k1-bnone-queued"]["cache"]["outside_update_save_lines"] == 2
