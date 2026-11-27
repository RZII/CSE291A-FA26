"""Recompute historical, closed-loop evidence without writing to original runs."""

import argparse
import csv
import json
import statistics
import subprocess
import tarfile
from collections import Counter, defaultdict
from io import StringIO
from pathlib import Path, PurePosixPath

from scripts.validation_summary import percentile, task_count


ROOT = Path(__file__).resolve().parents[1]
AWS_ARCHIVE = ROOT / "results/aws-validation-20261030/raw-logs.tar.gz"
MAC_COMMIT = "bfcfefd3bd8785a4f5c3ac1834bfefaef8a82008"
FILES = {"experiment.json", "events.jsonl", "scheduler.jsonl", "gpu.jsonl", "memory.jsonl", "llama.log"}
GROUPS = {
    "aws_representative_short": "AWS reproduction: short",
    "aws_representative_long": "AWS reproduction: LongQA",
    "aws_phase2_dev": "Prior request KV: development LongQA",
    "aws_phase2_test": "Prior request KV: held-out LongQA",
}
COUNTS = ("offered", "answered", "correct", "error", "timeout", "other_failure")
MEASUREMENTS = (
    "runner_s", "closed_loop_makespan_s", "answered_per_min", "correct_per_min", "non_answered_rate",
    "correct_per_runner_min", "task_p50_s", "task_p95_s", "answered_p95_s", "short_reply_p95_s",
    "request_queue_p95_s", "output_p95_tokens", "cache_fraction", "prefill_prompt_tokens",
    "prefill_s", "prefill_over_8192_count", "prefill_over_8192_s", "gpu_peak_mib",
    "host_rss_peak_mib", "logical_kv_peak_tokens", "kv_pool_full_log_events", "context_overflow_requests",
)


def jsonl(data):
    return [json.loads(line) for line in data.splitlines() if line.strip()]


