#!/usr/bin/env python3
"""Rebuild compact W6 follow-up evidence from the pinned private archive (Python 3.12+)."""
import argparse
from collections import Counter
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import median
import tarfile
from tempfile import TemporaryDirectory


RUN_ID = "w6-followup-20261205"
ARCHIVE_SHA256 = "bdf8083215ae761528789c48e70fcfe27d5b8c88dab6fe69bd7c78c940353a60"
VARIANTS = {
    "ablation": ("2s-zero", "2s-penalty", "500ms-zero", "500ms-penalty"),
    "hotspot": ("affinity-off", "affinity-on"),
    "fault": ("control", "injected"),
}


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    with path.open("rb") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def p95(values):
    values = sorted(values)
    return values[math.ceil(len(values) * 0.95) - 1]


def metrics(requests, seconds):
    complete = [r for r in requests if r["outcome"] == "complete"]
    good = sum(r["ttft_ms"] <= 800 and r["tpot_ms"] <= 80 for r in complete)
    return {
        "attempts": len(requests), "on_slo": good, "outcomes": Counter(r["outcome"] for r in requests),
        "goodput_rps": good / seconds, "slo_attainment_pct": 100 * good / len(requests),
        "ttft_p95_ms": p95(r["ttft_ms"] for r in complete), "tpot_p95_ms": p95(r["tpot_ms"] for r in complete),
    }


def hotspot(case, snapshots, requests, trace):
    def delta(metric):
        total = 0
        for gpu in range(4):
            for phase, sign in (("before", -1), ("after", 1)):
                lines = (case / f"gpu-{gpu}-{phase}.prom").read_text(encoding="utf-8").splitlines()
                values = [float(line.split()[-1]) for line in lines if line.startswith(f"vllm:prefix_cache_{metric}_total{{")]
                if not values:
                    raise ValueError(f"Missing prefix counter for {case.name}")
                total += sign * sum(values)
        return int(total)

    hits, queries = delta("hits"), delta("queries")
    if not 0 <= hits <= queries or not queries:
        raise ValueError("Invalid prefix cache counters")
    counts = Counter(r["endpoint"] for r in requests if trace[int(r["id"].split("-")[-1])]["prefix_key"] == "group-0")
    main, count = counts.most_common(1)[0]
    start, last, longest = None, 0, 0
    for elapsed, endpoints in snapshots:
        if next(e["waiting"] for e in endpoints if e["id"] == main):
            if start is None or elapsed - last > 0.6:
                start = elapsed
            longest = max(longest, elapsed - start)
        else:
            start = None
        last = elapsed
    return {
        "cache_hits": hits, "cache_queries": queries, "cache_hit_pct": 100 * hits / queries,
        "hot_prefix_count": counts.total(), "hot_prefix_dominant_pct": 100 * count / counts.total(),
        "hot_endpoint_longest_wait_seconds": longest,
        "busiest_waiting_p95": p95(max(e["waiting"] for e in group) for _, group in snapshots),
    }


def fault_metrics(case, requests, origin):
    events = rows(case / "topology/timeline.jsonl")
    crash, restart = [datetime.fromisoformat(e["utc"]) for e in events if e["event"] in ("fault_injected", "restart_requested")]
    changes = [e for e in events if e["event"] == "router_eligibility"]
    if [e["endpoints"]["gpu-0"] for e in changes] != [True, False, True]:
        raise ValueError("Missing four-to-three recovery")
    removed, restored = [datetime.fromisoformat(e["utc"]) for e in changes[1:]]
    if not crash < removed < restart < restored:
        raise ValueError("Invalid recovery timestamps")
    attempts = Counter(re.findall(r"\brequest_id=([^ ]+) endpoint=", (case / "topology/router.log").read_text(encoding="utf-8")))
    broken = [r["id"] for r in requests if r["outcome"] == "incomplete_stream"]
    retried = [r["id"] for r in requests if r["outcome"] == "complete" and r.get("retry_count") == "1"]
    if not broken or not retried or any(attempts[i] != 1 for i in broken) or any(attempts[i] != 2 for i in retried):
        raise ValueError("Unexpected retry behavior")
    return {
        "interrupted": len(broken), "successful_fallback": len(retried),
        "crash_to_removed_seconds": (removed - crash).total_seconds(),
        "restart_to_readmitted_seconds": (restored - restart).total_seconds(),
        "crash_to_readmitted_seconds": (restored - crash).total_seconds(),
    }, ((removed - origin).total_seconds(), (restored - origin).total_seconds())


