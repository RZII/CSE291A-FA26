"""Reproduce B's December 7 growth table from the published D development replay."""

import argparse
import hashlib
import json
import tarfile
from collections import Counter
from pathlib import Path

from agent.growth import build_growth_table
from scripts.phase2_plan import checked_plan, file_hash, read_json

ROOT = Path(__file__).resolve().parents[1]
DELIVERY = ROOT / "results/phase2-d-development-20261207"
MANIFEST = ROOT / "role_c/development.json"
FROZEN_TABLE = ROOT / "role_b/growth-development.json"


def reproduce():
    archive_path = DELIVERY / "replay-evidence.tar.gz"
    archive_sha, archive_name = (DELIVERY / "replay-evidence.sha256").read_text().split()
    if archive_name != archive_path.name or file_hash(archive_path) != archive_sha:
        raise ValueError("D's replay archive does not match its published checksum")
    plan_path = DELIVERY / "development-plan.json"
    plan_sha = file_hash(plan_path)
    if read_json(DELIVERY / "baseline.json")["inputs"]["development_plan_sha256"] != plan_sha:
        raise ValueError("D's baseline and published plan refer to different evidence")

    with tarfile.open(archive_path, "r:gz") as archive:
        plan_bytes = archive.extractfile("results/plan.json").read()
        if hashlib.sha256(plan_bytes).hexdigest() != plan_sha:
            raise ValueError("archived plan differs from D's published plan")
        plan = json.loads(plan_bytes)
        design = plan["design"]
        design_sha = checked_plan(design, plan)
        state = json.load(archive.extractfile("results/matrix-state.json"))
        if (state["design_sha256"] != design_sha or design["stage"] != "development"
                or design["partition"] != "development" or design["mode"] != "gpu"):
            raise ValueError("expected D's completed GPU development matrix")
        manifest_sha = file_hash(MANIFEST)
        if (manifest_sha != design["split"]["development"]["sha256"]
                or file_hash(DELIVERY / "effective-audit.json") != design["split"]["audit"]["sha256"]):
            raise ValueError("development manifest or split audit differs from D's plan")

        # Use the completed attempt for every mixed profile, rate and repeat.
        # Stable archive member names make the output independent of checkout location.
        expected = {}
        for job in design["jobs"]:
            if job["mix"] != "mixed":
                continue
            job_id = job["job_id"]
            row = state["jobs"][job_id]
            if row["state"] != "completed" or row["matrix_sha256"] != design_sha or row["job_id"] != job_id:
                raise ValueError(f"incomplete or mismatched development job: {job_id}")
            name = f"results/{row['attempt']}/events.jsonl"
            if Path(name).parent.parent != Path("results/runs") / job_id or name in expected:
                raise ValueError(f"invalid development attempt: {name}")
            expected[name] = Counter(task["task_id"] for task in design["traces"][job["trace"]]["tasks"])

        sources, hashes = {}, {}
        for member in archive:
            if member.name not in expected:
                continue
            if not member.isfile() or member.name in sources:
                raise ValueError(f"invalid or duplicate event file: {member.name}")
            data = archive.extractfile(member).read()
            rows = [json.loads(line) for line in data.splitlines() if line.strip()]
            starts = Counter(row["task_id"] for row in rows if row["event"] == "task_start")
            if starts != expected[member.name]:
                raise ValueError(f"observed tasks differ from the planned trace: {member.name}")
            sources[member.name] = rows
            hashes[member.name] = hashlib.sha256(data).hexdigest()
        if sources.keys() != expected.keys():
            raise ValueError("one or more planned development event files are missing")

    table = build_growth_table(read_json(MANIFEST), sources, manifest_sha256=manifest_sha, source_sha256=hashes)
    table["development_evidence"] = {
        "archive_sha256": archive_sha,
        "design_sha256": design_sha,
        "development_plan_sha256": plan_sha,
        "split_audit_sha256": design["split"]["audit"]["sha256"],
    }
    return (json.dumps(table, indent=2, sort_keys=True) + "\n").encode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="write a new copy; default: verify the committed table")
    args = parser.parse_args()
    data = reproduce()
    if args.output:
        with args.output.open("xb") as output:
            output.write(data)
    elif data != FROZEN_TABLE.read_bytes():
        parser.exit(1, "Reproduced table differs from the frozen file.\n")
    print(f"{hashlib.sha256(data).hexdigest()}  {args.output or FROZEN_TABLE.name}")


if __name__ == "__main__":
    main()
