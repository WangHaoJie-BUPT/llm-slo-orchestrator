# LLM SLO Orchestrator

SLO-aware routing and performance engineering for self-hosted vLLM on Kubernetes.

For a comprehensive Chinese architecture, implementation, evidence, deployment,
and interview-oriented introduction, see
[`docs/project-overview-zh-CN.md`](docs/project-overview-zh-CN.md).

## Status

W0 environment and contract freeze is committed. The W1 digest-pinned vLLM
single-endpoint path is runtime-validated on the local RTX 5070 Ti, including
health, metrics, OpenAI-compatible streaming, GuideLLM smoke, and an exploratory
0.5-16 requests/second capacity curve. W2 now includes a working standalone
streaming router, deterministic two-backend L1 test, and a real vLLM L2 router
path. The temporary kind deployment is also validated with two fake backends.
W3 adds generated evidence reports, thresholded active backend health, a
deterministic failure/recovery campaign, and evidence-backed model profile
reconciliation. W4 adds provisioned observability, bounded per-tenant
admission, fresh vLLM runtime metrics, and retry only before a backend response
starts. W5 adds an embedded operator console for live topology, streaming
request demonstration, bounded evidence access, and explicitly enabled local
controls. The core local demonstration is automated and runtime-validated.

## Four-GPU benchmark

W6 covers **101 replays and 250,618 measured requests** on four independent
vLLM replicas of Qwen2.5-7B-Instruct, one per RTX PRO 6000 Blackwell GPU.
Each run used one host. A request counted toward goodput only if it
completed with TTFT ≤ 800 ms and TPOT ≤ 80 ms.

| Workload | Median result across five paired traces |
| --- | --- |
| Overload at 72 requests/s | Online SLO attainment rose 94.26 percentage points with admission control. The median batch rejection rate was 26.24%. |
| Hot prefixes at 80 requests/s | Turning on routing affinity cut goodput by 21.50 requests/s with almost no change in cache hit rate. |
| One replica lost at 48 requests/s | SLO attainment fell from 100% to 54.24% between removal and readmission. Median removal time was 3.77 s. |

[W6 benchmark and methods (中文)](docs/reports/w6-4gpu-l3-benchmark.md) ·
[Initial results](evidence/w6-4gpu-20261205/summary.json) ·
[Follow-up results](evidence/w6-followup-20261205/summary.json) ·
[Evidence inventory](docs/reports/generated-status.md)

![Paired changes in TTFT, hotspot goodput and SLO attainment during replica loss](docs/reports/figures/w6/w6-followup-results.png)

## Scope

The project includes the following components.

- an OpenAI-compatible streaming router written in Go;
- pluggable round-robin, random, least-outstanding, and SLO-aware pickers;
- immutable endpoint snapshots with health and metric freshness gates;
- priority-aware admission control with observable 429 responses;
- vLLM, router, client-latency, Prometheus, and Grafana evidence;
- repeatable GuideLLM workloads, fault campaigns, and generated reports.

Gateway API Inference Extension, autoscaling, distributed serving, and Ascend are
enhancements. They do not block the four-week release.

## Prerequisites

- Ubuntu 24.04 under WSL 2
- Docker Desktop with WSL integration
- Go 1.26.5
- Node.js 20.18.1 and npm 10.8.2 for console development
- Python 3.12
- GNU Make
- kubectl 1.36.2, kind 0.32.0, and Helm 4.2.3
- NVIDIA GPU only for `e2e-gpu` and accelerator benchmarks

The validated host and candidate runtime versions are recorded in
[`versions.lock.yaml`](versions.lock.yaml). Direct Docker Hub access is unreliable
on the current network, so pinned mirror references are used without changing
their content digests.

## W0 Commands

```bash
make verify
make compose-config
go run ./cmd/router --version
go run ./cmd/router --check-config config/example-policy.yaml
```

Core command contracts are kept in the Makefile. These commands are runnable on
the validated host:

```bash
make e2e-fake
make benchmark
make report
```

## W1 GPU Smoke

