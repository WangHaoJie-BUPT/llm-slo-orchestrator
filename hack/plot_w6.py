from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
from statistics import median
from zipfile import ZipFile

import matplotlib
matplotlib.use("Agg")
from matplotlib import pyplot as plt
from matplotlib.ticker import FixedLocator, FuncFormatter, MaxNLocator, NullLocator


BASELINE = "#61758a"
CANDIDATE = "#087f79"
FAULT = "#ac4f2e"
GRID = "#dce5ea"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_rows(path):
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8", newline="\n")


def setup_axes(axis):
    axis.set_axisbelow(True)
    axis.grid(axis="y", color=GRID, linewidth=0.8)
    axis.spines[["top", "right"]].set_visible(False)
    axis.spines[["left", "bottom"]].set_color("#8ca0ac")


def save(figure, path):
    figure.savefig(path, dpi=200, facecolor="white")
    plt.close(figure)


def plot_routing(h1, h2, path):
    figure, axes = plt.subplots(1, 2, figsize=(9.2, 4.25), layout="constrained")
    figure.suptitle("Four-GPU routing comparisons", fontweight="bold", fontsize=16)
    comparisons = [
        (h1["pairs"], "round_robin", "least_outstanding", "ttft_p95_ms", "H1 · 48 requests/s", "TTFT p95 (ms)", ("round-robin", "least-outstanding")),
        (h2["pairs"], "baseline", "candidate", "goodput_rps", "H2 · 20 requests/s", "SLO goodput (requests/s)", ("least-queue", "SLO risk")),
    ]
    for axis, (pairs, baseline, candidate, metric, title, unit, labels) in zip(axes, comparisons, strict=True):
        values = [[pair[choice][metric] for pair in pairs] for choice in (baseline, candidate)]
        for index, (sample, color) in enumerate(zip(values, (BASELINE, CANDIDATE), strict=True)):
            axis.bar(index, median(sample), width=0.52, color=color, alpha=0.86)
            axis.scatter([index + offset for offset in (-0.12, -0.06, 0, 0.06, 0.12)], sample,
                         s=29, edgecolors=color, linewidth=1.05, color="white", zorder=3)
        axis.set(title=title, ylabel=unit, ylim=(0, max(max(sample) for sample in values) * 1.17))
        axis.set_xticks((0, 1), labels)
        setup_axes(axis)
    save(figure, path)


