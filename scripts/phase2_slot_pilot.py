"""Prepare a slot pilot on the development split, using this host's actual pins.

Default (no --arms, no --scenario): three K=1 arms on the tasks and arrival times of D's formal tuning plan.
  fifo-k1               baseline: shared KV pool, 8 slots
  fifo-k1-split3        server change only: 3 slots, each with its own KV, no eager idle-slot saves
  slot-aware-k1-split3  the same server plus the slot-aware request policy (slot_policy.py)

--arms picks other arms by name: <fifo|slot-aware>-k<K>[-split3][-a<max active tasks>], for example
  fifo-k2, fifo-k1-a3, slot-aware-k2-split3, slot-aware-k1-split3-a6
--scenario NAME=MIX,RATE,INTERVAL_S,GSM8K,HOTPOTQA,LONGQA defines a workload on the development split, for example
  --scenario mixed-queued=mixed,queued,3.0,50,50,40
--seed changes which tasks are drawn and their arrival order.
--partition test draws from the held-out split instead (20 gsm8k, 20 hotpotqa, 10 longqa).

This command only verifies local runtime files and writes a spec. It never starts an instance or a model.
"""

import argparse
from pathlib import Path

from scripts.phase2_aws_prepare import collect_pins
from scripts.phase2_c_tuning_spec import checked_toml, reference
from scripts.phase2_plan import Blocked, checked_plan, file_hash, make_design, read_json
from scripts.phase2_runtime import ROOT

REFERENCE = ROOT / "results/phase2-c-tuning-20261207/tuning-plan.json"
DEVELOPMENT = ROOT / "role_c/development.json"
TEST = ROOT / "role_c/test.json"
AUDIT = ROOT / "results/phase2-d-development-20261207/effective-audit.json"


def slot_spec(pins, reference_plan=REFERENCE, development=DEVELOPMENT, split_audit=AUDIT, repeats=3,
              arms=None, scenarios=None, seed=None, partition="development"):
    """Reuse D's agent and resource settings (and, by default, D's workload) with a new host's pins."""
    original = read_json(reference_plan)
    prior = original["design"]
    checked_plan(prior, original)
    for key, path in (("development", development), ("audit", split_audit)):
        if file_hash(path) != prior["split"][key]["sha256"]:
            raise Blocked(f"slot pilot {key} input differs from D's frozen plan")
    if scenarios is None:
        scenarios = {name: value for name, value in prior["scenarios"].items() if value["mix"] == "mixed"}
    spec = {"slot_pilot": True, "seed": prior["seed"] if seed is None else seed, "order_seed": prior["order_seed"],
            "repeats": repeats, "scenario": scenarios, "resource": prior["resource"], "agent": prior["agent"],
            "pins": pins, "split": {"development": reference(development), "audit": reference(split_audit)}}
    if partition == "test":                      # held-out tasks: only after the arms are fixed on development
        spec["slot_pilot_partition"] = "test"
        spec["split"]["test"] = reference(TEST)
    return spec | ({"slot_pilot_arms": list(arms)} if arms else {})


def parse_scenario(text):
    """mixed-queued=mixed,queued,3.0,50,50,40 -> ("mixed-queued", {...})"""
    name, _, fields = text.partition("=")
    mix, rate, interval, *counts = fields.split(",")
    gsm8k, hotpotqa, longqa = map(int, counts)
    return name, {"mix": mix, "arrival_rate": rate, "interval_s": float(interval),
                  "gsm8k": gsm8k, "hotpotqa": hotpotqa, "longqa": longqa}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--llama-dir", type=Path, default=Path.home() / "llama.cpp")
    parser.add_argument("--model-file", type=Path, required=True)
    parser.add_argument("--image-id", required=True, help="actual AMI ID of the current GPU instance")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--arms", help="comma-separated arm names (default: the three K=1 arms)")
    parser.add_argument("--scenario", action="append", type=parse_scenario,
                        help="NAME=MIX,RATE,INTERVAL_S,GSM8K,HOTPOTQA,LONGQA (repeatable; default: D's two scenarios)")
    parser.add_argument("--seed", type=int, help="task draw and arrival order (default: D's seed)")
    parser.add_argument("--partition", choices=("development", "test"), default="development",
                        help="test = the held-out split; it needs --scenario because D's scenarios are sized for development")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        pins = collect_pins(args.llama_dir.resolve(), args.model_file.resolve(), args.image_id)
        spec = slot_spec(pins, repeats=args.repeats, arms=args.arms.split(",") if args.arms else None,
                         scenarios=dict(args.scenario) if args.scenario else None, seed=args.seed,
                         partition=args.partition)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("x", encoding="utf-8") as stream:
            stream.write(checked_toml(spec))
        try:
            design = make_design(args.out, "pilot")
        except (OSError, KeyError, TypeError, ValueError):
            args.out.unlink()
            raise
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(2, f"blocked: {error}\n")
    print(f"{args.out}: {len(design['jobs'])} development pilot jobs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
