"""C's AgentGate tuning record table (team plan §6, §8 C-2), rendered from D's selection evidence.

    uv run python -m scripts.phase2_selection baselines --development DEV --output B.json          # D
    uv run python -m scripts.phase2_selection tuning --development DEV --tuning TUNE --output T.json
    uv run python -m scripts.phase2_c_table --baseline B.json --tuning T.json --out role_c/tuning
    uv run python -m scripts.phase2_c_table --mock --out DIR    # made-up runs: checks the pipeline only

Writes tuning_table.md (per arrival rate, each cell = 3-run mean [each run]) and tuning_table.csv (one row per
run). The pass/fail marks and the choice come from D's check_candidates; this script only displays them.
"""
from __future__ import annotations

import argparse
import csv
import math
import statistics
from pathlib import Path

from scripts.phase2_plan import read_json
from scripts.phase2_selection import RATES, check_candidates

COLUMNS = [  # row key, header, format of the 3-run mean, format of each run
    ("correct", "答对", "{:.1f}", "{:.0f}"),
    ("timeout", "超时", "{:.1f}", "{:.0f}"),
    ("long_timeout_rate", "长任务超时率", "{:.1%}", "{:.0%}"),
    ("short_correct", "短任务答对", "{:.1f}", "{:.0f}"),
    ("short_timeout_rate", "短任务超时率", "{:.1%}", "{:.0%}"),
    ("short_success_p95", "短任务成功 p95 (s)", "{:.1f}", "{:.1f}"),
    ("correct_per_s", "答对吞吐 (/s)", "{:.5f}", "{:.5f}"),
    ("feedback_windows", "有效反馈窗口", "{:.1f}", "{:.0f}"),
    ("k_changes", "K 变化", "{:.1f}", "{:.0f}"),
    ("cost_estimate_usd", "费用 ($)", "{:.2f}", "{:.2f}"),
]
PARAMETERS = ("working_set_budget", "reuse_low", "reuse_high")
CSV_FIELDS = (["profile", "group", *PARAMETERS, "arrival_rate", "replicate", "offered", "completed", "failed"]
              + [key for key, *_ in COLUMNS] + ["artifact", "summary_sha256"])
RULE = ("每档到达率取 3 轮均值，与固定 K 基线比：答对数不少于基线、长任务超时率最多高 5 个百分点、短任务成功 p95 "
        "最多高 10%；缺失值判不达标。两档都达标的组里选两档平均答对吞吐最高的；并列按工作集上限、低阈值从小到大。")


def cell_text(rows: list[dict], key: str, mean_format: str, run_format: str) -> str:
    values = [row.get(key) for row in rows]
    runs = ", ".join("—" if v is None else run_format.format(v) for v in values)
    mean = "—" if None in values else mean_format.format(statistics.fmean(values))
    return f"{mean} [{runs}]"


def verdict(check: dict | None) -> str:
    if check is None:
        return "（对照）"
    if "missing" in check:
        return "✗ 缺失 " + ", ".join(check["missing"])
    ratio = check["short_success_p95_s"] / check["fixed_short_success_p95_s"]
    return (("✓" if check["passed"] else "✗") + f" Δ答对 {check['correct_delta']:+.2f}，"
            f"Δ长超时 {check['long_timeout_rate_delta'] * 100:+.1f}pp，p95 ×{ratio:.2f}")


def total_cost(cell: dict) -> str:
    costs = [row.get("cost_estimate_usd") for rate in RATES for row in cell["rates"][rate]]
    return "—" if None in costs else f"{sum(costs):.2f}"