def plot_admission(root, h4, path):
    figure, (latency, attainment) = plt.subplots(2, 1, figsize=(8.7, 6.2), sharex=True, layout="constrained")
    figure.suptitle("H4 · Online protection at 72 requests/s", fontweight="bold", fontsize=16)
    for choice, label, color in (("accept", "Full admission", BASELINE), ("reject", "Priority admission", CANDIDATE)):
        bins = [[] for _ in range(9)]
        for pair in h4["pairs"]:
            client = root / "campaign" / "h4" / f"h4-{pair['seed']}-{choice}" / "client"
            run = pair["runs"][choice]
            manifest = read_json(client / "client-manifest.json")
            assert manifest["warmup_seconds"] == 12 and manifest["measurement_seconds"] == 36
            online = [row for row in read_rows(client / "requests.jsonl") if row["priority"] == "online-high" and row["at_s"] >= 12]
            assert len(online) == run["by_priority"]["online-high"]["attempts"]
            assert sum(meets_slo(row) for row in online) == run["by_priority"]["online-high"]["on_slo"]
            for row in online:
                bins[int((row["at_s"] - 12) // 4)].append(row)
        ttft = []
        slo = []
        for rows in bins:
            complete = sorted(row["ttft_ms"] for row in rows if row["outcome"] == "complete" and "ttft_ms" in row)
            ttft.append(complete[math.ceil(0.95 * len(complete)) - 1] if complete else math.nan)
            slo.append(100 * sum(meets_slo(row) for row in rows) / len(rows))
        times = range(2, 36, 4)
        latency.plot(times, ttft, color=color, marker="o", markersize=4.5, linewidth=2, label=label)
        attainment.plot(times, slo, color=color, marker="o", markersize=4.5, linewidth=2)
    latency.axhline(800, color=FAULT, linestyle="--", linewidth=1, label="800 ms TTFT target")
    latency.set(ylabel="Online TTFT p95 (ms)", yscale="log")
    latency.yaxis.set_major_locator(FixedLocator([400, 800, 2000, 5000, 8000]))
    latency.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.0f}"))
    latency.yaxis.set_minor_locator(NullLocator())
    latency.legend(frameon=False, ncols=3, loc="center", fontsize=9)
    attainment.set(xlabel="Seconds since measurement start (4-second bins)", ylabel="Online SLO attainment (%)", ylim=(0, 105))
    attainment.set_xticks(range(0, 37, 4))
    for axis in (latency, attainment):
        setup_axes(axis)
    save(figure, path)


def meets_slo(row):
    return row["outcome"] == "complete" and row.get("ttft_ms", math.inf) <= 800 and row.get("tpot_ms", math.inf) <= 80


def plot_fault(root, fault, path):
    figure, (health, goodput) = plt.subplots(2, 1, figsize=(8.7, 5.65), sharex=True, layout="constrained")
    figure.suptitle("GPU 0 process crash · 24 requests/s", fontweight="bold", fontsize=16)
    fault_at = datetime.fromisoformat(fault["fault"]["utc"])
    restart = (datetime.fromisoformat(fault["restart_requested"]["utc"]) - fault_at).total_seconds()
    removed = fault["removal_seconds"]
    eligible = fault["fault_to_eligible_seconds"]
    client = root / "fault" / "client"
    manifest = read_json(client / "client-manifest.json")
    offset = (datetime.fromisoformat(manifest["started_at"]) - fault_at).total_seconds()
    start = manifest["warmup_seconds"]
    stop = start + manifest["measurement_seconds"]
    limits = start + offset, stop + offset
    rows = [row for row in read_rows(client / "requests.jsonl") if start <= row["at_s"] < stop]
    assert len(rows) == fault["client"]["attempts"]
    assert sum(meets_slo(row) for row in rows) == fault["client"]["on_slo"]
    step = 4
    bin_count = math.ceil((stop - start) / step)
    counts = [0] * bin_count
    for row in rows:
        counts[int((row["at_s"] - start) // step)] += meets_slo(row)
    edges = [offset + min(start + step * index, stop) for index in range(bin_count + 1)]
    goodput.stairs([count / (edges[index + 1] - edges[index]) for index, count in enumerate(counts)],
                  edges, baseline=None, linewidth=2, color=CANDIDATE)
    health.step([limits[0], removed, eligible, limits[1]], [4, 3, 4, 4], where="post", color=BASELINE, linewidth=2.5)
    health.set(ylabel="Eligible replicas", yticks=(3, 4), ylim=(2.8, 4.44))
    goodput.set(xlabel="Seconds relative to process crash", ylabel="SLO goodput (requests/s)", xlim=limits, ylim=(0, 28))
    goodput.yaxis.set_major_locator(MaxNLocator(nbins=5, integer=True))
    events = ((0, "Crash"), (removed, f"Removed\n+{removed:.2f}s"), (restart, f"Restart requested\n+{restart:.2f}s"), (eligible, f"Readmitted\n+{eligible:.2f}s"))
    for index, (time, label) in enumerate(events):
        for axis in (health, goodput):
            axis.axvline(time, color=FAULT, linestyle="--", linewidth=0.8, alpha=0.8)
        align = "right" if index == 0 else "left" if index == 1 else "center"
        health.annotate(label, (time, 4.15), xytext=((-3 if index == 0 else 3 if index == 1 else 0), 0),
                        textcoords="offset points", ha=align, va="bottom", fontsize=8)
    for axis in (health, goodput):
        axis.axvspan(removed, eligible, color="#eff3f7", zorder=0)
        setup_axes(axis)
    save(figure, path)


def data_checks(work, first_archive, follow_archive):
    h1_root = work / "preflight-verified"
    h3_root = work / "h3-verified"
    h24_root = work / "h24-verified"
    first = read_json(h1_root / "summary.json")
    h3 = read_json(h3_root / "summary.json")
    h24 = read_json(h24_root / "summary.json")
    first_manifest = read_json(h1_root / "manifest.yaml")
    topologies = [read_json(root / "topology" / "environment.json") for root in (h1_root, h3_root, h24_root)]
    keys = ("git_commit", "git_status", "model_revision", "served_model", "metrics_interval", "devices", "backend", "vllm_version", "dtype", "gpu_memory_utilization", "max_model_len")
    assert all(all(env[key] == topologies[0][key] for key in keys) for env in topologies[1:])
    assert len(topologies[0]["devices"]) == 4 and topologies[0]["git_status"] == ""
    assert len(first["h1"]["pairs"]) == 5
    assert all(group["valid_timing_pairs"] == group["design"]["pairs"] == 5 for group in h24.values())
    assert all(len(group["replicates"]) == 5 for group in h3["results"].values())
    archives = {}
    for path in (first_archive, follow_archive):
        with ZipFile(path) as archive:
            assert archive.testzip() is None
        with path.open("rb") as source:
            archives[path.name] = {"sha256": hashlib.file_digest(source, "sha256").hexdigest(), "bytes": path.stat().st_size}
    return first, h3, h24, first_manifest, topologies, archives


def compact_live_results(group):
    pairs = []
    for pair in group["pairs"]:
        record = {key: pair[key] for key in ("seed", "baseline", "candidate", "client_timing_pass")}
        if "queue" in pair["runs"]:
            record["routing"] = {
                name: {key: run["overall"][key] for key in ("endpoint_counts", "completed", "on_slo")}
                for name, run in pair["runs"].items()
            }
        else:
            record["by_priority"] = {
                name: {priority: {key: stats[key] for key in ("attempts", "on_slo", "outcomes")}
                       for priority, stats in run["by_priority"].items() if stats["attempts"]}
                for name, run in pair["runs"].items()
            }
        pairs.append(record)
    return {key: group[key] for key in ("design", "valid_timing_pairs", "paired_effect")} | {"pairs": pairs}


def measured_totals(first, h3, h24):
    runs = [pair[variant] for pair in first["h1"]["pairs"] for variant in ("round_robin", "least_outstanding")]
    runs.append(first["fault"]["client"])
    runs.extend(run for group in h3["results"].values() for pair in group["replicates"] for run in pair.values())
    runs.extend(run["overall"] for group in h24.values() for pair in group["pairs"] for run in pair["runs"].values())
    outcomes = Counter()
    for run in runs:
        if sum(run["outcomes"].values()) != run["attempts"] or run["outcomes"].get("loadgen_shed", 0):
            raise ValueError("W6 measurement counts or load generation failed validation")
        outcomes.update(run["outcomes"])
    return {"replays": len(runs), "attempts": outcomes.total(), "outcomes": dict(outcomes)}


def main():
    parser = argparse.ArgumentParser(description="Generate W6 figures and compact evidence from verified extracts.")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--outputs", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    args = parser.parse_args()
    work, outputs, repo = args.work, args.outputs, args.repo
    run_id = "w6-4gpu-20261205"
    evidence = repo / "evidence" / run_id
    figures = repo / "docs" / "reports" / "figures" / "w6"
    evidence.mkdir(parents=True, exist_ok=True)
    figures.mkdir(parents=True, exist_ok=True)
    first, h3, h24, first_manifest, topologies, archives = data_checks(
        work, outputs / f"{run_id}-evidence.zip", outputs / f"{run_id}-remaining-evidence.zip")
    fault = first["fault"]
    shard_digests = dict(
        line.split(": sha256=", 1) for line in (work / "preflight-verified" / "environment-sha256.txt")
        .read_text(encoding="utf-8").splitlines() if line.startswith("model-")
    )
    assert len(shard_digests) == 4
    h2, h4 = h24["h2"], h24["h4"]
    plot_routing(first["h1"], h2, figures / "routing-comparisons.png")
    plot_admission(work / "h24-verified", h4, figures / "priority-admission.png")
    plot_fault(work / "preflight-verified", fault, figures / "fault-timeline.png")

    topology = topologies[0]
    checks = {
        "clean_recorded_commit_and_same_model_revision": all(env["git_status"] == "" and env["git_commit"] == topology["git_commit"] and env["model_revision"] == topology["model_revision"] for env in topologies),
        "four_recorded_vllm_devices": all(env["backend"] == "vllm" and len(set(env["devices"])) == 4 for env in topologies),
        "five_pairs_h1": len(first["h1"]["pairs"]) == 5 and all(pair["round_robin"]["attempts"] == pair["least_outstanding"]["attempts"] for pair in first["h1"]["pairs"]),
        "five_valid_pairs_h2": h2["valid_timing_pairs"] == 5,
        "five_repeats_per_h3_workload_and_strategy": all(len(group["replicates"]) == 5 and all(set(pair) == {"least-queue", "slo-off", "slo-on"} for pair in group["replicates"]) for group in h3["results"].values()),
        "five_valid_pairs_h4": h4["valid_timing_pairs"] == 5,
        "fault_removed_and_readmitted": not fault["removed"]["endpoints"]["gpu-0"] and fault["eligible"]["endpoints"]["gpu-0"] and fault["removal_seconds"] < fault["fault_to_eligible_seconds"],
        "request_id_retry_boundary": bool(fault["incomplete_streams"] and fault["retry_successes"])
            and all(request["router_attempts"] == 1 for request in fault["incomplete_streams"])
            and all(request["router_attempts"] == 2 for request in fault["retry_successes"]),
    }
    stop = next(event["utc"] for event in read_rows(work / "h24-verified" / "topology" / "timeline.jsonl") if event["event"] == "stopped")
    write_json(evidence / "manifest.yaml", {
        "run_id": run_id, "evidence_level": "L3", "git_commit": topology["git_commit"], "git_dirty": False,
        "model": topology["served_model"], "model_revision": topology["model_revision"], "dtype": topology["dtype"],
        "vllm_version": topology["vllm_version"], "model_shards_sha256": shard_digests, "versions_lock_sha256": first_manifest["versions_lock_sha256"],
        "topology": {"hosts": 1, "accelerators": 4, "gpu_model": "NVIDIA RTX PRO 6000 Blackwell Server Edition", "tensor_parallel_size_per_replica": 1},
        "metrics_interval": topology["metrics_interval"], "max_model_len": topology["max_model_len"],
        "gpu_memory_utilization": topology["gpu_memory_utilization"],
        "start_utc": first_manifest["start_utc"], "end_utc": stop,
        "seeds": {"h1": first_manifest["h1"]["seeds"], "h2": [pair["seed"] for pair in h2["pairs"]],
                  "h3": [pair["slo-off"]["seed"] for pair in h3["results"]["balanced"]["replicates"]],
                  "h4": [pair["seed"] for pair in h4["pairs"]], "fault": [first_manifest["fault"]["seed"]]},
        "cleanup": "GPU replica supervisor stopped and cloud instance confirmed powered off",
        "local_raw_archives": archives,
    })
    write_json(evidence / "summary.json", {
        "run_id": run_id, "evidence_level": "L3", "status": "passed" if all(checks.values()) else "failed", "checks": checks,
        "status_scope": "Validation of recorded comparisons. Hypothesis results are reported separately.",
        "measured": measured_totals(first, h3, h24),
        "h1": first["h1"], "h2": compact_live_results(h2), "h4": compact_live_results(h4),
        "h3": {"campaign": h3["campaign"], "results": {name: {"medians": group["medians"], "paired_affinity_effect": group["paired_affinity_effect"]} for name, group in h3["results"].items()}},
        "fault_recovery": {key: fault[key] for key in ("removal_seconds", "restart_to_eligible_seconds", "fault_to_eligible_seconds", "client", "outcomes_by_phase")} |
            {"retry_success_count": len(fault["retry_successes"]), "incomplete_stream_count": len(fault["incomplete_streams"])},
    })
    assert all(checks.values()), checks


if __name__ == "__main__":
    main()
