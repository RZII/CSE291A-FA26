import copy
import hashlib
import json

import pytest

from agent.growth import GrowthEstimator, build_growth_table, nearest_rank
from scripts.phase2_growth import main
from scripts.phase2_reproduce_growth import FROZEN_TABLE, reproduce


def test_frozen_table_reproduces_from_published_development_replay():
    data = reproduce()
    assert data == FROZEN_TABLE.read_bytes()
    checksum = FROZEN_TABLE.with_suffix(".sha256").read_text().split()[0]
    assert hashlib.sha256(data).hexdigest() == checksum


def manifest(*ids, frozen=True, partition="development"):
    return {"partition": partition, "frozen": frozen,
            "tasks": [{"task_id": task_id, "task_type": "longqa"} for task_id in ids]}


def trajectory(task_id, counts, *, status="answered", run_id="run", prepared=False):
    rows = [{"event": "task_start", "task_id": task_id, "task_type": "longqa", "run_id": run_id}]
    for step, count in enumerate(counts, 1):
        rows.append({"event": "request_sent", "task_id": task_id, "run_id": run_id, "step": step})
        if prepared:
            rows.append({"event": "request_prepared", "task_id": task_id, "run_id": run_id,
                         "step": step, "input_tokens": count, "output_token_limit": 0})
        rows.append({"event": "request_end", "task_id": task_id, "run_id": run_id,
                     "step": step, "timings": {"cache_n": 0, "prompt_n": count, "predicted_n": 0}})
    rows.append({"event": "task_end", "task_id": task_id, "run_id": run_id,
                 "status": status, "steps": len(counts)})
    return rows


def test_nearest_rank_and_remaining_growth_with_shrinking_context():
    assert nearest_rank(list(range(1, 11))) == 9
    assert nearest_rank([7]) == 7
    rows = trajectory("a", [100, 300, 200, 400, 50])
    table = build_growth_table(manifest("a"), {"events": rows}, minimum_samples=1)
    estimator = GrowthEstimator(table)
    assert [estimator.lookup("longqa", step)["growth_tokens"] for step in range(1, 6)] == [300, 100, 200, 0, 0]
    assert estimator.lookup("longqa", 1, 150)["estimated_working_set_tokens"] == 450
    assert estimator.lookup("longqa")["initial_tokens"] == 100


def test_repeats_use_per_task_maxima_before_unique_task_quantile():
    sources = {f"repeat{i}": trajectory("a", [10, 20]) for i in range(20)}
    sources["larger-repeat"] = trajectory("a", [15, 115])
    sources["other"] = trajectory("b", [10, 210])
    table = build_growth_table(manifest("a", "b"), sources, minimum_samples=2)
    estimate = GrowthEstimator(table).lookup("longqa")
    assert estimate["sample_count"] == 2
    assert estimate["initial_tokens"] == 15
    assert estimate["growth_tokens"] == 200
    assert table["coverage"]["eligible_executions"] == 22
    assert table["coverage"]["eligible_unique_tasks"] == 2
    assert table["repeat_aggregation"] == "maximum_per_unique_task_and_step_before_quantile"


@pytest.mark.parametrize("status", ["timeout", "crash", "error", "truncated", "max_steps"])
def test_censored_or_failed_runs_are_excluded(status):
    table = build_growth_table(manifest("a"), {"run": trajectory("a", [10, 500], status=status)}, minimum_samples=1)
    assert table["coverage"]["eligible_unique_tasks"] == 0
    assert table["coverage"]["excluded_executions"] == 1
    assert table["coverage"]["exclusion_reasons"] == {f"terminal_{status}": 1}
    assert GrowthEstimator(table).lookup("longqa")["growth_tokens"] == 32768


def test_missing_input_counts_exclude_full_run_and_never_become_zero():
    rows = trajectory("a", [10, None, 500])
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert table["coverage"]["eligible_executions"] == 0
    assert table["coverage"]["missing_or_invalid_count_events"] == 1
    assert table["coverage"]["exclusion_reasons"] == {"incomplete_input_counts": 1}


def test_prepared_exact_count_is_preferred_and_missing_end_count_can_be_recovered():
    rows = trajectory("a", [100, 200], prepared=True)
    ends = [row for row in rows if row["event"] == "request_end"]
    ends[0]["timings"] = {"cache_n": 0, "prompt_n": 1}
    ends[1]["timings"] = None
    estimator = GrowthEstimator(build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1))
    assert estimator.lookup("longqa")["initial_tokens"] == 100
    assert estimator.lookup("longqa")["growth_tokens"] == 100


def test_final_single_request_includes_actual_generated_context_growth():
    rows = trajectory("a", [100])
    rows[2]["timings"]["predicted_n"] = 75
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert GrowthEstimator(table).lookup("longqa")["growth_tokens"] == 75
    assert table["growth_metric"] == "peak_observed_or_output_bounded_context_minus_current_input"