def collect(root, archive_size):
    plan = read(root / "w6-followup-calibration/design.json")
    formal = root / "w6-followup-formal"
    raw = read(formal / "summary.json")
    env = read(formal / "topology/environment.json")
    if raw["backend"] != "vllm" or set(raw["suites"]) != set(VARIANTS):
        raise ValueError("Incomplete vLLM campaign")
    fields = ("git_commit", "model_revision", "served_model", "dtype", "vllm_version", "max_model_len", "gpu_memory_utilization")
    topologies = [formal / "topology", *sorted(formal.glob("fault-*/topology"))]
    for path in topologies:
        other = read(path / "environment.json")
        if (other["git_status"] or other["backend"] != "vllm" or len(set(other["devices"])) != 4
                or any(other[k] != env[k] for k in fields)):
            raise ValueError("Unexpected topology or revision")

    runs, counts, salts = {}, Counter(), set()
    for suite, groups in raw["suites"].items():
        if len(groups) != 5:
            raise ValueError("Expected five seeds per suite")
        runs[suite] = {}
        for seed, variants in sorted(groups.items()):
            if set(variants) != set(VARIANTS[suite]):
                raise ValueError("Incomplete paired variants")
            trace_path = formal / f"{suite}-{seed}.jsonl"
            digest = hashlib.sha256(trace_path.read_bytes()).hexdigest()
            trace = rows(trace_path)
            results, replies = {}, {}
            for variant in VARIANTS[suite]:
                case = formal / f"{suite}-{seed}-{variant}"
                client = case / "client"
                m = read(client / "client-manifest.json")
                if (m["git_dirty"] or m["git_commit"] != env["git_commit"] or not m["tokenizer_verified"]
                        or m["cache_salt"] in salts or m["trace_sha256"] != digest or m["loadgen_workers"] != 4):
                    raise ValueError(f"Invalid client provenance for {case.name}")
                salts.add(m["cache_salt"])
                start, duration = m["warmup_seconds"], m["measurement_seconds"]
                origin = datetime.fromisoformat(m["scheduled_replay_origin_utc"])
                requests = rows(client / "requests.jsonl")
                if len(requests) != len(trace) or len({r["id"] for r in requests}) != len(trace):
                    raise ValueError("Missing or duplicate requests")
                measured = [r for r in requests if start <= r["at_s"] < start + duration]
                reply = metrics(measured, duration)
                reply["send_lag_p95_ms"] = p95(r["send_lag_ms"] for r in measured)
                if (reply["send_lag_p95_ms"] > 40 or "loadgen_shed" in reply["outcomes"]
                        or any(reply[k] != variants[variant][k] for k in ("attempts", "on_slo", "outcomes"))):
                    raise ValueError(f"Invalid timing or request counts for {case.name}")
                counts.update(reply["outcomes"])
                status = rows(case / "router-status.jsonl")
                strategy = "round-robin" if suite == "fault" else "slo-prefix-affinity"
                if not status or any(len(s["endpoints"]) != 4 or s["strategy"] != strategy for s in status):
                    raise ValueError("Missing endpoint or strategy evidence")
                snapshots = [((datetime.fromisoformat(s["sampled_utc"]) - origin).total_seconds(), s["endpoints"]) for s in status]
                snapshots = [(t, es) for t, es in snapshots if start <= t < start + duration]
                if suite == "hotspot":
                    reply.update(hotspot(case, snapshots, measured, trace))
                elif suite == "ablation":
                    reply["metric_age_p95_ms"] = p95(e["metricAgeMs"] for _, es in snapshots for e in es)
                else:
                    replies[variant] = measured
                    if variant == "injected":
                        events, (begin, end) = fault_metrics(case, measured, origin)
                        reply.update(events)
                results[variant] = reply
            for variant, measured in replies.items():
                window = [r for r in measured if begin <= r["at_s"] < end]
                results[variant]["degraded_window"] = metrics(window, end - begin)
            runs[suite][seed] = {"trace_sha256": digest, **results}

    def paired(suite, a, b, *keys):
        def value(row, variant, key):
            r = row[variant]
            return (r["degraded_window"] if suite == "fault" else r)[key]
        return {k: median(value(row, b, k) - value(row, a, k) for row in runs[suite].values()) for k in keys}

    ablation = ("ttft_p95_ms", "goodput_rps", "metric_age_p95_ms")
    effects = {
        "penalty_with_2s_sampling": paired("ablation", "2s-zero", "2s-penalty", *ablation),
        "penalty_with_500ms_sampling": paired("ablation", "500ms-zero", "500ms-penalty", *ablation),
        "faster_sampling_without_penalty": paired("ablation", "2s-zero", "500ms-zero", *ablation),
        "faster_sampling_with_penalty": paired("ablation", "2s-penalty", "500ms-penalty", *ablation),
        "hotspot_on_minus_off": paired("hotspot", "affinity-off", "affinity-on", "ttft_p95_ms", "goodput_rps",
                                       "cache_hit_pct", "hot_prefix_dominant_pct", "busiest_waiting_p95"),
        "fault_minus_control_window": paired("fault", "control", "injected", "ttft_p95_ms", "tpot_p95_ms",
                                              "goodput_rps", "slo_attainment_pct"),
    }
    common = {"run_id": RUN_ID, "evidence_level": "L3"}
    manifest = {
        **common, **{k: env[k] for k in fields if k != "served_model"}, "git_dirty": False, "model": env["served_model"],
        "topology": {"hosts": 1, "accelerators": 4, "tensor_parallel_size_per_replica": 1,
                     "gpu_model": "NVIDIA RTX PRO 6000 Blackwell Server Edition"},
        "start_utc": rows(topologies[0] / "timeline.jsonl")[0]["utc"],
        "end_utc": max(rows(t / "timeline.jsonl")[-1]["utc"] for t in topologies),
        "seeds": {s: list(map(int, groups)) for s, groups in runs.items()},
        "rates_rps": {"ablation": plan["mixed_rate"], "hotspot": plan["hotspot_rate"], "fault": plan["fault_rate"]},
        "prefill_penalty_ms_per_k_exploratory": plan["penalty_fit"]["value"],
        "local_raw_archives": {f"{RUN_ID}.tar.gz": {"sha256": ARCHIVE_SHA256, "bytes": archive_size}},
    }
    summary = {
        **common, "status": "passed", "status_scope": "Data integrity and recovery checks only. Effects are workload-specific.",
        "checks": {"pinned_archive_digest": True, "clean_revision_four_vllm_replicas": True,
                   "five_complete_seed_groups_per_suite": True, "paired_traces_and_unique_salts": True,
                   "client_timing_and_outcome_counts": True, "fault_removal_readmission_and_retry_boundary": True},
        "formal_replays": len(salts), "attempts": counts.total(), "outcomes": counts,
        "paired_median_delta": effects, "suites": runs,
    }
    return manifest, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--evidence-root", type=Path, default=Path("evidence"))
    args = parser.parse_args()
    with args.archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != ARCHIVE_SHA256:
            raise ValueError("Archive does not match the December 5 follow-up")
        stream.seek(0)
        with TemporaryDirectory() as tmp, tarfile.open(fileobj=stream, mode="r|gz") as tar:
            for member in tar:
                if member.isfile() and member.name.startswith(("w6-followup-formal/", "w6-followup-calibration/design.json")):
                    tar.extract(member, path=tmp, filter="data")
            manifest, summary = collect(Path(tmp), args.archive.stat().st_size)
    dest = args.evidence_root / RUN_ID
    dest.mkdir(parents=True, exist_ok=True)
    for name, data in (("manifest.yaml", manifest), ("summary.json", summary)):
        (dest / name).write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
