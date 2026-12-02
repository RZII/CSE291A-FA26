"""Generate print-scale Phase 2 figures and regenerate their source tables."""

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from scripts.phase2_metrics import export_comparison, number

COLOURS = ("#245a81", "#a04d26", "#14776f", "#68428a", "#927009", "#514b43")
MARKERS = ("o", "s", "^", "D", "v", "P")
HATCHES = ("", "///", "...", "\\\\", "xx", "--", "++")
GROUPS = {"fifo": "FIFO", "kv": "Request KV", "adaptive-k": "Adaptive + request",
          "working-set": "Task + request", "agentgate": "AgentGate",
          1: "FIFO", 2: "Request KV", 3: "Task + request", 4: "AgentGate", 5: "Adaptive + request"}


def method(row, *, include_k=False):
    group = row.get("group")
    if isinstance(group, str) and group.isdigit():
        group = int(group)
    label = GROUPS.get(group, str(row.get("policy") or group))
    return f"{label} K={row['k']}" if include_k and row.get("k") is not None else label


def display_rate(value):
    return f"{value:g}" if number(value) else str(value)


def values(row, metric):
    stats = row["metrics"].get(metric, {})
    return stats.get("mean"), stats.get("sd")


def clean_ax(ax):
    ax.set_axisbelow(True)
    ax.grid(axis="y", color="#e0e0e0", linewidth=0.45)
    ax.spines[["top", "right"]].set_visible(False)


def plotted(ax, rows, metric, ylabel, *, small_legend=False, include_k=False):
    usable = [(row, *values(row, metric)) for row in rows if number(values(row, metric)[0])]
    if not usable:
        ax.set_visible(False)
        return False
    labels = [f"{row['scenario']}\n{display_rate(row['arrival_rate'])}" for row in rows]
    labels = list(dict.fromkeys(labels))
    methods = list(dict.fromkeys(method(row, include_k=include_k) for row, _, _ in usable))
    width = 0.76 / len(methods)
    for method_index, label in enumerate(methods):
        entries = [(row, y, sd) for row, y, sd in usable if method(row, include_k=include_k) == label]
        centers = [labels.index(f"{row['scenario']}\n{display_rate(row['arrival_rate'])}")
                   + width * (method_index - (len(methods) - 1) / 2) for row, _, _ in entries]
        colour = COLOURS[method_index % len(COLOURS)]
        heights = [y for _, y, _ in entries]
        ax.bar(centers, heights, width * .96, color=colour, label=label,
               hatch=HATCHES[method_index % len(HATCHES)], edgecolor="#202020", linewidth=0.35)
        observed = [(x, y, sd) for x, y, (_, _, sd) in zip(centers, heights, entries) if number(sd)]
        if observed:
            ax.errorbar([x for x, _, _ in observed], [y for _, y, _ in observed],
                        yerr=[sd for _, _, sd in observed], fmt="none", ecolor="#151515", capsize=2, lw=0.7)
    ax.set_ylabel(ylabel)
    ax.set_xticks(range(len(labels)), labels, rotation=35 if len(labels) > 4 else 0,
                  ha="right" if len(labels) > 4 else "center")
    if small_legend:
        ax.legend(frameon=False, fontsize=6.5, ncols=min(2, len(methods)))
    clean_ax(ax)
    return True


def chart_conditions(plt, conditions, title, metrics, **kwargs):
    visible_metrics = [(metric, label) for metric, label in metrics
                       if any(number(values(row, metric)[0]) for row in conditions)]
    if not visible_metrics:
        return None
    fig, axes = plt.subplots(len(visible_metrics), 1, figsize=(3.35, 1.28 + 1.48 * len(visible_metrics)),
                             layout="constrained", squeeze=False)
    for index, (axis, (metric, ylabel)) in enumerate(zip(axes.flat, visible_metrics)):
        plotted(axis, conditions, metric, ylabel, small_legend=index == 0, **kwargs)
    fig.suptitle(title)
    return fig


