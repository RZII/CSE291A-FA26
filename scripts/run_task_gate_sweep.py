"""Prepare or run a closed-loop task-gate budget sweep on development tasks."""

import argparse
import json
import random
import subprocess
import sys
from pathlib import Path


def build_plan(args) -> list[dict]:
    variants = [None, *args.budgets]
    cells = [(budget, repeat) for budget in variants for repeat in range(1, args.repeats + 1)]
    random.Random(args.order_seed).shuffle(cells)
    plan = []
    for budget, repeat in cells:
        name = f"baseline-r{repeat}" if budget is None else f"budget-{budget}-r{repeat}"
        command = [
            sys.executable, "-m", "agent.runner", *args.specs,
            "--agents", str(args.agents), "--seed", str(args.task_seed),
            "--config", str(args.config), "--out", str(args.out / name),
        ]
        for override in args.set:
            command.extend(["--set", override])
        if budget is not None:
            command.extend([
                "--task-gate-budget", str(budget),
                "--task-gate-growth-tokens", str(args.growth_tokens),
                "--task-gate-tokenizer-url", args.tokenizer_url,
            ])
        plan.append({"name": name, "budget": budget, "repeat": repeat, "command": command})
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("specs", nargs="+", help="development tasks, e.g. gsm8k:0-9")
    parser.add_argument("--out", type=Path, required=True, help="new sweep directory")
    parser.add_argument("--budgets", type=int, nargs="+", required=True)
    parser.add_argument("--growth-tokens", type=int, required=True)
    parser.add_argument("--tokenizer-url", required=True)
    parser.add_argument("--agents", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--task-seed", type=int, default=0)
    parser.add_argument("--order-seed", type=int, default=0)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--set", action="append", default=[])
    parser.add_argument("--execute", action="store_true", help="actually run; without this only print the plan")
    args = parser.parse_args()
    if args.agents < 1 or args.repeats < 1 or args.growth_tokens < 0:
        parser.error("agents and repeats must be positive; growth-tokens must be non-negative")
    if any(budget <= 0 for budget in args.budgets) or len(set(args.budgets)) != len(args.budgets):
        parser.error("budgets must be distinct positive integers")
    args.out = args.out.resolve()
    plan = build_plan(args)
    if not args.execute:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n")
    for cell in plan:
        print(f"Running {cell['name']}", flush=True)
        subprocess.run(cell["command"], check=True)


if __name__ == "__main__":
    main()