def render(baseline: dict, tuning: dict, *, mock: bool = False) -> tuple[str, list[dict]]:
    if tuning.get("stage") != "tuning" or "fifo" not in baseline:
        raise ValueError("--tuning needs `phase2_selection tuning` evidence, --baseline the `baselines` evidence")
    fixed_profile = tuning["baseline"]
    if (baseline["fifo"] != fixed_profile or baseline["inputs"]["development_plan_sha256"]
            != tuning["inputs"]["development_plan_sha256"]):
        raise ValueError("baseline evidence is not the fixed-K selection this tuning evidence compared against")
    fixed = baseline["candidates"][fixed_profile["profile"]]
    for rate in RATES:  # the baseline rows shown must be the ones D's checks compared against
        p95s = [row["short_success_p95"] for row in fixed["rates"][rate]]
        for check in tuning["checks"].values():
            used = check[rate].get("fixed_short_success_p95_s")
            if used is not None and (None in p95s or not math.isclose(used, statistics.fmean(p95s))):
                raise ValueError(f"baseline evidence rows differ from those the tuning checks used ({rate})")
    candidates = sorted(tuning["candidates"].values(),
                        key=lambda c: (c["profile"]["parameters"]["working_set_budget"],
                                       c["profile"]["parameters"]["reuse_low"]))
    chosen = (tuning.get("chosen") or {}).get("profile")
    outcome = (f"选中 `{chosen}`" if chosen else "没有组合在两档到达率下都达标，不硬选（§6.3 第 3 条）")
    lines = ["# AgentGate 调参记录表（团队计划 §6）", ""]
    if mock:
        lines += ["**模拟数据：只用来检查表格和选择规则，不能用来确定参数（§8 成员 C）。**", ""]
    lines += [f"- 结果：`{tuning['status']}`，{outcome}",
              f"- 对照：D 在开发集选出的固定 K 基线 `{fixed_profile['profile']}`",
              f"- 规则（§6.3，D 的 `check_candidates`）：{RULE}",
              "- 每格是 3 轮均值 [每轮原始值]；`—` 表示无法计算，不当作 0。每轮原始值也在 `tuning_table.csv`。",
              f"- 证据：development plan `{tuning['inputs']['development_plan_sha256'][:12]}`，"
              f"tuning plan `{tuning['inputs'].get('tuning_plan_sha256', '—')[:12]}`", "",
              "## 汇总", "",
              "| 组 | 工作集上限 | 阈值 低/高 | light | queued | 两档平均答对吞吐 (/s) | 费用合计 ($) | |",
              "|---|---:|---|---|---|---:|---:|---|"]
    for cell in candidates:
        name, params = cell["profile"]["profile"], cell["profile"]["parameters"]
        checks = tuning["checks"][name]
        throughput = statistics.fmean(statistics.fmean(row["correct_per_s"] for row in cell["rates"][rate])
                                      for rate in RATES)
        lines.append(f"| {name} | {params['working_set_budget']} | {params['reuse_low']}/{params['reuse_high']} | "
                     + " | ".join("✓" if checks[rate]["passed"] else "✗" for rate in RATES)
                     + f" | {throughput:.5f} | {total_cost(cell)} | {'**选中**' if name == chosen else ''} |")
    for rate in RATES:
        lines += ["", f"## {rate}", "",
                  "| 组 | " + " | ".join(header for _, header, *_ in COLUMNS) + " | 相对基线 |",
                  "|---|" + "---:|" * len(COLUMNS) + "---|"]
        for cell in [fixed, *candidates]:
            name = cell["profile"]["profile"]
            rows = sorted(cell["rates"][rate], key=lambda row: row["replicate"])
            check = None if cell is fixed else tuning["checks"][name][rate]
            texts = [cell_text(rows, key, mean, run) for key, _, mean, run in COLUMNS]
            lines.append("| " + " | ".join([name, *texts, verdict(check)]) + " |")
    table = [{"profile": cell["profile"]["profile"], "group": cell["profile"]["group"],
              **{key: cell["profile"]["parameters"].get(key) for key in PARAMETERS},
              "arrival_rate": rate, **{key: row.get(key) for key in CSV_FIELDS if key in row}}
             for cell in [fixed, *candidates] for rate in RATES
             for row in sorted(cell["rates"][rate], key=lambda row: row["replicate"])]
    return "\n".join(lines) + "\n", table


