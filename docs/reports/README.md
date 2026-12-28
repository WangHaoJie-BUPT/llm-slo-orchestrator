# Reports

Reports are generated from evidence manifests and raw request records. W0 does not
contain measured inference results. W1 records a runtime smoke and exploratory
single-endpoint capacity curve.
W2 adds deterministic standalone-router evidence, a real pinned-vLLM router path,
and a temporary kind deployment with two fake backends. The kind report is L1
Kubernetes wiring evidence; the real-endpoint report is L2 inference-path
evidence.
W3 adds thresholded backend health and deterministic process failure/recovery
evidence. It remains L1 because the disrupted backend is synthetic.

[W6](w6-4gpu-l3-benchmark.md) covers 101 L3 replays on single-host,
four-GPU deployments. The [first 61 replays](../../evidence/w6-4gpu-20261205/summary.json)
measure H1–H4 and low-load recovery. The [remaining 40](../../evidence/w6-followup-20261205/summary.json)
compare prefill penalties, sampling intervals, hot prefixes and high-load
replica loss. The manifests record checksums for the three private archives.
