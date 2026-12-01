#!/usr/bin/env python3
"""Fit context reserves using explicit, allowlisted development event files."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.growth import DEFAULT_FALLBACK_TOKENS, build_growth_table


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-manifest", type=Path, required=True)
    parser.add_argument("--events", type=Path, action="append", required=True,
                        help="one explicit JSONL file; repeat the option for additional files")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--minimum-samples", type=int, default=5)
    parser.add_argument("--fallback-initial-tokens", type=int, default=DEFAULT_FALLBACK_TOKENS)
    parser.add_argument("--fallback-growth-tokens", type=int, default=DEFAULT_FALLBACK_TOKENS)
    parser.add_argument("--allow-unfrozen", action="store_true",
                        help="explicitly fit an unfrozen development pilot, never a test partition")
    args = parser.parse_args(argv)
    try:
        manifest_bytes = args.development_manifest.read_bytes()
        sources, hashes, seen = {}, {}, set()
        for path in args.events:
            name = path.as_posix()
            identity = path.resolve()
            if identity in seen:
                raise ValueError(f"duplicate event source: {path}")
            seen.add(identity)
            data = path.read_bytes()  # Deliberately rejects directories; never traverses datasets.
            sources[name] = [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]
            hashes[name] = hashlib.sha256(data).hexdigest()
        table = build_growth_table(
            json.loads(manifest_bytes), sources, minimum_samples=args.minimum_samples,
            fallback_initial_tokens=args.fallback_initial_tokens,
            fallback_growth_tokens=args.fallback_growth_tokens,
            allow_unfrozen=args.allow_unfrozen,
            manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(), source_sha256=hashes,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(table, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps({"output": str(args.output), "pilot_only": table["pilot_only"],
                      "coverage": table["coverage"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