def mock_evidence() -> tuple[dict, dict]:
    """Made-up plan-size runs (5 + 5 short, 10 long per run) where each §6.3 outcome happens once."""
    # rate: (correct, long timeouts, short p95 s per run, makespan s); runs 2 and 3 vary by fixed offsets
    numbers = {
        "fifo-k2": {"light": (15, 0, 40, 1100), "queued": (13, 2, 80, 900)},
        "agentgate-b32768-r1": {"light": (15, 0, 41, 1090), "queued": (14, 2, 84, 820)},     # passes
        "agentgate-b32768-r2": {"light": (15, 0, 40, 1080), "queued": (12, 2, 70, 600)},     # fastest, fewer correct
        "agentgate-b49152-r1": {"light": (16, 0, 40, 1070), "queued": (14, 1, 83, 760)},     # passes, best
        "agentgate-b49152-r2": {"light": (15, 0, 41, 1100), "queued": (14, 3, 80, 800)},     # long timeouts +10pp
        "agentgate-b65536-r1": {"light": (15, 0, 42, 1100), "queued": (14, 2, 95, 780)},     # short p95 x1.19
        "agentgate-b65536-r2": {"light": (15, 0, (41, None, 41), 1100), "queued": (14, 2, 84, 800)},  # run w/o short success
    }

    def runs(adaptive, correct, long_timeouts, p95, makespan):
        rows = []
        for i, (extra, p) in enumerate(zip((0, 1, 0), p95 if isinstance(p95, tuple) else (p95, p95 + 2, p95 + 1))):
            short_correct = 0 if p is None else correct + extra - 7  # 7 long tasks answered correctly
            rows.append({"offered": 20, "completed": 20 - long_timeouts - (10 if p is None else 0), "failed": 0,
                         "correct": 7 + short_correct, "timeout": long_timeouts + (10 if p is None else 0),
                         "long_timeout_rate": long_timeouts / 10, "short_correct": short_correct,
                         "short_correctness": short_correct / 10, "short_timeout_rate": 1.0 if p is None else 0.0,
                         "short_success_p95": p, "correct_per_s": (7 + short_correct) / (makespan + 10 * i),
                         "feedback_windows": 5 if adaptive else None, "k_changes": 1 if adaptive else None,
                         "cost_estimate_usd": (makespan + 10 * i) / 3600 * 0.98, "replicate": i,
                         "artifact": "mock", "summary_sha256": "mock"})
        return rows

    cells = {}
    for name, by_rate in numbers.items():
        if name.startswith("fifo"):
            profile = {"profile": name, "group": "fifo", "k": 2, "parameters": {}}
        else:
            budget, pair = int(name.split("-b")[1].split("-r")[0]), int(name[-1])
            low, high = ((0.4, 0.7), (0.6, 0.85))[pair - 1]
            profile = {"profile": name, "group": "agentgate", "k": 2,
                       "parameters": {"working_set_budget": budget, "reuse_low": low, "reuse_high": high,
                                      "min_k": 1, "max_k": 4, "window_requests": 20}}
        cells[name] = {"profile": profile,
                       "rates": {rate: runs(profile["group"] != "fifo", *by_rate[rate]) for rate in RATES}}
    fixed = cells.pop("fifo-k2")
    inputs = {"development_plan_sha256": "mock" * 16}
    baseline = {"status": "selected", "fifo": fixed["profile"], "candidates": {"fifo-k2": fixed}, "inputs": inputs}
    tuning = check_candidates(cells, fixed) | {
        "stage": "tuning", "baseline": fixed["profile"], "candidates": cells,
        "inputs": inputs | {"tuning_plan_sha256": "mock" * 16}}
    return baseline, tuning


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--baseline", type=Path, help="D's `phase2_selection baselines` evidence")
    cli.add_argument("--tuning", type=Path, help="`phase2_selection tuning` evidence")
    cli.add_argument("--mock", action="store_true", help="render made-up runs instead of real evidence")
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    if args.mock:
        baseline, tuning = mock_evidence()
    elif args.baseline and args.tuning:
        baseline, tuning = read_json(args.baseline), read_json(args.tuning)
    else:
        cli.error("give --baseline and --tuning, or --mock")
    try:
        markdown, table = render(baseline, tuning, mock=args.mock)
    except (KeyError, ValueError) as error:
        cli.exit(2, f"blocked: {error}\n")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "tuning_table.md").write_text(markdown, encoding="utf-8")
    with open(args.out / "tuning_table.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(table)
    print(f"{tuning['status']}: {(tuning.get('chosen') or {}).get('profile')} -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
