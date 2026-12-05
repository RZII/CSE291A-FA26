"""Role C tuning preparation (team plan §6, §8 C-2), checked with mock results only:
the shared workload is a valid development matrix for D, the tuning grid is the plan's six groups,
D's §6.3 rule behaves at its boundaries, and the record table shows what the rule decided."""

import csv
import json
import tomllib
from collections import Counter
from pathlib import Path

import pytest

from scripts.phase2_c_table import mock_evidence, render
from scripts.phase2_plan import file_hash, make_design, write_json
from scripts.phase2_selection import check_candidates

ROOT = Path(__file__).resolve().parent.parent
WORKLOAD = ROOT / "experiments" / "phase2_c_workload.toml"
ROLE_C = ROOT / "role_c"


def staged_split(tmp_path: Path) -> str:
    """C's manifests copied into tmp_path with the audit approved (D refuses the draft); returns a [split] table."""
    lines = ["[split]"]
    for name in ("development", "test", "audit"):
        value = json.loads((ROLE_C / f"{name}.json").read_text())
        if name == "audit":
            value["approved"] = True
        write_json(tmp_path / f"{name}.json", value)
        lines.append(f'{name} = {{ path = "{name}.json", sha256 = "{file_hash(tmp_path / f"{name}.json")}" }}')
    return "\n".join(lines) + "\n"


def development_design(tmp_path: Path) -> dict:
    spec = tmp_path / "development.toml"
    spec.write_text(WORKLOAD.read_text() + "\n" + staged_split(tmp_path))
    return make_design(spec, "development")


def test_workload_is_a_development_matrix_on_c_manifests(tmp_path):
    design = development_design(tmp_path)
    assert design["partition"] == "development"
    assert len(design["jobs"]) == 6 * 9 * 3  # scenarios x (3 FIFO K + 3 K x 2 KV budgets) x repeats
    development = {row["task_id"] for row in json.loads((ROLE_C / "development.json").read_text())["tasks"]}
    mixed = {tuple(row["task_id"] for row in trace["tasks"])
             for name, trace in design["traces"].items() if name.startswith("mixed-")}
    assert len(mixed) == 1  # light and queued, every repeat: the same tasks
    (tasks,) = mixed
    assert set(tasks) <= development
    assert Counter(task.split("-")[0] for task in tasks) == {"gsm8k": 5, "hotpotqa": 5, "longqa": 10}


def test_derived_tuning_spec_replays_development_traces_with_the_plan_six_groups(tmp_path):
    development = development_design(tmp_path)
    kv = {"profile": "kv-k2-b49152-m256-h900", "group": "kv", "k": 2,
          "parameters": {"kv_budget": 49152, "kv_margin_tokens": 256, "kv_headroom": 0.9}}
    split = tomllib.loads(staged_split(tmp_path))["split"]
    write_json(tmp_path / "baseline.json", {  # stands in for D's GPU baseline selection
        "status": "selected", "stage": "development", "mode": "gpu", "candidates": {"mock": {}}, "inputs": {"mock": 1},
        "development_split": split["development"],
        "control": {key: development[key] for key in ("resource", "agent", "pins", "data_sha256")},
        "fifo": {"profile": "fifo-k2", "group": "fifo", "k": 2, "parameters": {}}, "kv": kv})
    # The README recipe: the workload without its short/long scenarios, plus [split] and D's selection.
    text = WORKLOAD.read_text()
    kept = text[:text.index("[scenario.short-light]")] + text[text.index("[scenario.mixed-light]"):]
    spec = tmp_path / "tuning.toml"
    spec.write_text(kept + "\n" + staged_split(tmp_path) + "[selections]\n"
                    f'baseline = {{ path = "baseline.json", sha256 = "{file_hash(tmp_path / "baseline.json")}" }}\n')

    tuning = make_design(spec, "tuning")
    assert len(tuning["jobs"]) == 6 * 2 * 3
    assert tuning["traces"] == {k: v for k, v in development["traces"].items() if k.startswith("mixed-")}
    profiles = {job["profile"]: job for job in tuning["jobs"]}
    assert sorted(profiles) == [f"agentgate-b{b}-r{r}" for b in (32768, 49152, 65536) for r in (1, 2)]
    for name, job in profiles.items():
        params = job["parameters"]
        assert (params["reuse_low"], params["reuse_high"]) == ((0.4, 0.7) if name.endswith("r1") else (0.6, 0.85))
        assert job["k"] == 2  # initial K
        assert params | kv["parameters"] == params  # D's selected request budget
        assert (params["min_k"], params["max_k"], params["window_requests"]) == (1, 4, 20)


# ---- §6.3 at its boundaries: plan-size runs with 10 long tasks, three runs per arrival rate ----

FIXED = dict(correct=[15, 15, 15], long_timeouts=[1, 0, 1], p95=[40.0, 40.0, 40.0], cps=[0.010] * 3)