def summarize(source, path, files):
    exp = json.loads(files["experiment.json"])
    condition = exp["condition"]
    params = condition["params"]
    events = jsonl(files["events.jsonl"])
    starts = {row["task_id"]: row for row in events if row["event"] == "task_start"}
    ends = [row for row in events if row["event"] == "task_end"]
    planned = task_count(exp["tasks"])
    if (planned != len(starts) or planned != len(ends)
            or sum(row["event"] == "task_start" for row in events) != len(starts)
            or starts.keys() != {row["task_id"] for row in ends}
            or exp.get("runner_exit_code") != 0):
        raise ValueError(f"Invalid historical task coverage in {path}")
    statuses = Counter(row["status"] for row in ends)
    durations = [(row, row["ts"] - starts[row["task_id"]]["ts"]) for row in ends]
    if any(seconds < 0 for _, seconds in durations):
        raise ValueError(f"Negative historical task duration in {path}")
    answered = [seconds for row, seconds in durations if row["status"] == "answered"]
    short_replies = [seconds for row, seconds in durations if not starts[row["task_id"]].get("long_answer")]
    correct = sum(row.get("correct") is True for row in ends)
    makespan = max(row["ts"] for row in ends) - min(row["ts"] for row in starts.values())
    runner_s = exp["t_runner_end"] - exp["t_runner_start"]
    timings = [row["timings"] for row in events if row["event"] == "request_end" and row.get("timings")]
    cached = sum(t["cache_n"] for t in timings)
    prompt = sum(t["prompt_n"] for t in timings)
    large_prefills = [t["prompt_ms"] for t in timings if t["prompt_n"] > 8192 and t.get("prompt_ms") is not None]
    scheduler = jsonl(files["scheduler.jsonl"])
    gpu = jsonl(files["gpu.jsonl"])
    memory = jsonl(files["memory.jsonl"])

    def peak(rows, key):
        return max((row[key] for row in rows if row.get(key) is not None), default=None)

    return {
        "source": source, "condition": condition["name"], "run": condition["run"],
        "repeat": condition["repeat"], "raw_location": path, "task_specs": " ".join(exp["tasks"]),
        "k": params["k"], "agents": params["agents"], "slots": params["np"],
        "kv_pool_tokens": params["ctx"], "host_cache_mib": params["cache_ram"],
        "prefix_reuse": params.get("llm.cache_prompt", True), "tool_delay_s": params["tools.search_delay_s"],
        "response_length": params.get("tasks.response_length", "short"),
        "policy": params.get("policy", "fifo"), "kv_headroom": params.get("kv_headroom"),
        "kv_margin_tokens": params.get("kv_margin_tokens"),
        "kv_estimator": "|".join(sorted({r.get("kv_tokens_estimator", "legacy.prompt_plus_decoded.v1") for r in memory})),
        "offered": planned, "answered": len(answered), "correct": correct, "error": statuses["error"],
        "timeout": statuses["timeout"], "other_failure": planned - len(answered) - statuses["error"] - statuses["timeout"],
        "runner_s": runner_s, "closed_loop_makespan_s": makespan,
        "answered_per_min": len(answered) / makespan * 60, "correct_per_min": correct / makespan * 60,
        "non_answered_rate": (planned - len(answered)) / planned,
        "correct_per_runner_min": correct / runner_s * 60,
        "task_p50_s": percentile([seconds for _, seconds in durations], 0.5),
        "task_p95_s": percentile([seconds for _, seconds in durations], 0.95),
        "answered_p95_s": percentile(answered, 0.95), "short_reply_p95_s": percentile(short_replies, 0.95),
        "request_queue_p95_s": percentile([row["queue_ms"] / 1000 for row in scheduler if row.get("queue_ms") is not None], 0.95),
        "output_p95_tokens": percentile([t["predicted_n"] for t in timings if t.get("predicted_n") is not None], 0.95),
        "cache_fraction": cached / (cached + prompt) if cached + prompt else None,
        "prefill_prompt_tokens": prompt if timings else None,
        "prefill_s": sum(t["prompt_ms"] for t in timings if t.get("prompt_ms") is not None) / 1000 if timings else None,
        "prefill_over_8192_count": len(large_prefills) if timings else None,
        "prefill_over_8192_s": sum(large_prefills) / 1000 if timings else None,
        "gpu_peak_mib": peak(gpu, "proc_gpu_mem_mb"), "host_rss_peak_mib": peak(memory, "rss_mb"),
        "logical_kv_peak_tokens": peak(memory, "kv_tokens"),
        "kv_pool_full_log_events": files["llama.log"].count(b"failed to find free space in the KV cache"),
        "context_overflow_requests": sum(
            row["event"] == "request_error" and (
                row.get("kind") == "context_overflow" or "Context size has been exceeded" in (row.get("error") or ""))
            for row in events
        ),
    }


def history_runs():
    for group in ("gpu", "longctx"):
        source = "Phase 1 AWS: " + ("short" if group == "gpu" else "LongQA")
        for meta in sorted((ROOT / "phase1/data" / group).glob("*/experiment.json")):
            location = meta.parent
            files = {filename: (location / filename).read_bytes() for filename in FILES}
            yield summarize(source, str(location.relative_to(ROOT)), files)

    archive_runs = defaultdict(dict)
    with tarfile.open(AWS_ARCHIVE, "r|gz") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if len(path.parts) == 4 and path.parts[1] in GROUPS and path.name in FILES and member.isfile():
                file = archive.extractfile(member)
                if file is not None:
                    archive_runs[path.parent][path.name] = file.read()
    for path, files in sorted(archive_runs.items()):
        yield summarize(GROUPS[path.parts[1]], f"{AWS_ARCHIVE.relative_to(ROOT)}!{path}", files)


def conditions(runs):
    grouped = defaultdict(list)
    for row in runs:
        grouped[row["source"], row["condition"]].append(row)
    settings = ("task_specs", "k", "agents", "slots", "kv_pool_tokens", "host_cache_mib",
                "prefix_reuse", "tool_delay_s", "response_length", "policy", "kv_headroom",
                "kv_margin_tokens", "kv_estimator")
    for (source, condition), rows in grouped.items():
        if len({row["repeat"] for row in rows}) != len(rows):
            raise ValueError(f"Duplicate historical repeat in {source}, {condition}")
        result = {"source": source, "condition": condition, "repeats": len(rows), **{
            setting: rows[0][setting] for setting in settings
        }}
        for name in COUNTS:
            result[name] = sum(row[name] for row in rows)
        for name in MEASUREMENTS:
            values = [row[name] for row in rows if row[name] is not None]
            result[f"{name}_n"] = len(values)
            result[f"{name}_mean"] = statistics.mean(values) if values else None
            result[f"{name}_sd"] = statistics.stdev(values) if len(values) > 1 else None
        result["pooled_correct_per_min"] = result["correct"] * 60 / sum(row["closed_loop_makespan_s"] for row in rows)
        yield result