def sweep(plt, conditions):
    groups = defaultdict(list)
    for row in conditions:
        if str(row["group"]) in {"1", "fifo"} and number(row.get("k")):
            groups[(row["scenario"], row["arrival_rate"])].append(row)
    fig, ax = plt.subplots(figsize=(3.35, 2.2), layout="constrained")
    visible = False
    for i, ((scenario, rate), rows) in enumerate(groups.items()):
        entries = [(row["k"], *values(row, "correct_per_s")) for row in sorted(rows, key=lambda x: x["k"])
                   if number(values(row, "correct_per_s")[0])]
        if not entries:
            continue
        visible = True
        ks, means, sds = zip(*entries)
        colour = COLOURS[i % len(COLOURS)]
        ax.plot(ks, means, color=colour, marker=MARKERS[i % len(MARKERS)], markersize=3,
                linestyle=("-", "--", "-.", ":")[i % 4], label=f"{scenario} / {display_rate(rate)}")
        with_sd = [(k, mean, sd) for k, mean, sd in entries if number(sd)]
        if with_sd:
            k, mean, sd = zip(*with_sd)
            ax.errorbar(k, mean, yerr=sd, fmt="none", ecolor=colour, capsize=2, lw=0.8)
    if not visible or not any(len(rows) > 1 for rows in groups.values()):
        plt.close(fig)
        return None
    ax.set_xticks(sorted({row["k"] for rows in groups.values() for row in rows}))
    ax.set_xlabel("Fixed model-request limit K")
    ax.set_ylabel("Correct tasks/s")
    ax.legend(frameon=False, fontsize=6.5)
    ax.set_title("FIFO concurrency sweep")
    clean_ax(ax)
    return fig


def outcomes(plt, conditions):
    if not conditions:
        return None
    categories = (
        ("correct", "Correct, completed"),
        ("incorrect", "Incorrect, completed"),
        ("completed_without_answer", "Completed without answer"),
        ("failed", "Failed"),
        ("timeout", "Timeout"),
        ("rejected", "Rejected"),
        ("cancelled", "Cancelled"),
    )
    fig, ax = plt.subplots(figsize=(3.35, max(2.35, 1.3 + .18 * len(conditions))), layout="constrained")
    position = list(range(len(conditions)))
    left = [0.0] * len(conditions)
    for i, (category, label) in enumerate(categories):
        heights = [values(row, category)[0] for row in conditions]
        if not all(number(value) for value in heights) or not any(heights):
            continue
        ax.barh(position, heights, left=left, height=0.72, color=COLOURS[i % len(COLOURS)],
                edgecolor="#2a2a2a", linewidth=0.35, hatch=HATCHES[i], label=label)
        left = [a + b for a, b in zip(left, heights)]
    ax.set_yticks(position, [f"{row['scenario']} · {method(row, include_k=True)}" for row in conditions], fontsize=6.5)
    ax.invert_yaxis()
    ax.set_xlabel("Tasks per run (repeat mean)")
    ax.set_title("Task outcomes")
    if ax.containers:
        ax.legend(frameon=False, fontsize=6, ncols=2)
    clean_ax(ax)
    return fig


def timeline(plt, summary, metrics, title):
    available = []
    for key, ylabel in metrics:
        observed = [(row["elapsed_s"], row[key], row.get("decision_reason"), row.get("feedback_window_valid"))
                    for row in summary["timeline"] if number(row.get(key))]
        if observed:
            available.append((ylabel, observed))
    if not available:
        return None
    fig, axes = plt.subplots(len(available), 1, figsize=(3.35, 1.0 + 1.38 * len(available)),
                             sharex=True, layout="constrained", squeeze=False)
    for i, (ax, (ylabel, observed)) in enumerate(zip(axes.flat, available)):
        ts, xs, _, _ = zip(*observed)
        ax.step(ts, xs, where="post", lw=1.2, color=COLOURS[i])
        for time_s, value, reason, window in observed:
            if window is True:
                ax.plot(time_s, value, marker="|", markersize=7, color="#222222", lw=0)
            if (reason and ylabel == "Model-request K"
                    and str(reason).startswith(("increase_", "decrease_", "fixture_increase"))):
                ax.annotate(str(reason).replace("_", " "), (time_s, value), xytext=(2, 4),
                            textcoords="offset points", fontsize=5.5, rotation=25)
        ax.set_ylabel(ylabel)
        clean_ax(ax)
    axes[-1][0].set_xlabel("Seconds from replay start")
    fig.suptitle(title)
    return fig


def save(plt, figure, directory, name, fixture):
    if figure is None:
        return []
    if fixture:
        figure.text(.50, .50, "TEST FIXTURE / SYNTHETIC", color="#843229", size=10,
                    alpha=.32, ha="center", va="center", rotation=24, weight="bold")
    outputs = []
    for extension in ("pdf", "png"):
        path = directory / f"{name}.{extension}"
        figure.savefig(path, dpi=320)
        outputs.append(path.name)
    plt.close(figure)
    return outputs


