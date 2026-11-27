"""Prepare Phase 2 pins and record a previously approved local launch window.

This utility reads local files and writes local metadata. Instance lifecycle
and genuine authorization remain with the AWS account owner.
"""

import argparse
import json
import math
import re
import time
import tomllib
from pathlib import Path

from scripts.phase2_plan import Blocked, digest, file_hash, read_json
from scripts.phase2_runtime import ROOT, command, gpu_environment, matches_runtime_commit
from scripts.run_experiment import model_sha256

HISTORICAL_COMMIT = "620d2225c"
MODEL_HASH = "260b5b5b6ad73e44df81a43ea1f5c11c37007b6bac18eb3cd2016e8667c19662"


def file_reference(path: Path) -> dict:
    return {"path": str(path.resolve()), "sha256": file_hash(path)}


def collect_pins(llama_dir: Path, model: Path, image_id: str) -> dict:
    server = llama_dir / "build/bin/llama-server"
    cache = llama_dir / "build/CMakeCache.txt"
    commit = command("git", "-C", str(llama_dir), "rev-parse", "HEAD")
    version = command(str(server), "--version")
    if (not commit.startswith(HISTORICAL_COMMIT) or not matches_runtime_commit(version, commit)
            or not re.search(r"\bbuild 11669\b", version)):
        raise Blocked("setup requires historical llama.cpp build 11669 / 620d2225c")
    if command("git", "-C", str(llama_dir), "status", "--porcelain", "--untracked-files=no"):
        raise Blocked("llama.cpp has tracked source modifications")
    if model_sha256(str(model.resolve())) != MODEL_HASH:
        raise Blocked("model differs from the historical Qwen3-4B-Instruct-2507 Q8_0 SHA256")
    gpu, memory, driver = (item.strip() for item in command(
        "nvidia-smi", "--id=0", "--query-gpu=name,memory.total,driver_version",
        "--format=csv,noheader,nounits").split(","))
    machine = Path("/sys/class/dmi/id/product_name").read_text().strip()
    if machine != "g6.2xlarge" or not re.fullmatch(r"(?:NVIDIA )?L4", gpu):
        raise Blocked(f"expected g6.2xlarge / L4; got {machine} / {gpu}")
    if not re.fullmatch(r"ami-[a-f0-9]+", image_id):
        raise Blocked("supply the instance's actual EC2 AMI ID from the console")
    libs = sorted({p.resolve() for p in server.parent.glob("*.so*") if p.is_file()})
    pins = {
        "project_commit": command("git", "-C", str(ROOT), "rev-parse", "HEAD"), "llama_commit": commit,
        "model_sha256": MODEL_HASH, "server_sha256": file_hash(server), "cmake_cache": file_reference(cache),
        "gpu_name": gpu, "gpu_memory_mib": int(memory), "driver_version": driver, "machine_class": machine,
        "image_id": image_id, "runtime_artifacts": [file_reference(path) for path in libs],
    }
    gpu_environment({"pins": pins}, ROOT, server, model)
    return pins


def pins_toml(pins: dict) -> str:
    def literal(value):
        if isinstance(value, dict):
            return "{ " + ", ".join(f"{key} = {literal(item)}" for key, item in value.items()) + " }"
        if isinstance(value, list):
            return "[" + ", ".join(literal(item) for item in value) + "]"
        return json.dumps(value, ensure_ascii=False)

    return "[pins]\n" + "".join(f"{key} = {literal(value)}\n" for key, value in pins.items())


def approval_record(plan: dict, output: Path, approved_by: str, minutes: float, rate: float) -> dict:
    design = plan["design"]
    sha = plan["design_sha256"]
    if design["mode"] != "gpu" or sha != digest(design):
        raise Blocked("approval record needs an intact GPU plan")
    if not approved_by.strip() or not all(math.isfinite(v) and v > 0 for v in (minutes, rate)):
        raise Blocked("supply the authorized approver, available minutes and verified hourly rate")
    return {"stage": design["stage"], "design_sha256": sha, "output_dir": str(output.resolve()),
            "approved_by": approved_by, "expires_unix_s": time.time() + minutes * 60,
            "max_runtime_s": minutes * 60, "instance_hourly_usd": rate}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    prepare = sub.add_parser("prepare", help="verify the AWS runtime and write the pinned three-task pilot spec")
    prepare.add_argument("--llama-dir", type=Path, default=Path.home() / "llama.cpp")
    prepare.add_argument("--model-file", type=Path, required=True)
    prepare.add_argument("--image-id", required=True)
    prepare.add_argument("--spec", type=Path, required=True)
    prepare.add_argument("--base", type=Path, default=ROOT / "experiments/phase2_role_d_aws_smoke.toml")
    prepare.add_argument("--development", type=Path, help="C's frozen development task manifest")
    prepare.add_argument("--split-audit", type=Path, help="C's source and leakage audit")
    approve = sub.add_parser("record-approval", help="record a session already approved by the account owner")
    approve.add_argument("--plan", type=Path, required=True)
    approve.add_argument("--out", type=Path, required=True)
    approve.add_argument("--file", type=Path, required=True)
    approve.add_argument("--approved-by", required=True)
    approve.add_argument("--minutes", type=float, required=True)
    approve.add_argument("--hourly-usd", type=float, required=True)
    args = parser.parse_args()
    try:
        if args.action == "prepare":
            template = args.base.read_text()
            base = tomllib.loads(template)
            if {"pins", "split", "components", "selections"} & base.keys():
                raise Blocked("use an unpinned workload template without team file references")
            if bool(args.development) != bool(args.split_audit):
                raise Blocked("--development and --split-audit must be supplied together")
            pins = collect_pins(args.llama_dir.resolve(), args.model_file, args.image_id)
            if args.development:
                template += "\n[split]\n"
                for key, path in (("development", args.development), ("audit", args.split_audit)):
                    ref = file_reference(path)
                    template += f'{key} = {{ path = {json.dumps(ref["path"])}, sha256 = "{ref["sha256"]}" }}\n'
            with args.spec.open("x", encoding="utf-8") as out:
                out.write(template + "\n" + pins_toml(pins))
            print(args.spec)
        else:
            record = approval_record(read_json(args.plan), args.out, args.approved_by, args.minutes, args.hourly_usd)
            with args.file.open("x", encoding="utf-8") as out:
                json.dump(record, out, indent=2)
                out.write("\n")
            print(args.file)
    except (OSError, KeyError, ValueError) as error:
        parser.exit(2, f"blocked: {error}\n")


if __name__ == "__main__":
    main()