def save_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8") as dest:
        writer = csv.DictWriter(dest, rows[0], lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: f"{value:.8g}" if isinstance(value, float) else value for key, value in row.items()})


def mac_conditions():
    location = f"{MAC_COMMIT}:archive/mac_phase1/results/conditions.csv"
    text = subprocess.check_output(["git", "show", location], cwd=ROOT, text=True)
    columns = ("condition", "repeats", "blocks", "k", "agents", "ctx", "cache_ram", "llm.cache_prompt",
               "tasks.response_length", "tools.search_delay_s", "accuracy", "failure_rate", "completion_p50_s",
               "completion_p95_s", "queue_p95_s", "throughput_tasks_per_min", "throughput_tasks_per_min_std")
    return [{"source": "Early Mac Phase 1, published condition table", "git_location": location,
             **{column: row[column] for column in columns}} for row in csv.DictReader(StringIO(text))]


def plot(rows, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.family": "serif", "font.size": 8, "pdf.fonttype": 42})
    fig, axes = plt.subplots(1, 2, figsize=(6.8, 2.35), constrained_layout=True)
    short = [row for row in rows if row["source"] == "Phase 1 AWS: short"]
    for agents, marker, style in ((2, "s", ":"), (4, "^", "--"), (8, "o", "-")):
        values = [next(row for row in short if row["condition"] == f"k{k}_a{agents}") for k in (1, 2, 4)]
        axes[0].errorbar([1, 2, 4], [r["answered_per_min_mean"] for r in values],
                         yerr=[r["answered_per_min_sd"] for r in values], marker=marker, linestyle=style,
                         capsize=2, label=f"{agents} agents")
    axes[0].set(title="(a) Short tasks, 32,768-token pool", xlabel="Fixed model-request K",
                ylabel="Answered tasks/min", xticks=[1, 2, 4])
    axes[0].legend(frameon=False, loc="upper left")
    long = [row for row in rows if row["source"] == "Phase 1 AWS: LongQA"]
    for k, marker, style in ((2, "s", ":"), (4, "^", "--"), (8, "o", "-")):
        values = [next(row for row in long if row["condition"] == f"k{k}_a16{suffix}")
                  for suffix in ("_ctx32768", "", "_ctx98304")]
        axes[1].errorbar([32, 64, 96], [100 * r["non_answered_rate_mean"] for r in values],
                         yerr=[100 * r["non_answered_rate_sd"] for r in values], marker=marker,
                         linestyle=style, capsize=2, label=f"K={k}")
    axes[1].set(title="(b) LongQA, 16 agents", xlabel="Configured GPU KV pool (Ki tokens)",
                ylabel="Non-answered tasks (%)", xticks=[32, 64, 96], ylim=(-3, 90))
    axes[1].legend(frameon=False, loc="upper right")
    for ax in axes:
        ax.grid(axis="y", alpha=0.2)
    fig.suptitle("Historical Phase 1 AWS closed-loop runs (3 repeats per condition)")
    fig.savefig(out / "phase1_aws.pdf", metadata={"Creator": "scripts.phase2_history", "CreationDate": None})
    fig.savefig(out / "phase1_aws.png", dpi=300, metadata={"Software": "scripts.phase2_history"})
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "role_d/historical")
    parser.add_argument("--plot", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    runs = list(history_runs())
    grouped = list(conditions(runs))
    save_csv(args.out / "runs.csv", runs)
    save_csv(args.out / "conditions.csv", grouped)
    save_csv(args.out / "mac_conditions.csv", mac_conditions())
    if args.plot:
        plot(grouped, args.out)
    print(f"Recomputed {len(runs)} raw runs across {len(grouped)} conditions")


if __name__ == "__main__":
    main()