def plot_runs(run_dirs, output_dir):
    out = Path(output_dir)
    comparison = export_comparison(run_dirs, out)
    if not comparison["valid"]:
        raise ValueError("comparison failed integrity checks: " + "; ".join(comparison["errors"]))
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fixture = all(row["run"]["mode"] == "fixture" for row in comparison["runs"])
    folder = out / ("test-fixture-figures" if fixture else "figures")
    folder.mkdir(exist_ok=True)
    plt.rcParams.update({"font.family": "serif", "font.size": 8, "axes.titlesize": 9, "axes.labelsize": 8,
                         "xtick.labelsize": 7, "ytick.labelsize": 7, "pdf.fonttype": 42})
    rows = comparison["conditions"]
    figures = {
        "fifo-k-sweep": sweep(plt, rows),
        "arrival-rate": chart_conditions(plt, rows, "Arrival-rate sensitivity", [
            ("correct_per_s", "Correct tasks/s"), ("timeout", "Timed-out tasks")], include_k=True),
        "end-to-end-latency": chart_conditions(plt, rows, "End-to-end latency", [
            ("short_success_task_p50_s", "Short successful p50 (s)"),
            ("short_success_task_p95_s", "Short successful p95 (s)"),
            ("long_success_task_p50_s", "Long successful p50 (s)"),
            ("long_success_task_p95_s", "Long successful p95 (s)")], include_k=True),
        "outcomes": outcomes(plt, rows),
        "cache": chart_conditions(plt, rows, "Observable runtime reuse and prompt work", [
            ("long_continuation_weighted_reuse", "Long continuation reuse"),
            ("prompt_n_mean", "Prompt tokens/request"),
            ("prompt_ms_mean", "Prompt compute (ms/request)")], include_k=True),
        "memory": chart_conditions(plt, rows, "Sampled peak memory", [
            ("gpu_peak_mib", "GPU memory (MiB)"), ("host_rss_peak_mib", "Server RSS (MiB)")], include_k=True),
        "ablation": chart_conditions(plt, [r for r in rows if r["stage"] == "final"], "Policy ablation", [
            ("correct_per_s", "Correct tasks/s"), ("correctness_rate", "Correct/offered"),
            ("task_p95_s", "All-task p95 (s)")]),
        "fairness": chart_conditions(plt, rows, "Short- and long-task fairness", [
            ("short_waiting_until_exit_p95_s", "Short waiting p95 (s)"),
            ("long_waiting_until_exit_p95_s", "Long waiting p95 (s)"),
            ("short_correctness_rate", "Short correct/offered"),
            ("long_correctness_rate", "Long correct/offered"),
            ("short_timeout_rate", "Short timeout/offered"),
            ("long_timeout_rate", "Long timeout/offered")], include_k=True),
    }
    output_names = []
    for name, figure in figures.items():
        output_names.extend(save(plt, figure, folder, name, fixture))
    for summary in comparison["runs"]:
        label = summary["run"].get("job_id") or Path(summary["run"]["directory"]).name
        suffix = hashlib.sha256(summary["run"]["directory"].encode()).hexdigest()[:8]
        stem = "".join(c if c.isascii() and (c.isalnum() or c in "-_") else "_" for c in label)
        policy = summary["policy"]
        if policy["working_set_peak_tokens"] is not None:
            output_names.extend(save(plt, timeline(plt, summary, (
                ("working_set_tokens", "Working set (tokens)"),
                ("unfinished_agents", "Unfinished agents"),
            ), "Estimated task working set"), folder, f"working-set-{stem}-{suffix}", fixture))
        if policy["feedback_windows_observed"] or policy["k_changes"]:
            output_names.extend(save(plt, timeline(plt, summary, (
                ("k_current", "Model-request K"),
            ), "Adaptive K and feedback windows"), folder, f"adaptive-k-{stem}-{suffix}", fixture))
    manifest = {"fixture": fixture, "comparison": "../comparison.json", "figures": output_names,
                "run_dirs": [r["run"]["directory"] for r in comparison["runs"]],
                "repeat_error_bars": "sample standard deviation across repetitions when n >= 2"}
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return folder


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dirs", type=Path, nargs="+")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(plot_runs(args.run_dirs, args.output_dir))
    except (ImportError, ValueError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
