import argparse
import json

from scripts.run_task_gate_sweep import build_plan, main


def test_sweep_has_paired_baseline_and_budgets_with_same_workload(tmp_path):
    args = argparse.Namespace(
        budgets=[20, 40], repeats=2, order_seed=9, task_seed=4,
        specs=["gsm8k:0-2"], agents=3, config="config.toml", out=tmp_path,
        set=["llm.base_url=http://test"], growth_tokens=5, tokenizer_url="http://test",
    )
    plan = build_plan(args)
    assert len(plan) == 6
    assert [row["name"] for row in plan] == [row["name"] for row in build_plan(args)]
    assert {row["name"] for row in plan} == {
        "baseline-r1", "baseline-r2", "budget-20-r1", "budget-20-r2",
        "budget-40-r1", "budget-40-r2",
    }
    for row in plan:
        command = row["command"]
        assert command[command.index("--seed") + 1] == "4"
        assert "gsm8k:0-2" in command
        assert ("--task-gate-budget" in command) == (row["budget"] is not None)


def test_sweep_preview_does_not_run_or_create_files(monkeypatch, tmp_path, capsys):
    out = tmp_path / "sweep"
    monkeypatch.setattr("sys.argv", [
        "sweep", "gsm8k:0-2", "--out", str(out), "--budgets", "20",
        "--growth-tokens", "5", "--tokenizer-url", "http://test", "--repeats", "1",
    ])
    main()
    assert len(json.loads(capsys.readouterr().out)) == 2
    assert not out.exists()
