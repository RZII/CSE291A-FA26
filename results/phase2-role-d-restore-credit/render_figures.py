"""Render slide figures from the published independent development recomputation."""
import json
from pathlib import Path

import matplotlib.pyplot as plt

ROOT = Path(__file__).parent
ARMS = (
    ('fifo-k1', 'FIFO K1', '#46566b'),
    ('agentgate-b65536-r2-elastic-original', 'Original elasticity', '#007e78'),
    ('agentgate-b65536-r2-elastic-credit', 'Restore Credit', '#9e4716'),
)
METRICS = (
    ('long_service_s', 'Long model service', 's / request', 2),
    ('correct_per_min', 'Correct throughput', 'correct tasks / min', 2),
    ('short_p95_s', 'Short-task p95', 's', 1),
)


def draw(axis, values, labels, colors, precision, unit):
    bars = axis.barh(labels, values, color=colors, height=.55)
    axis.invert_yaxis()
    axis.set_xlim(0, max(values) * 1.28)
    axis.set_xlabel(unit, color='#425068')
    axis.bar_label(bars, labels=[f'{value:,.{precision}f}' for value in values], padding=5)
    axis.grid(axis='x', color='#dfe5ec', linewidth=.6)
    axis.set_axisbelow(True)
    axis.tick_params(length=0, pad=5)
    for edge in axis.spines.values():
        edge.set_visible(False)


def main():
    source = json.loads((ROOT / 'gpu/independent-results.json').read_text())
    destination = ROOT / 'figures'
    destination.mkdir(exist_ok=True)
    plt.rcParams.update({'font.size': 11, 'text.color': '#17263b', 'axes.titleweight': 'bold'})

    figure, axes = plt.subplots(2, 3, figsize=(13.6, 6.1), layout='constrained')
    figure.suptitle('Restore Credit speeds up queued long requests and increases short-task p95',
                    fontsize=17, fontweight='bold')
    for stripe, (rate, label) in zip(axes, (('light', 'Light'), ('queued', 'Queued'))):
        for axis, (metric, title, unit, precision) in zip(stripe, METRICS):
            values = [source['by_rate'][rate][arm][metric] for arm, _, _ in ARMS]
            draw(axis, values, [name for _, name, _ in ARMS], [color for _, _, color in ARMS], precision, unit)
            axis.set_title(f'{label} · {title}', loc='left', fontsize=11)
    figure.supxlabel('Development set  •  3 matched traces per load  •  Means of run-level metrics', fontsize=10)
    figure.savefig(destination / 'matched-development.png', dpi=200)
    plt.close(figure)

    policies = [(arm, name, color) for arm, name, color in ARMS[1:]]
    total = [[row for row in source['runs'] if row['arm'] == arm] for arm, _, _ in policies]
    labels = [name for _, name, _ in policies]
    colors = [color for _, _, color in policies]
    figure, axes = plt.subplots(1, 2, figsize=(10.8, 3.3), layout='constrained')
    figure.suptitle('Restore Credit reduces logical budget exceedances during restoration',
                    fontsize=15, fontweight='bold')
    draw(axes[0], [sum(r['restores_over_budget'] for r in rows) for rows in total],
         labels, colors, 0, 'events across 6 runs')
    axes[0].set_title('Restorations above 65,536 tokens', loc='left', fontsize=11)
    draw(axes[1], [max(r['restore_peak_tokens'] for r in rows) for rows in total],
         labels, colors, 0, 'logical working-set tokens')
    axes[1].axvline(65536, color='#425068', linewidth=1.1, linestyle='--')
    axes[1].set_title('Peak logical working set at restoration', loc='left', fontsize=11)
    figure.supxlabel('Dashed line shows the logical task budget. Request-level KV uses a separate budget.',
                      fontsize=10)
    figure.savefig(destination / 'restore-budget.png', dpi=200)
    plt.close(figure)


if __name__ == '__main__':
    main()
