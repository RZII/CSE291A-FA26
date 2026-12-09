"""Prepare the three-arm slot pilot on the development split, using this host's actual pins.

Arms (all K=1, same tasks and arrival times as D's formal tuning plan, light and queued):
  fifo-k1               baseline: shared KV pool, 8 slots
  fifo-k1-split3        server change only: 3 slots, each with its own KV, no eager idle-slot saves
  slot-aware-k1-split3  the same server plus the slot-aware request policy (slot_policy.py)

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
AUDIT = ROOT / "results/phase2-d-development-20261207/effective-audit.json"


def slot_spec(pins, reference_plan=REFERENCE, development=DEVELOPMENT, split_audit=AUDIT, repeats=3):
    """Reuse D's workload (tasks, arrival times, agent and resource settings) with a new host's pins."""
    original = read_json(reference_plan)
    prior = original["design"]
    checked_plan(prior, original)
    for key, path in (("development", development), ("audit", split_audit)):
        if file_hash(path) != prior["split"][key]["sha256"]:
            raise Blocked(f"slot pilot {key} input differs from D's frozen plan")
    scenarios = {name: value for name, value in prior["scenarios"].items() if value["mix"] == "mixed"}
    return {"slot_pilot": True, "seed": prior["seed"], "order_seed": prior["order_seed"], "repeats": repeats,
            "scenario": scenarios, "resource": prior["resource"], "agent": prior["agent"], "pins": pins,
            "split": {"development": reference(development), "audit": reference(split_audit)}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--llama-dir", type=Path, default=Path.home() / "llama.cpp")
    parser.add_argument("--model-file", type=Path, required=True)
    parser.add_argument("--image-id", required=True, help="actual AMI ID of the current GPU instance")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        pins = collect_pins(args.llama_dir.resolve(), args.model_file.resolve(), args.image_id)
        spec = slot_spec(pins, repeats=args.repeats)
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
