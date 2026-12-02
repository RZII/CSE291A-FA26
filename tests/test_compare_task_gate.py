import json

import pytest

from scripts.compare_task_gate import aggregate, compare


def write_run(path, budget=None):
    path.mkdir()
    files = {
        "config.json": {
            "agents": 2, "seed": 0,
            "task_gate": None if budget is None else {
                "budget": budget, "growth_tokens": 10, "tokenizer_url": "http://localhost:8080",
            },
        },
        "task_manifest.json": [{"id": "a", "type": "short"}, {"id": "b", "type": "long"}],
        "run_complete.json": {"task_count": 2, "wall_seconds": 10},
    }
    for name, value in files.items():
        (path / name).write_text(json.dumps(value))
    lifecycle = [
        {"event": "arrival", "task_id": "a", "ts": 1},
        {"event": "arrival", "task_id": "b", "ts": 2},
        {"event": "result", "task_id": "a", "ts": 3, "status": "answered", "correct": True},
        {"event": "result", "task_id": "b", "ts": 8, "status": "error", "correct": False},
    ]
    (path / "task_lifecycle.jsonl").write_text("".join(json.dumps(e) + "\n" for e in lifecycle))
    if budget is not None:
        gate = [
            {"event": "queued", "task_id": "a", "ts": 1},
            {"event": "admitted", "task_id": "a", "ts": 1},
            {"event": "queued", "task_id": "b", "ts": 2},
            {"event": "admitted", "task_id": "b", "ts": 5},
        ]
        (path / "task_gate.jsonl").write_text("".join(json.dumps(e) + "\n" for e in gate))
    return path


def test_compare_uses_complete_paired_runs(tmp_path):
    baseline = write_run(tmp_path / "baseline")
    gated = write_run(tmp_path / "gated", 50)
    rows = compare([baseline, gated])
    assert rows[0]["correct_per_minute"] == 6
    assert rows[1]["budget"] == 50
    assert rows[1]["mean_gate_wait_seconds"] == 1.5
    assert rows[1]["by_type"]["short"]["correct_task_latency_p95_seconds"] == 2
    assert rows[1]["by_type"]["long"]["correct_task_latency_p95_seconds"] is None
    summary = aggregate(rows)
    assert summary[1]["mean_correct_per_minute"] == 6
    assert summary[1]["by_type"]["long"]["mean_correct_task_p95_seconds"] is None


def test_comparison_rejects_mismatched_tasks_and_incomplete_runs(tmp_path):
    baseline = write_run(tmp_path / "baseline")
    gated = write_run(tmp_path / "gated", 50)
    (gated / "task_manifest.json").write_text(json.dumps([{"id": "x", "type": "short"}]))
    with pytest.raises(ValueError, match="incomplete"):
        compare([baseline, gated])
    (gated / "run_complete.json").write_text(json.dumps({"task_count": 1, "wall_seconds": 10}))
    with pytest.raises(ValueError, match="do not match"):
        compare([baseline, gated])


def test_comparison_rejects_different_task_order(tmp_path):
    baseline = write_run(tmp_path / "baseline")
    gated = write_run(tmp_path / "gated", 50)
    manifest = json.loads((gated / "task_manifest.json").read_text())
    (gated / "task_manifest.json").write_text(json.dumps(list(reversed(manifest))))
    with pytest.raises(ValueError, match="task manifest or task order differs"):
        compare([baseline, gated])