def test_decreasing_inputs_still_include_each_future_decoded_context_peak():
    rows = trajectory("a", [300, 200, 100])
    ends = [row for row in rows if row["event"] == "request_end"]
    ends[0]["timings"]["predicted_n"] = 10
    ends[1]["timings"]["predicted_n"] = 250
    ends[2]["predicted_n"] = 500  # Explicit phase2 counter also supported.
    estimator = GrowthEstimator(build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1))
    assert [estimator.lookup("longqa", step)["growth_tokens"] for step in range(1, 4)] == [300, 400, 500]


def test_missing_decode_uses_recorded_output_cap_or_excludes_incomplete_growth():
    rows = trajectory("a", [100], prepared=True)
    prepared = next(row for row in rows if row["event"] == "request_prepared")
    end = next(row for row in rows if row["event"] == "request_end")
    del end["timings"]["predicted_n"]
    prepared["output_token_limit"] = 1024
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert GrowthEstimator(table).lookup("longqa")["growth_tokens"] == 1024
    assert table["coverage"]["decode_output_limit_fallback_steps"] == 1
    assert table["coverage"]["executions_with_decode_output_limit_fallback"] == 1
    del prepared["output_token_limit"]
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert table["coverage"]["exclusion_reasons"] == {"incomplete_decode_counts": 1}
    assert GrowthEstimator(table).lookup("longqa")["growth_source"] == "conservative_fallback"


def test_allowlist_and_partition_prevent_development_leakage():
    with pytest.raises(ValueError, match="outside development allowlist"):
        build_growth_table(manifest("a"), {"events": trajectory("test-task", [1, 2])})
    with pytest.raises(ValueError, match="partition=development"):
        build_growth_table(manifest("a", partition="test"), {"events": trajectory("a", [1])}, allow_unfrozen=True)
    with pytest.raises(ValueError, match="not frozen"):
        build_growth_table(manifest("a", frozen=False), {"events": trajectory("a", [1])})
    table = build_growth_table(manifest("a", frozen=False), {"events": trajectory("a", [1])}, allow_unfrozen=True)
    assert table["pilot_only"] is True
    conflicting = trajectory("a", [1])
    conflicting[0]["task_type"] = "gsm8k"
    with pytest.raises(ValueError, match="conflicts"):
        build_growth_table(manifest("a"), {"events": conflicting})


def test_insufficient_and_unknown_type_step_use_explicit_conservative_fallback():
    table = build_growth_table(manifest("a"), {"run": trajectory("a", [10, 200])},
                               minimum_samples=2, fallback_initial_tokens=50, fallback_growth_tokens=100)
    estimator = GrowthEstimator(table)
    insufficient = estimator.lookup("longqa")
    assert insufficient["initial_tokens"] == 50
    assert insufficient["growth_tokens"] == 190  # Does not undercut a larger observed reserve.
    assert insufficient["growth_source"] == "conservative_fallback"
    assert insufficient["sample_count"] == 1
    assert estimator.lookup("unknown")["growth_reason"] == "unknown_task_type"
    assert estimator.lookup("longqa", 99)["growth_reason"] == "unknown_step"
    assert estimator.lookup("unknown")["growth_tokens"] == 100
    with pytest.raises(ValueError, match="current_context_tokens"):
        estimator.lookup("longqa", current_context_tokens=True)


def test_missing_boundaries_and_noncontiguous_steps_are_not_complete_histories():
    rows = trajectory("a", [1, 2])
    table = build_growth_table(manifest("a"), {"run": rows[:-1]})
    assert table["coverage"]["exclusion_reasons"] == {"missing_or_duplicate_task_boundaries": 1}
    rows[1]["step"] = 4
    table = build_growth_table(manifest("a"), {"run": rows})
    assert table["coverage"]["exclusion_reasons"] == {"incomplete_input_counts": 1}


def test_answered_task_with_prepared_but_unterminated_request_is_excluded():
    rows = [row for row in trajectory("a", [100], prepared=True) if row["event"] != "request_end"]
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert table["coverage"]["eligible_executions"] == 0
    assert table["coverage"]["exclusion_reasons"] == {"incomplete_input_counts": 1}


def test_runtime_lookup_does_not_retain_events_or_expose_future_task_information():
    rows = trajectory("a", [100, 200])
    rows[0]["question"] = "secret raw question"
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    estimator = GrowthEstimator(table)
    table["estimates"]["longqa"]["steps"]["1"]["tokens"] = 99999
    assert estimator.lookup("longqa")["growth_tokens"] == 100
    assert "secret raw question" not in json.dumps(estimator.table)
    with pytest.raises(TypeError):
        estimator.lookup("longqa", future_context_tokens=500)


