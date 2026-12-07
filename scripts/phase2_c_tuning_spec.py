"""Derive C's tuning spec from D's pinned development spec (team plan §6, §8 C-3).

Tuning must replay D's fixed-K baseline on the same runtime: same seed, mixed light/queued scenarios, KV grid,
[split] and pins. The output copies D's development spec and changes only four things:
  1. drops the short/long scenarios (tuning uses the paired mixed light and queued conditions only);
  2. sets pins.project_commit to this checkout's HEAD (A/B integration advances the code; every other pin must
     still equal the baseline's, which `phase2_experiment plan` checks);
  3. adds [selections].baseline, D's `phase2_selection baselines` output;
  4. adds [components] for A's task gate and B's adaptive K, with B's extra controller settings frozen.
Run it on the instance, in the committed checkout that will run the tuning, after A and B are on that commit.

Before writing, it also refuses what D's tools would only reject later: a development spec that did not produce
D's development plan, a baseline selected from another plan, an agent config, Python or OS that differs from D's
development runs (phase2_selection compares them after all 36 runs), tracked uncommitted changes (`run` refuses
them after the approval), and components that fail D's run-time check.
"""

import argparse
import importlib
import inspect
import json
import platform
import re
import tomllib
from dataclasses import asdict
from pathlib import Path

from agent.config import load_config
from agent.growth import GrowthEstimator
from scripts.phase2_plan import Blocked, checked_plan, file_hash, make_design, read_json
from scripts.phase2_runtime import ROOT, command, component_refs

TUNING_RATES = {"light", "queued"}
# B's AdaptiveKController settings outside the plan's six-group grid, frozen at B's defaults (role_b/README.md).
ADAPTIVE_K_CONFIG = {"long_context_tokens": 8192, "min_long_samples": 5, "consecutive_windows": 2}
WORKING_SET_GATE = "agent.working_set_gate:WorkingSetGate"


def reference(path: Path) -> dict:
    path = path.resolve()
    return {"path": str(path), "sha256": file_hash(path)}


def component(factory: str, **extra) -> dict:
    """A production component record in D's format; path and SHA256 come from the factory's source file."""
    module, name = factory.split(":", 1)
    source = Path(inspect.getfile(getattr(importlib.import_module(module), name)))
    return {"kind": "production", "factory": factory, **reference(source), **extra}


def clean_head() -> str:
    """This checkout's commit. D's `run` refuses tracked modifications, so refuse them before any approval."""
    if command("git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"):
        raise Blocked("commit or stash tracked changes first: D's run needs a clean checkout at pins.project_commit")
    return command("git", "-C", str(ROOT), "rev-parse", "HEAD")


def replay_agent_config(design: dict) -> dict:
    """The effective agent config a run records, computed as in phase2_experiment.run_attempt."""
    overrides = [f"{key}={json.dumps(value)}" for key, value in design["agent"].items()]
    config = asdict(load_config(overrides=overrides + [f"llm.read_timeout_s={design['resource']['network_timeout_s']}"]))
    config["llm"].pop("base_url")
    return json.loads(json.dumps(config))


def check_replay(development_spec: Path, development_out: Path, baseline: Path) -> None:
    """Refuse now what phase2_selection would only refuse after the 36 tuning runs."""
    plan_path = development_out / "plan.json"
    plan = read_json(plan_path)
    try:
        checked_plan(make_design(development_spec, "development"), plan)
    except Blocked as error:
        raise Blocked("--development-spec does not reproduce D's development plan in --development-out "
                      "(wrong spec, or data/planner changed since the baseline)") from error
    if read_json(baseline).get("inputs", {}).get("development_plan_sha256") != file_hash(plan_path):
        raise Blocked("--baseline was not selected from the runs in --development-out")
    design = plan["design"]
    here = {"agent_config": replay_agent_config(design), "python": platform.python_version(), "os": platform.platform()}
    jobs = read_json(development_out / "matrix-state.json")["jobs"]
    checked = 0
    for job in design["jobs"]:
        state = jobs.get(job["job_id"], {})
        if job["mix"] != "mixed" or state.get("state") != "completed":
            continue
        recorded = read_json(development_out / state["attempt"] / "effective.json")["comparison"]
        there = {"agent_config": recorded["agent_config"],
                 "python": recorded["environment"]["python"], "os": recorded["environment"]["os"]}
        differs = sorted(key for key in here if here[key] != there[key])
        if differs:
            raise Blocked(f"this checkout differs from D's development run {job['job_id']} in {differs}: "
                          f"phase2_selection would refuse the tuning runs")
        checked += 1
    if not checked:
        raise Blocked("--development-out has no completed mixed development runs")