The model directory must contain the exact Qwen3-0.6B revision frozen in
`versions.lock.yaml`. Set `MODEL_DIR` to the local snapshot before starting GPU
commands; host-specific paths are intentionally not committed:

```bash
export MODEL_DIR=/path/to/Qwen3-0.6B-c1899de
make verify-model
make gpu-up
make e2e-gpu
make gpu-down
```

`make e2e-gpu` retains the service after the run and writes raw request, metrics,
container-log, manifest, and summary evidence under a timestamped `evidence/w1-*`
directory. Override `MODEL_DIR`, `VLLM_BASE_URL`, or `W1_EVIDENCE_DIR` explicitly
when reproducing another run.

## W1 GuideLLM Calibration

GuideLLM runs in an isolated local environment. Its exact working dependency set
is recorded in `loadgen/requirements.lock`; the load generator uses CPU-only
PyTorch and does not compete for the inference GPU.

```bash
python3 -m venv .venv
.venv/bin/pip install -r loadgen/requirements.lock
make verify-loadgen
make benchmark
```

`make benchmark` runs the declared low-rate smoke and exploratory capacity points
from `experiments/capacity.yaml`. Raw GuideLLM JSON/CSV, client logs, vLLM metrics,
manifest, and a compact summary are written below `evidence/w1-capacity-*`.

## W2 Standalone Router

The standalone router accepts repeated backend targets and forwards OpenAI HTTP
and SSE responses without buffering. The command-level fake test launches two
deterministic backends, verifies round-robin selection and metrics, and cleans up
all child processes:

```bash
make e2e-fake
```

For an interactive local run:

```bash
make build
./bin/fake-backend --listen 127.0.0.1:18001 --id fake-a
./bin/router --listen 127.0.0.1:8080 \
  --config config/e2e-fake-policy.yaml \
  --backend fake-a=http://127.0.0.1:18001
```

The router exposes `/health`, `/metrics`, and the selected endpoint in the
`X-LLM-Endpoint` response header. Request bodies and generated content are not
written to router logs.

With the pinned vLLM service running, validate the same path against the real
model endpoint:

```bash
make e2e-router-gpu
```

## W2 Kubernetes Demo

Build the local static images, create a temporary kind cluster with the pinned
node image, deploy the router and two fake backends, and run the complete HTTP,
SSE, metrics, and cleanup checks:

```bash
make e2e-kind
```

The command writes a manifest and summary under `evidence/w2-kind-*`, retains
raw logs and responses locally, and deletes the temporary cluster before it
returns. This is Kubernetes wiring evidence using fake backends, not a
real-model performance or routing-improvement claim.

## W3 Backend Resilience

The router probes each backend `/health` endpoint independently. Consecutive
failure and recovery thresholds prevent a single probe result from flapping the
routing set. Current health and check age are exported as bounded-label
Prometheus gauges. Run the deterministic process failure and recovery campaign
with:

```bash
make fault-smoke
```

The campaign stops one fake backend, verifies that traffic continues through the
survivor without 5xx responses, restarts the backend, and verifies re-entry into
the round-robin set. Override the production-facing defaults with the router
flags `--health-interval`, `--health-timeout`,
`--health-failure-threshold`, and `--health-success-threshold`.

## W3 Capacity Profile Reconciliation

The strict `ModelBackendProfile` binds the pinned model, engine image, hardware,
engine settings, tested capacity bucket, and its W1 source evidence. Generate the
deterministic policy/profile generations and reconciliation state with:

```bash
make profile-reconcile
```

`make verify` checks that `config/reconciled-profile.json` is current. The
recorded 16 requests/second point is the highest short-run rate tested for the
declared workload, not a saturation estimate or production guarantee.

## W4 Observability Dashboard

Start the provisioned Prometheus and Grafana services with:

```bash
make dashboard-up
python3 hack/verify_observability.py --runtime
```

The dashboard is available at `http://127.0.0.1:3000/d/llm-slo-overview` and
includes router traffic/failures/health plus vLLM TTFT, TPOT, queue, and KV cache
views. Provisioning and every PromQL expression are runtime-validated.

## W4 Tenant Admission