def test_cli_writes_reproducible_source_hashes_and_rejects_directories(tmp_path):
    development = tmp_path / "development.json"
    development.write_text(json.dumps(manifest("a", frozen=False)))
    events = tmp_path / "events.jsonl"
    events.write_text("\n".join(json.dumps(row) for row in trajectory("a", [10, 20])))
    output = tmp_path / "growth.json"
    assert main(["--development-manifest", str(development), "--events", str(events),
                 "--output", str(output), "--allow-unfrozen", "--minimum-samples", "1"]) == 0
    table = json.loads(output.read_text())
    assert table["manifest_sha256"] == hashlib.sha256(development.read_bytes()).hexdigest()
    assert table["source_sha256"][str(events.resolve())] == hashlib.sha256(events.read_bytes()).hexdigest()
    assert GrowthEstimator.load(output).lookup("longqa")["growth_tokens"] == 10
    with pytest.raises(SystemExit):
        main(["--development-manifest", str(development), "--events", str(tmp_path),
              "--output", str(output), "--allow-unfrozen"])


def test_loader_rejects_unsupported_or_undersampled_claims():
    table = build_growth_table(manifest("a"), {"run": trajectory("a", [1, 2])})
    invalid = copy.deepcopy(table)
    invalid["partition"] = "test"
    with pytest.raises(ValueError, match="unsupported"):
        GrowthEstimator(invalid)
    table["estimates"]["longqa"]["initial"]["source"] = "development_p90"
    with pytest.raises(ValueError, match="minimum unique-task"):
        GrowthEstimator(table)


def identified_trajectory(task_id="a", counts=(100, 200)):
    rows = trajectory(task_id, counts, prepared=True)
    for row in rows:
        if row["event"] in {"request_prepared", "request_sent", "request_end"}:
            row["request_id"] = f"request-{row['step']}"
    return rows


@pytest.mark.parametrize("event", ["request_prepared", "request_sent", "request_end"])
def test_duplicate_request_event_is_excluded_instead_of_silently_merged(event):
    rows = identified_trajectory()
    duplicate = copy.deepcopy(next(row for row in rows if row["event"] == event))
    rows.append(duplicate)
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert table["coverage"]["eligible_executions"] == 0
    assert table["coverage"]["exclusion_reasons"] == {"duplicate_request_events": 1}
    assert GrowthEstimator(table).lookup("longqa")["growth_source"] == "conservative_fallback"


def test_different_request_ids_cannot_supply_input_and_decode_for_one_step():
    rows = identified_trajectory()
    next(row for row in rows if row["event"] == "request_end")["request_id"] = "unrelated-request"
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert table["coverage"]["eligible_executions"] == 0
    assert table["coverage"]["exclusion_reasons"] == {"request_identity_mismatch": 1}


def test_request_identity_cannot_be_reused_at_another_step():
    rows = identified_trajectory()
    for row in rows:
        if row.get("request_id") is not None:
            row["request_id"] = "same-request"
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert table["coverage"]["exclusion_reasons"] == {"request_identity_mismatch": 1}


@pytest.mark.parametrize("identity", [None, "", 42, []])
def test_partly_missing_or_malformed_request_identity_is_not_a_complete_step(identity):
    rows = identified_trajectory()
    next(row for row in rows if row["event"] == "request_prepared")["request_id"] = identity
    table = build_growth_table(manifest("a"), {"run": rows}, minimum_samples=1)
    assert table["coverage"]["exclusion_reasons"] == {"invalid_request_identity": 1}


def test_identified_and_legacy_unidentified_valid_histories_produce_same_estimates():
    identified = identified_trajectory()
    legacy = [{key: value for key, value in row.items() if key != "request_id"} for row in identified]
    first = build_growth_table(manifest("a"), {"run": identified}, minimum_samples=1)
    second = build_growth_table(manifest("a"), {"run": legacy}, minimum_samples=1)
    assert first["estimates"] == second["estimates"]
    assert first["coverage"] == second["coverage"]


def test_loader_rejects_missing_reason_before_runtime_lookup_can_fail():
    table = build_growth_table(manifest("a"), {"run": trajectory("a", [1, 2])})
    del table["estimates"]["longqa"]["initial"]["reason"]
    with pytest.raises(ValueError, match="invalid context estimate"):
        GrowthEstimator(table)


@pytest.mark.parametrize("step", ["0", "01", "-1", "1.0", 1])
def test_loader_rejects_unreachable_or_ambiguous_step_keys(step):
    table = build_growth_table(manifest("a"), {"run": trajectory("a", [1, 2])})
    table["estimates"]["longqa"]["steps"][step] = table["estimates"]["longqa"]["steps"]["1"]
    with pytest.raises(ValueError, match="growth step key"):
        GrowthEstimator(table)