def cell(budget=32768, pair=1, light=None, queued=None):
    def runs(correct, long_timeouts, p95, cps):
        return [{"correct": c, "timeout": t, "long_timeout_rate": t / 10, "short_success_p95": p, "correct_per_s": s}
                for c, t, p, s in zip(correct, long_timeouts, p95, cps)]

    profile = {"profile": f"agentgate-b{budget}-r{pair}", "group": "agentgate", "k": 2,
               "parameters": {"working_set_budget": budget, "reuse_low": (0.4, 0.6)[pair - 1]}}
    return {"profile": profile, "rates": {"light": runs(**FIXED | (light or {})),
                                          "queued": runs(**FIXED | (queued or {}))}}


@pytest.mark.parametrize("queued, passed", [
    ({}, True),                                                 # identical to the baseline
    ({"long_timeouts": [1, 1, 1]}, True),                       # one more long timeout in 30 tasks: +3.3pp
    ({"long_timeouts": [2, 1, 1]}, False),                      # two more: +6.7pp > +5pp
    ({"p95": [44.0, 44.0, 44.0]}, True),                        # exactly 1.10x
    ({"p95": [44.0, 44.0, 44.1]}, False),
    ({"correct": [15, 15, 14], "cps": [0.02] * 3}, False),      # one fewer correct loses even when much faster
    ({"p95": [40.0, None, 40.0]}, False),                       # a run with no successful short task
])
def test_rule_boundaries_and_both_rates_required(queued, passed):
    result = check_candidates({"c": cell(queued=queued)}, cell())
    assert result["checks"]["c"]["light"]["passed"] is True
    assert result["checks"]["c"]["queued"]["passed"] is passed
    assert result["status"] == ("eligible" if passed else "no-eligible-candidate")
    assert result["chosen"] == (cell()["profile"] if passed else None)


def test_ties_follow_plan_order_and_rates_weigh_equally():
    grid = {f"{b}-{p}": cell(b, p) for b in (65536, 49152, 32768) for p in (2, 1)}  # reverse insertion order
    assert check_candidates(grid, cell())["chosen"]["profile"] == "agentgate-b32768-r1"
    grid["32768-1"] = cell(32768, 1, queued={"correct": [14, 14, 14]})
    assert check_candidates(grid, cell())["chosen"]["profile"] == "agentgate-b32768-r2"
    even = cell(32768, 1, light={"cps": [0.019] * 3}, queued={"cps": [0.019] * 3})
    for fast in ("light", "queued"):  # mean (0.030 + 0.010) / 2 = 0.020 beats 0.019 only with equal weights
        uneven = cell(65536, 2, **{fast: {"cps": [0.030] * 3}})
        assert check_candidates({"u": uneven, "e": even}, cell())["chosen"] == uneven["profile"]


# ---- record table ----

def test_table_shows_d_decision_and_every_run(tmp_path):
    baseline, tuning = mock_evidence()
    markdown, rows = render(baseline, tuning, mock=True)
    assert tuning["chosen"]["profile"] == "agentgate-b49152-r1"  # passes both rates; b32768-r2 is faster but fails
    sections = dict(zip(("summary", "light", "queued"), markdown.split("\n## ")[1:]))

    def parse(section):
        return {line.split(" | ")[0][2:]: line.split(" | ")[1:] for line in sections[section].splitlines()
                if line.startswith("| ") and not line.startswith("| 组")}

    summary = parse("summary")
    assert [name for name, cells in summary.items() if "**选中**" in cells[-1]] == ["agentgate-b49152-r1"]
    for name, checks in tuning["checks"].items():
        assert summary[name][2:4] == ["✓" if checks[rate]["passed"] else "✗" for rate in ("light", "queued")]
    for rate in ("light", "queued"):
        table = parse(rate)
        assert list(table)[0] == "fifo-k2" and table["fifo-k2"][-1] == "（对照） |"
        for name, checks in tuning["checks"].items():
            assert table[name][-1][0] == ("✓" if checks[rate]["passed"] else "✗")
    assert "✗ 缺失 short_success_p95" in markdown and "— [41.0, —, 41.0]" in markdown
    assert len(rows) == 7 * 2 * 3  # baseline + six groups, two rates, three runs
    assert Counter(row["profile"] for row in rows)["fifo-k2"] == 6

    with pytest.raises(ValueError, match="fixed-K"):
        render(baseline | {"fifo": {"profile": "fifo-k4"}}, tuning)
    with pytest.raises(ValueError, match="--tuning needs"):
        render(tuning, baseline)  # arguments swapped
    edited = json.loads(json.dumps(baseline))
    edited["candidates"]["fifo-k2"]["rates"]["queued"][0]["short_success_p95"] += 5
    with pytest.raises(ValueError, match="rows differ"):
        render(edited, tuning)


def test_table_cli_writes_markdown_and_csv(tmp_path, monkeypatch):
    from scripts import phase2_c_table

    monkeypatch.setattr("sys.argv", ["phase2_c_table", "--mock", "--out", str(tmp_path)])
    assert phase2_c_table.main() == 0
    assert (tmp_path / "tuning_table.md").read_text().startswith("# AgentGate 调参记录表")
    with open(tmp_path / "tuning_table.csv", newline="") as f:
        assert len(list(csv.DictReader(f))) == 42
