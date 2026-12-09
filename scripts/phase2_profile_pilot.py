"""Prepare a four-arm, development-only GPU pilot using this host's actual pins.

This command verifies local runtime files and writes a spec; it never starts an
instance or a model. Generate the ordinary ``pilot`` plan and session record
with the existing experiment tools after reviewing its output.
"""

import argparse
from pathlib import Path

from agent.growth import GrowthEstimator
from scripts.phase2_aws_prepare import collect_pins
from scripts.phase2_c_tuning_spec import checked_toml, component, reference
from scripts.phase2_plan import Blocked, SHARED_GROWTH_GATE, checked_plan, file_hash, make_design, read_json
from scripts.phase2_runtime import ROOT

REFERENCE = ROOT / "results/phase2-c-tuning-20261207/tuning-plan.json"
DEVELOPMENT = ROOT / "role_c/development.json"
AUDIT = ROOT / "results/phase2-d-development-20261207/effective-audit.json"
GROWTH = ROOT / "role_b/growth-development.json"


def profile_spec(pins, reference_plan, development, split_audit, growth_table, repeats=1):
    """Bind a new host to historical development inputs without copying its pins."""
    if type(repeats) is not int or repeats < 1:
        raise Blocked("profile pilot repeats must be a positive integer")
    original = read_json(reference_plan)
    prior = original["design"]
    checked_plan(prior, original)
    if prior["stage"] != "tuning" or prior["partition"] != "development" or prior["mode"] != "gpu":
        raise Blocked("use D's original development tuning plan")
    for key, path in (("development", development), ("audit", split_audit)):
        if file_hash(path) != prior["split"][key]["sha256"]:
            raise Blocked(f"profile pilot {key} input differs from D's frozen plan")
    growth = GrowthEstimator.load(growth_table).table
    if (growth.get("manifest_frozen") is not True or growth.get("pilot_only") is not False
            or growth.get("manifest_sha256") != file_hash(development)
            or file_hash(growth_table) != prior["components"]["task_gate"]["inputs"]["growth_table_path"]["sha256"]):
        raise Blocked("profile pilot requires D's original frozen development growth table")
    adaptive = prior["components"]["adaptive_k"]
    controller = component(adaptive["factory"], config=adaptive.get("config", {}))
    if controller["sha256"] != adaptive["sha256"]:
        raise Blocked("profile pilot adaptive controller source differs from the frozen production controller")
    queued = {name: value for name, value in prior["scenarios"].items()
              if value["mix"] == "mixed" and value["arrival_rate"] == "queued"}
    return {"profile_pilot": True, "profile_reference_plan": reference(reference_plan),
            "seed": prior["seed"], "order_seed": prior["order_seed"], "repeats": repeats,
            "scenario": queued, "resource": prior["resource"], "agent": prior["agent"], "pins": pins,
            "split": {"development": reference(development), "audit": reference(split_audit)},
            "components": {"task_gate": component(
                SHARED_GROWTH_GATE, inputs={"growth_table_path": reference(growth_table)}),
                "adaptive_k": controller}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--llama-dir", type=Path, default=Path.home() / "llama.cpp")
    parser.add_argument("--model-file", type=Path, required=True)
    parser.add_argument("--image-id", required=True, help="actual AMI ID of the current GPU instance")
    parser.add_argument("--reference-plan", type=Path, default=REFERENCE)
    parser.add_argument("--development", type=Path, default=DEVELOPMENT)
    parser.add_argument("--split-audit", type=Path, default=AUDIT)
    parser.add_argument("--growth-table", type=Path, default=GROWTH)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        pins = collect_pins(args.llama_dir.resolve(), args.model_file.resolve(), args.image_id)
        spec = profile_spec(pins, args.reference_plan, args.development, args.split_audit,
                            args.growth_table, args.repeats)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("x", encoding="utf-8") as stream:
            stream.write(checked_toml(spec))
        try:
            design = make_design(args.out, "pilot")
        except (OSError, KeyError, TypeError, ValueError):
            args.out.unlink()
            raise
    except (OSError, KeyError, TypeError, ValueError, ImportError, AttributeError) as error:
        parser.exit(2, f"blocked: {error}\n")
    print(f"{args.out}: {len(design['jobs'])} development pilot jobs; new host pins, no final freeze")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