def tuning_spec(development_spec: Path, baseline: Path, task_gate: str, adaptive_k: str,
                task_gate_inputs: dict[str, Path]) -> dict:
    spec = tomllib.loads(development_spec.read_text(encoding="utf-8"))
    if not spec.get("pins") or not spec.get("split") or {"selections", "components"} & spec.keys():
        raise Blocked("--development-spec must be D's pinned development spec: [split] and [pins], "
                      "no [selections] or [components]")
    scenarios = {name: row for name, row in spec.get("scenario", {}).items()
                 if row["mix"] == "mixed" and row["arrival_rate"] in TUNING_RATES}
    if len(scenarios) != 2 or {row["arrival_rate"] for row in scenarios.values()} != TUNING_RATES:
        raise Blocked("the development spec needs exactly one mixed-light and one mixed-queued scenario")
    if task_gate == WORKING_SET_GATE:
        growth_path = task_gate_inputs.get("growth_table_path")
        if growth_path is None:
            raise Blocked("A's WorkingSetGate requires --task-gate-input growth_table_path=<formal development table>")
        growth = GrowthEstimator.load(growth_path).table
        if growth.get("manifest_frozen") is not True or growth.get("pilot_only") is not False:
            raise Blocked("A's tuning growth table must use a frozen development manifest, not a historical pilot")
        expected_manifest = spec["split"].get("development", {}).get("sha256")
        if not expected_manifest or growth.get("manifest_sha256") != expected_manifest:
            raise Blocked("A's growth table was fitted on a different frozen development manifest")
    return spec | {
        "scenario": scenarios,
        "pins": spec["pins"] | {"project_commit": clean_head()},
        "selections": {"baseline": reference(baseline)},
        "components": {
            "task_gate": component(task_gate, inputs={k: reference(v) for k, v in task_gate_inputs.items()}),
            "adaptive_k": component(adaptive_k, config=dict(ADAPTIVE_K_CONFIG)),
        },
    }


def toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def toml_value(value) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{toml_key(k)} = {toml_value(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)  # str, int, float, bool read back unchanged


def toml_text(table: dict, path: tuple = ()) -> str:
    """TOML that tomllib parses back to `table`: plain keys first, then one [section] per nested table."""
    plain = {k: v for k, v in table.items() if not isinstance(v, dict)}
    nested = {k: v for k, v in table.items() if isinstance(v, dict)}
    lines = [f"[{'.'.join(map(toml_key, path))}]"] if path and (plain or not nested) else []
    lines += [f"{toml_key(k)} = {toml_value(v)}" for k, v in plain.items()]
    blocks = ["".join(line + "\n" for line in lines)] if lines else []
    blocks += [toml_text(value, path + (key,)) for key, value in nested.items()]
    return "\n".join(blocks)


def checked_toml(spec: dict) -> str:
    text = toml_text(spec)
    if tomllib.loads(text) != spec:  # e.g. control characters TOML strings cannot hold
        raise Blocked("the spec has values the TOML writer cannot reproduce exactly")
    return text


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--development-spec", type=Path, required=True,
                     help="the pinned spec D ran the development baseline with")
    cli.add_argument("--development-out", type=Path, required=True,
                     help="D's development results directory (plan.json, matrix-state.json, runs/)")
    cli.add_argument("--baseline", type=Path, required=True, help="D's `phase2_selection baselines` output")
    cli.add_argument("--task-gate", required=True, metavar="MODULE:FACTORY", help="A's production task gate")
    cli.add_argument("--task-gate-input", action="append", default=[], metavar="NAME=PATH",
                     help="a file passed to A's factory as argument NAME, e.g. B's growth table; repeatable")
    cli.add_argument("--adaptive-k", default="agent.adaptive_k:AdaptiveKController", metavar="MODULE:FACTORY")
    cli.add_argument("--out", type=Path, required=True, help="new tuning spec, next to --development-spec")
    args = cli.parse_args()
    try:
        if args.out.resolve().parent != args.development_spec.resolve().parent:
            raise Blocked("write --out next to --development-spec: copied [split] and pins paths stay verbatim")
        pairs = [item.partition("=") for item in args.task_gate_input]
        if any(not name or not sep or not path for name, sep, path in pairs):
            raise Blocked("--task-gate-input takes NAME=PATH")
        check_replay(args.development_spec, args.development_out, args.baseline)
        spec = tuning_spec(args.development_spec, args.baseline, args.task_gate, args.adaptive_k,
                           {name: Path(path) for name, _, path in pairs})
        component_refs(spec, args.out.resolve().parent, {"agentgate"})  # D's run-time check, before any approval
        text = (f"# C tuning spec generated by scripts.phase2_c_tuning_spec from {args.development_spec.name}\n"
                f"# (sha256 {file_hash(args.development_spec)}). Regenerate rather than edit.\n\n" + checked_toml(spec))
        with args.out.open("x", encoding="utf-8") as out:
            out.write(text)
        print(args.out)
    except (OSError, ValueError, KeyError, ImportError, AttributeError, TypeError) as error:
        cli.exit(2, f"blocked: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
