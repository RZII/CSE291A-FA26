"""Derive a K-only diagnostic spec from the exact production tuning artifacts."""

import argparse
import tomllib
from pathlib import Path

from scripts.phase2_c_tuning_spec import checked_toml, clean_head, component, reference
from scripts.phase2_plan import Blocked, ELASTIC_GATE, SHARED_GROWTH_GATE, make_design
from scripts.phase2_runtime import ROOT, component_refs


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--tuning-spec", type=Path, required=True)
    cli.add_argument("--tuning-plan", type=Path, required=True)
    cli.add_argument("--reference-profile", required=True)
    cli.add_argument("--max-k", type=int, choices=(1, 2, 4), action="append",
                     help="include only this cap; repeat to include several")
    cli.add_argument("--strict-k1-plan", type=Path, help="compare a backfill run to the existing strict K=1 plan")
    cli.add_argument("--adaptive-backfill", choices=("standard", "elastic-tool", "restore-credit", "shared-growth"),
                     help="derive the adaptive arm, FIFO/elastic/credit comparison, or paired K1 shared-growth study")
    cli.add_argument("--backfill-window", type=int, default=2)
    cli.add_argument("--backfill-max-skips", type=int, default=2)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    try:
        if args.out.resolve().parent != args.tuning_spec.resolve().parent:
            raise Blocked("write the diagnostic spec next to the original tuning spec")
        spec = tomllib.loads(args.tuning_spec.read_text())
        spec.pop("k_diagnostic", None)
        spec["pins"]["project_commit"] = clean_head()
        growth = reference(ROOT / "role_b/growth-development.json")
        for name, record in spec["components"].items():
            updated = record | component(record["factory"])
            if name == "task_gate":
                updated["inputs"] = {"growth_table_path": growth}
            spec["components"][name] = updated
        spec["k_diagnostic"] = {
            "profile": args.reference_profile,
            "original_plan": reference(args.tuning_plan),
        }
        if args.max_k:
            spec["k_diagnostic"]["max_k"] = args.max_k
        if args.strict_k1_plan:
            spec["k_diagnostic"] |= {"max_k": [1], "backfill": {
                "window": args.backfill_window, "max_skips": args.backfill_max_skips,
                "strict_plan": reference(args.strict_k1_plan)}}
        if args.adaptive_backfill:
            if args.strict_k1_plan or args.max_k or (args.backfill_window, args.backfill_max_skips) != (2, 2):
                raise Blocked("adaptive backfill uses the original K limits and the approved 2/2 bounds")
            spec["k_diagnostic"]["adaptive_backfill"] = args.adaptive_backfill
            if args.adaptive_backfill in {"elastic-tool", "restore-credit", "shared-growth"}:
                gate = spec["components"]["task_gate"]
                spec["k_diagnostic"]["base_gate"] = reference(Path(gate["path"]))
                factory = SHARED_GROWTH_GATE if args.adaptive_backfill == "shared-growth" else ELASTIC_GATE
                spec["components"]["task_gate"] = gate | component(factory)
        component_refs(spec, args.out.resolve().parent, {"agentgate"})
        with args.out.open("x") as stream:
            stream.write(checked_toml(spec))
        try:
            make_design(args.out, "k-diagnostic")
        except (OSError, ValueError, KeyError, TypeError):
            args.out.unlink()
            raise
        print(args.out)
    except (OSError, ValueError, KeyError, TypeError, ImportError, AttributeError) as error:
        cli.exit(2, f"blocked: {error}\n")


if __name__ == "__main__":
    main()
