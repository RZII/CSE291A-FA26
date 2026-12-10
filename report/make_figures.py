"""Figures and per-run numbers for the Phase 2 report, recomputed from the raw run logs.

Run from the repository root:

    uv run --group analysis python report/make_figures.py

Reads   explore/pilot/results/slot-study/{dev140-s291,dev140-s292,dev140-s293,mixes-s291}/results
        (and test-s29x/results once the held-out runs are there)
Writes  report/data/runs.json          one row of scalars per run (every number quoted in the report)
        report/figures/breakdown.pdf   where the server's time goes, three arms (seed 291)
        report/figures/arms.pdf        makespan of all 11 arms (seed 291)
        report/figures/latency_cdf.pdf task latency CDFs, baseline vs method, three seeds pooled

Each run is analysed with D's `scripts.phase2_metrics.analyze_run`, the same function the result tables use.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.phase2_metrics import analyze_run  # noqa: E402
from scripts.phase2_plan import read_json  # noqa: E402

# Where the run directories are. Default: the working copy used during the study. To rebuild from the archive,
# extract results/phase2-slot-aware/raw/*.tar.xz into one directory and pass it as the first argument.
STUDY = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "explore/pilot/results/slot-study"
OUT = ROOT / "report"
DIRS = ["dev140-s291", "dev140-s292", "dev140-s293", "mixes-s291", "test-s291", "test-s292", "test-s293"]

BASE, FIXED, METHOD = "fifo-k1", "fifo-k1-split3", "slot-aware-k1-split3"
GRAY, ORANGE, BLUE = "#6b6b6b", "#f47230", "#257de0"   # shared pool / per-slot FIFO / per-slot slot-aware
INK, MUTED = "#191919", "#666666"


def load():
    """One dict per completed run: scalars for the text, per-task latencies for the CDF."""
    table = []
    for name in DIRS:
        results = STUDY / name / "results"
        if not (results / "plan.json").exists():
            continue
        design = read_json(results / "plan.json")["design"]
        state = read_json(results / "matrix-state.json")
        for job in design["jobs"]:
            position = state["jobs"][job["job_id"]]
            if position["state"] != "completed":
                continue
            attempt = results / position["attempt"]
            s = analyze_run(attempt)
            requests, tasks = s["request_rows"], s["task_rows"]
            counts = s["tasks"]["all"]["counts"]
            service = sum(r["model_service_s"] or 0 for r in requests)
            prefill = sum(r["prompt_ms"] or 0 for r in requests) / 1000
            generation = sum(r["predicted_ms"] or 0 for r in requests) / 1000
            transfers = s["cache"]["cache_transfers"] or {}
            decisions = [json.loads(line) for line in (attempt / "scheduler.jsonl").open()]
            everyone = s["tasks"]["all"]["latency"]["all"]["end_to_end_s"]   # all terminal tasks, timeouts included
            table.append({
                "dir": name, "scenario": job["scenario"], "seed": design["seed"], "arm": job["profile"],
                "audit_valid": s["audit"]["valid"],
                "offered": counts["offered"], "answered": counts["answered"], "correct": counts["correct"],
                "timeout": counts["timeout"], "failed": counts["failed"], "rejected": counts["rejected"],
                "steps": len(requests),
                "makespan_s": s["throughput"]["makespan_s"],
                "tasks_per_min": 60 * s["throughput"]["completed_per_s"],
                "all_p50": everyone["p50"], "all_p95": everyone["p95"], "all_mean": everyone.get("mean"),
                **{f"{g}_{q}": s["tasks"][g]["latency"]["all"]["end_to_end_s"][q] for g in ("short", "long")
                   for q in ("p50", "p95") if s["tasks"][g]["counts"]["offered"]},
                "status_counts": {k: v for k, v in counts.items() if v},
                "service_s": service, "prefill_s": prefill, "generation_s": generation,
                "other_s": service - prefill - generation,
                "prompt_tokens_computed": sum(r["prompt_n"] or 0 for r in requests),
                "prompt_tokens_cached": sum(r["cache_n"] or 0 for r in requests),
                "generated_tokens": sum(r["predicted_n"] or 0 for r in requests),
                # saves: every "saving prompt" line of the server log (D's parser only counts those inside an
                # "updating prompt cache" block and misses the shared pool's idle-slot saves); loads: D's parser
                "cache_saves": sum("saving prompt with length" in line for line in (attempt / "llama.log").open(errors="replace")),
                "cache_loads": transfers.get("cache_loads"),
                "kv_tokens_peak": s["resources"]["slot_tokens_peak"],
                "gpu_peak_mib": s["resources"]["gpu_peak_mib"],
                "host_rss_peak_mib": s["resources"]["host_rss_peak_mib"],
                "decision_ms_mean": s["policy"]["request_decision_ms"]["mean"],
                "decision_ms_max": s["policy"]["request_decision_ms"]["max"],
                "requests_resident": sum(bool(d.get("policy_slot_resident")) for d in decisions),
                "requests_displacing": sum(bool(d.get("policy_slot_evicted")) for d in decisions),
                "requests_waited_over_30s": sum((d.get("queue_ms") or 0) > 30000 for d in decisions),
                "latency": [{"type": t["task_type"], "answered": t["answered"], "s": t["end_to_end_s"]} for t in tasks],
            })
    return table


def style(plt):
    plt.rcParams.update({
        "font.family": "serif", "font.serif": ["Times New Roman", "Times", "Nimbus Roman", "DejaVu Serif"],
        "font.size": 8, "axes.labelsize": 8, "xtick.labelsize": 7.5, "ytick.labelsize": 7.5,
        "axes.spines.top": False, "axes.spines.right": False, "axes.linewidth": 0.6,
        "axes.edgecolor": MUTED, "xtick.color": MUTED, "ytick.color": INK, "axes.labelcolor": INK,
        "xtick.major.width": 0.6, "ytick.major.width": 0, "pdf.fonttype": 42, "savefig.bbox": "tight",
        "savefig.pad_inches": 0.02,
    })


def pick(table, directory, arm, scenario="mixed-queued"):
    return next(r for r in table if r["dir"] == directory and r["arm"] == arm and r["scenario"] == scenario)


def fig_breakdown(plt, table):
    """Stacked bars: service time split into prefill, generation and everything else."""
    arms = [(BASE, "FIFO, shared pool\n(baseline)"), (FIXED, "FIFO, per-slot KV\n(fixed cache policy)"),
            (METHOD, "Slot-aware, per-slot KV\n(method)")]
    parts = [("prefill_s", "prompt processing", "#257de0", ""), ("generation_s", "token generation", "#00b894", ""),
             ("other_s", "context moves, slot handling", "#f47230", "////")]
    fig, ax = plt.subplots(figsize=(3.35, 1.75))
    for y, (arm, label) in enumerate(arms):
        row, left = pick(table, "dev140-s291", arm), 0.0
        for key, _, color, hatch in parts:
            ax.barh(y, row[key], left=left, height=0.56, color=color, edgecolor="white", linewidth=1.0, hatch=hatch)
            if row[key] > 60:
                ax.text(left + row[key] / 2, y, f"{row[key]:.0f}", ha="center", va="center", fontsize=7.5,
                        color="white",
                        bbox=dict(boxstyle="round,pad=0.12", fc=color, ec="none") if hatch else None)
            left += row[key]
        ax.text(left + 10, y, f"{left:.0f} s", va="center", fontsize=7.5, color=INK)
    ax.set_yticks(range(len(arms)), [label for _, label in arms])
    ax.invert_yaxis()
    ax.set_xlim(0, 1000)
    ax.set_xlabel("Server time on requests (s), 140 tasks, seed 291")
    ax.xaxis.grid(True, color="#e3e3e3", linewidth=0.5)
    ax.set_axisbelow(True)
    handles = [plt.Rectangle((0, 0), 1, 1, fc=color, ec="white", hatch=hatch) for _, _, color, hatch in parts]
    ax.legend(handles, [name for _, name, _, _ in parts], loc="upper center", bbox_to_anchor=(0.36, 1.24), ncol=3,
              frameon=False, fontsize=7, handlelength=1.1, columnspacing=0.9, handletextpad=0.4)
    fig.savefig(OUT / "figures/breakdown.pdf")
    plt.close(fig)


def fig_arms(plt, table):
    """Makespan of every arm on the 140-task workload, seed 291."""
    order = [
        ("fifo-k1", "FIFO K=1 (baseline)", GRAY), ("fifo-k2", "FIFO K=2", GRAY), ("fifo-k4", "FIFO K=4", GRAY),
        ("fifo-k1-a6", "FIFO K=1, 6 active tasks", GRAY), ("fifo-k1-a3", "FIFO K=1, 3 active tasks", GRAY),
        ("fifo-k1-split3", "FIFO K=1 (fixed cache policy)", ORANGE),
        ("slot-aware-k1-split3", "Slot-aware K=1 (method)", BLUE),
        ("slot-aware-k1-split3-a6", "Slot-aware K=1, 6 active", BLUE),
        ("slot-aware-k1-split3-a3", "Slot-aware K=1, 3 active", BLUE),
        ("slot-aware-k2-split3", "Slot-aware K=2", BLUE), ("slot-aware-k3-split3", "Slot-aware K=3", BLUE),
    ]
    base = pick(table, "dev140-s291", BASE)["makespan_s"]
    fig, ax = plt.subplots(figsize=(3.35, 2.75))
    for y, (arm, label, color) in enumerate(order):
        value = pick(table, "dev140-s291", arm)["makespan_s"]
        main = arm in (BASE, METHOD)
        ax.barh(y, value, height=0.62, color=color, alpha=1.0 if main or color == ORANGE else 0.55)
        note = f"{value:.0f} s" if arm == BASE else f"{value:.0f} s ({(value / base - 1) * 100:+.0f}%)"
        ax.text(value + 12, y, note, va="center", fontsize=7.5, color=INK, fontweight="bold" if arm == METHOD else None)
    ax.set_yticks(range(len(order)), [label for _, label, _ in order])
    ax.get_yticklabels()[6].set_fontweight("bold")
    ax.invert_yaxis()
    ax.set_xlim(0, 1330)
    ax.set_xlabel("Makespan (s), 140 tasks, seed 291; lower is better")
    for y in (4.5, 5.5):
        ax.axhline(y, color="#d0d0d0", linewidth=0.5)
    handles = [plt.Rectangle((0, 0), 1, 1, fc=c) for c in (GRAY, ORANGE, BLUE)]
    ax.legend(handles, ["shared KV pool", "per-slot KV, FIFO order", "per-slot KV, slot-aware order"],
              loc="upper center", bbox_to_anchor=(0.3, 1.12), ncol=3, frameon=False, fontsize=7, handlelength=1.1,
              columnspacing=0.9, handletextpad=0.4)
    fig.savefig(OUT / "figures/arms.pdf")
    plt.close(fig)


def fig_cdf(plt, table):
    """Task latency CDFs over all offered tasks; a task that never answered never reaches the curve."""
    fig, axes = plt.subplots(1, 2, figsize=(3.35, 1.7), sharey=True)
    groups = [("Short tasks (n = 300)", ("gsm8k", "hotpotqa")), ("Long tasks (n = 120)", ("longqa",))]
    for ax, (title, types) in zip(axes, groups):
        for arm, color, label, dash in [(BASE, GRAY, "FIFO K=1, shared pool (baseline)", (0, (4, 2))),
                                        (METHOD, BLUE, "slot-aware, per-slot KV (method)", "-")]:
            rows = [t for d in ("dev140-s291", "dev140-s292", "dev140-s293") for t in pick(table, d, arm)["latency"]
                    if t["type"] in types]
            xs = sorted(t["s"] for t in rows if t["answered"])
            ys = [(i + 1) / len(rows) for i in range(len(xs))]
            ax.step([0] + xs, [0] + ys, where="post", color=color, linewidth=1.5, linestyle=dash, label=label)
        ax.set_title(title, fontsize=8, color=INK, pad=3)
        ax.set_xlim(0, 620)
        ax.set_ylim(0, 1.02)
        ax.set_xticks([0, 200, 400, 600])
        ax.yaxis.grid(True, color="#e3e3e3", linewidth=0.5)
        ax.set_axisbelow(True)
        ax.set_xlabel("Arrival to finish (s)")
    axes[0].set_ylabel("Share of offered tasks")
    axes[0].set_yticks([0, 0.25, 0.5, 0.75, 1.0])
    fig.subplots_adjust(wspace=0.12)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", bbox_to_anchor=(0.5, 1.13), ncol=2, frameon=False, fontsize=7,
               handlelength=2.2, columnspacing=1.2)
    fig.savefig(OUT / "figures/latency_cdf.pdf")
    plt.close(fig)


def main():
    (OUT / "figures").mkdir(exist_ok=True)
    (OUT / "data").mkdir(exist_ok=True)
    table = load()
    scalars = [{k: v for k, v in row.items() if k != "latency"} for row in table]
    (OUT / "data/runs.json").write_text(json.dumps(scalars, indent=1) + "\n")
    for row in scalars:
        print(f"{row['dir']:<12}{row['scenario']:<14}{row['arm']:<26}{row['answered']:>4}/{row['offered']:<4}"
              f"ok={row['correct']:<4}steps={row['steps']:<4}makespan={row['makespan_s']:7.1f} "
              f"svc={row['service_s']:6.1f} pre={row['prefill_s']:6.1f} gen={row['generation_s']:6.1f} "
              f"oth={row['other_s']:6.1f} p50/p95={row['all_p50']:.0f}/{row['all_p95']:.0f} "
              f"rss={row['host_rss_peak_mib']:.0f} gpu={row['gpu_peak_mib']:.0f} kv={row['kv_tokens_peak']}")
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib missing: run with `uv run --group analysis`; wrote data only")
        return
    style(plt)
    fig_breakdown(plt, table)
    fig_arms(plt, table)
    fig_cdf(plt, table)
    print("wrote report/data/runs.json and report/figures/{breakdown,arms,latency_cdf}.pdf")


if __name__ == "__main__":
    main()