Requests may provide `X-Tenant-ID` and `X-Request-Priority`. The router enforces
the policy's per-tenant token bucket before picker evaluation and returns an
observable HTTP 429 with `Retry-After` when a tenant exhausts its allowance.
Tenant state is bounded and tenant identifiers never become metric labels.

## W4 Dynamic Backend Metrics

The router asynchronously collects vLLM running/waiting requests, KV-cache
usage, and TTFT counters. Only successful scrapes refresh endpoint state; stale
metrics exclude the endpoint before picker evaluation. The same adapter is used
by deterministic fake backends and the real pinned vLLM service.

## W4 Safe Retry Boundary

One alternate endpoint may be tried after a transport failure only while no
backend response headers have reached the client. HTTP statuses and interrupted
SSE streams are never replayed. Responses expose `X-LLM-Retry-Count`, and tests
prove that a backup receives zero requests after a partial stream has started.

## W5 Operator Console

Install the locked web dependencies once, build all binaries, then start the
router and console in separate terminals:

```bash
npm ci --prefix web --no-audit --no-fund
make build
./bin/fake-backend --listen 127.0.0.1:18001 --id fake-a
./bin/router --listen 127.0.0.1:8080 \
  --config config/e2e-fake-policy.yaml \
  --backend fake-a=http://127.0.0.1:18001
make console-run
```

Open `http://127.0.0.1:8090`. The console provides the router topology,
endpoint eligibility, live OpenAI-compatible SSE requests, routing response
headers, allowlisted report/evidence access, and a link to Grafana. It does not
record prompts or generated text.

Runtime-changing controls are disabled by default. To enable the allowlisted
strategy and scenario controls locally, provide non-empty tokens to both
processes:

```bash
export LLM_SLO_CONSOLE_CONTROL_TOKEN="replace-with-a-random-local-token"
export LLM_SLO_ROUTER_CONTROL_TOKEN="replace-with-a-different-random-local-token"
./bin/router --config config/e2e-fake-policy.yaml \
  --backend fake-a=http://127.0.0.1:18001
make console-run-demo
```

Enter only the console token in the browser. The router token remains
server-side. The console binds to loopback by default, applies a restrictive
content security policy, rejects cross-origin control requests, accepts only
fixed scenario IDs, and permits only one scenario job at a time. See
[`docs/adr/0004-demo-console-control-plane.md`](docs/adr/0004-demo-console-control-plane.md).

## Core Demonstration

With Prometheus and Grafana running, execute all local L0/L1 demonstration
stages with:

```bash
make demo
```

With the pinned vLLM Compose service also healthy, include the real-model L2
path:

```bash
make demo-real
```

Each command writes per-stage logs and a `summary.json` under
`/tmp/llm-slo-demo-*`; it does not add generated files to repository evidence.
The presenter runbook is in `docs/demo/8-minute.md`, and the implemented and
pending fault coverage is in `docs/testing/fault-matrix.md`.

`make verify` checks the fixed H1-H4 experiment contract. Local fake-backend
runs cover mechanics and component behavior. The separate W6 real-model
campaign compares routing, admission and process recovery. At 20 requests/s,
SLO scoring improved goodput by 11.08 requests/s against this implementation
of `least-queue`. Its ID-based tie-break sent all 3,566 baseline requests to
just two of four replicas. The comparison cannot isolate the scoring benefit
from the baseline imbalance.

## Evidence Boundary

The completed W1 smoke and calibration demonstrate a real, pinned single-endpoint
inference path over the tested workload range. They do not identify saturation,
compare routing policies, or establish production generalization. See
[`docs/adr/0001-scope-and-evidence-boundary.md`](docs/adr/0001-scope-and-evidence-boundary.md).

## Contributing And Security

Development and evidence requirements are documented in
[`CONTRIBUTING.md`](CONTRIBUTING.md). Report sensitive vulnerabilities through
the private process in [`SECURITY.md`](SECURITY.md); use public issues only for
non-sensitive bugs and feature requests.

## License

Project-authored source code, dashboards, configuration, documentation, and
tests are available under the [Apache License 2.0](LICENSE). External models,
tools, packages, and container images remain under their upstream licenses; see
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
