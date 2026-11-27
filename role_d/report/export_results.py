"""Generate the report table from an audited final-stage GPU comparison."""

import argparse
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path


GROUP_NAMES = {1: "FIFO", 2: "Request KV", 3: "Working set", 4: "AgentGate"}
GROUP_KEYS = {"fifo": 1, "kv": 2, "working-set": 3, "agentgate": 4}
TEX_CHARS = str.maketrans({"&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_",
                           "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
                           "\\": r"\textbackslash{}"})


def group_number(value):
    if value in GROUP_KEYS:
        return GROUP_KEYS[value]
    value = str(value).lower().removeprefix("group").removeprefix("g").strip(" -_")
    if not value.isdecimal() or int(value) not in GROUP_NAMES:
        raise ValueError(f"Unexpected main policy group: {value!r}")
    return int(value)


def cell(row, name, scale=1):
    stat = row["metrics"][name]
    n, mean, sd = stat["n"], stat["mean"], stat["sd"]
    if mean is None and n == 0:
        return "NA"
    if not isinstance(mean, (int, float)) or not math.isfinite(mean) or not 1 <= n <= row["repeats"]:
        raise ValueError(f"Malformed mean/coverage for {name}")
    if n > 1 and (not isinstance(sd, (int, float)) or not math.isfinite(sd) or sd < 0):
        raise ValueError(f"Malformed standard deviation for {name}")
    display = f"{mean * scale:.2f}"
    if n > 1:
        display += rf" $\pm$ {sd * scale:.2f}"
    return display if n == row["repeats"] else f"{display} ({n}/{row['repeats']})"


def render(data, source_hash, plan):
    if data.get("valid") is not True or data.get("errors"):
        raise ValueError("A passing comparison.json audit is required")
    runs = data.get("runs", [])
    if not runs or any(row.get("run", {}).get("mode") != "gpu" or row.get("run", {}).get("stage") != "final"
                       or row.get("audit", {}).get("valid") is not True for row in runs):
        raise ValueError("The report table requires audited final-stage GPU runs")
    design = plan["design"]
    design_digest = hashlib.sha256(json.dumps(design, sort_keys=True, separators=(",", ":"), allow_nan=False,
                                             ensure_ascii=False).encode("utf-8")).hexdigest()
    jobs = {row["job_id"]: row for row in design["jobs"]}
    by_job = {row["run"]["job_id"]: row["run"] for row in runs}
    if (design_digest != plan["design_sha256"] or design.get("mode") != "gpu" or design.get("stage") != "final"
            or len(jobs) != len(design["jobs"]) or len(by_job) != len(runs) or jobs.keys() != by_job.keys()):
        raise ValueError("The report comparison must cover exactly the saved, hashed final GPU matrix")
    for job_id, job in jobs.items():
        run = by_job[job_id]
        if (run.get("matrix_sha256") != design_digest or any(run.get(k) != v for k, v in job.items())
                or run.get("trace_sha256") != design["traces"][job["trace"]]["trace_sha256"]):
            raise ValueError(f"Audited run differs from the frozen plan: {job_id}")
    conditions = data.get("conditions", [])
    if not conditions or sum(row["repeats"] for row in conditions) != len(runs):
        raise ValueError("The condition table must cover every audited run")
    paired = defaultdict(dict)
    for row in conditions:
        if row.get("mode") != "gpu" or row.get("stage") != "final" or row["repeats"] < 1:
            raise ValueError("Invalid final GPU condition metadata")
        key = row["scenario"], str(row["arrival_rate"])
        group = group_number(row["group"])
        if group in paired[key]:
            raise ValueError(f"Multiple final settings for one policy in {key!r}")
        paired[key][group] = row
    planned_by_cell = Counter((job["scenario"], str(job["arrival_rate"]), group_number(job["group"]), job["k"])
                              for job in jobs.values())
    report_counts = {(scenario, rate, group, row["k"]): row["repeats"]
                     for (scenario, rate), groups in paired.items() for group, row in groups.items()}
    if report_counts != planned_by_cell:
        raise ValueError("Condition summary does not match the final matrix")
    if any(set(groups) != GROUP_NAMES.keys() or len({r["repeats"] for r in groups.values()}) != 1
           for groups in paired.values()):
        raise ValueError("Each condition needs four matched policy groups with equal repeat counts")

    tex = [f"% comparison.json SHA256: {source_hash}", f"% Final design SHA256: {design_digest}"]
    entries = sorted(paired.items())
    for first in range(0, len(entries), 4):
        tex.extend((r"\begin{table*}[t]", r"\centering", r"\small", r"\setlength{\tabcolsep}{4pt}",
                    r"\begin{tabular}{@{}llrrrrr@{}}", r"\toprule",
                    r"Scenario / rate & Policy & Repeats & Correct/min & Task p95 (s) & Long timeout (\%) & GPU (MiB) \\",
                    r"\midrule"))
        for (scenario, rate), groups in entries[first:first + 4]:
            for group, row in sorted(groups.items()):
                label = f"{scenario} / {rate}".translate(TEX_CHARS) if group == 1 else ""
                fields = [label, GROUP_NAMES[group], str(row["repeats"]), cell(row, "correct_per_s", 60),
                          cell(row, "task_p95_s"), cell(row, "long_timeout_rate", 100), cell(row, "server_gpu_peak_mib")]
                tex.append(" & ".join(fields) + r" \\")
            tex.append(r"\addlinespace[2pt]")
        tex.extend((r"\bottomrule", r"\end{tabular}",
                    r"\caption{Final GPU measurements. Rates identify replay conditions. Entries show the mean and sample standard deviation over repeated runs when available. GPU is sampled peak process memory. Parentheses show coverage for partial metrics.}",
                    rf"\label{{tab:final-{first // 4 + 1}}}", r"\end{table*}"))
    return "\n".join(tex) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("comparison", type=Path)
    parser.add_argument("--plan", type=Path, required=True, help="Saved plan.json of the complete final matrix")
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("generated") / "results.tex")
    args = parser.parse_args()
    try:
        source = args.comparison.read_bytes()
        tex = render(json.loads(source), hashlib.sha256(source).hexdigest(), json.loads(args.plan.read_bytes()))
    except (OSError, TypeError, ValueError, KeyError) as error:
        parser.error(str(error))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_suffix(args.output.suffix + ".tmp")
    tmp.write_text(tex, encoding="utf-8")
    tmp.replace(args.output)
    print(args.output)


if __name__ == "__main__":
    main()
