"""Plot paired GPU follow-up results from the checked summary JSON."""
import argparse
import json
from pathlib import Path
from statistics import median

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

BLUE = '#205e88'
TEAL = '#087f76'
GRAY = '#6a7a88'
GRID = '#dbe4e9'


def paired_points(axis, values, labels, xlabel, title, unit):
    for index, sample in enumerate(values):
        lo, hi = min(sample), max(sample)
        axis.hlines(index, lo, hi, color=TEAL, linewidth=2, zorder=2)
        axis.scatter(sample, [index] * len(sample), color='white', edgecolors=TEAL, linewidths=1.15, s=36, zorder=3)
        middle = median(sample)
        axis.scatter([middle], [index], color=TEAL, marker='D', s=45, zorder=4)
        axis.annotate(f'{middle:+.0f}{unit}', (middle, index), xytext=(0, 10), textcoords='offset points', ha='center', fontsize=9, color=TEAL)
    axis.set_title(title, loc='left', fontweight='bold', fontsize=12, pad=10)
    axis.set_yticks(range(len(labels)), labels)
    axis.set_ylim(len(labels) - .4, -.65)
    axis.axvline(0, color=GRAY, linewidth=1, linestyle='--', zorder=1)
    axis.set_xlabel(xlabel)
    axis.margins(x=.18)
    axis.grid(axis='x', color=GRID, linewidth=.7, zorder=0)


def plot(data, output):
    suites = data['suites']
    if set(suites) != {'ablation', 'hotspot', 'fault'} or any(len(cases) != 5 for cases in suites.values()):
        raise ValueError('Four-GPU figure requires all five seeds in each suite')
    figure = plt.figure(figsize=(10.2, 8.3), layout='constrained')
    panels = figure.add_gridspec(2, 2, height_ratios=(.86, 1))
    latency = figure.add_subplot(panels[0, :])
    hotspot = figure.add_subplot(panels[1, 0])
    fault = figure.add_subplot(panels[1, 1])
    figure.suptitle('Single-host inference on four GPUs', fontsize=18, fontweight='bold')
    h1 = suites['ablation'].values()
    series = [(first, second) for first, second in [('2s-zero', '2s-penalty'), ('500ms-zero', '500ms-penalty'),
                                                       ('2s-zero', '500ms-zero'), ('2s-penalty', '500ms-penalty')]]
    values = [[case[second]['ttft_p95_ms'] - case[first]['ttft_p95_ms'] for case in h1] for first, second in series]
    paired_points(latency, values, ['Enable token penalty at 2 s', 'Enable token penalty at 500 ms',
                                    'Sample every 500 ms, penalty off', 'Sample every 500 ms, penalty on'],
                  'Change in TTFT p95 (ms)', 'Routing settings at 48 requests/s', ' ms')

    for axis, title, baseline, candidate, samples, ylabel in (
        (hotspot, 'Hotspot at 80 requests/s', 'Affinity off', 'Affinity on',
         [(group['affinity-off']['goodput_rps'], group['affinity-on']['goodput_rps']) for group in suites['hotspot'].values()],
         'SLO goodput (requests/s)'),
        (fault, 'Replica loss at 48 requests/s', 'Four replicas', 'Three replicas',
         [(group['control']['degraded_window']['slo_attainment_pct'], group['injected']['degraded_window']['slo_attainment_pct']) for group in suites['fault'].values()],
         'SLO attainment (%)'),
    ):
        for first, second in samples:
            axis.plot([0, 1], [first, second], color=GRAY, alpha=.55, linewidth=1.2)
            axis.scatter([0, 1], [first, second], color=[BLUE, TEAL], s=32, zorder=3)
        for index, label in enumerate((baseline, candidate)):
            middle = median([pair[index] for pair in samples])
            axis.scatter([index], [middle], color=[BLUE, TEAL][index], marker='D', edgecolors='white', linewidths=1.2, s=85, zorder=4)
        axis.set_xticks([0, 1], [baseline, candidate])
        axis.set_ylabel(ylabel)
        axis.set_xlim(-.35, 1.35)
        axis.set_ylim(0, max(max(pair) for pair in samples) * 1.12)
        axis.set_title(title, loc='left', fontweight='bold', fontsize=12, pad=10)
        axis.grid(axis='y', color=GRID, linewidth=.7)
    for axis in (latency, hotspot, fault):
        axis.spines[['top', 'right']].set_visible(False)
        axis.spines[['left', 'bottom']].set_color('#a2adb4')
        axis.set_axisbelow(True)
    figure.savefig(output, dpi=200, facecolor='white')
    plt.close(figure)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('summary', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    plot(json.loads(args.summary.read_text(encoding='utf-8')), args.output)
