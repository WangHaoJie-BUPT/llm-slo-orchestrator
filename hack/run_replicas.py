#!/usr/bin/env python3
"""Start local vLLM replicas and a router, with optional child-process fault injection."""

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen


def fetch(port, path):
    with urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
        return response.read()


def ready_backend(port, model):
    fetch(port, "/health")
    models = json.loads(fetch(port, "/v1/models"))["data"]
    metrics = fetch(port, "/metrics")
    return model in {item["id"] for item in models} and all(metric in metrics for metric in (
        b"vllm:num_requests_running", b"vllm:num_requests_waiting", b"vllm:kv_cache_usage_perc",
    ))


def checked_output(argv):
    return subprocess.check_output(argv, text=True, timeout=20).strip()


def run(args):
    if not args.policy.is_file() or not args.router.is_file() or not os.access(args.router, os.X_OK):
        raise ValueError("build the Linux router and provide a readable policy")
    subprocess.run([str(args.router.resolve()), "--check-config", str(args.policy)], check=True)
    devices = args.gpus.split(",")
    ports = list(range(args.backend_port, args.backend_port + len(devices)))
    fault = args.fault_gpu is not None
    if len(set(devices)) != len(devices) or not all(device.isdigit() for device in devices):
        raise ValueError("provide distinct numeric GPU indices")
    if fault and (args.fault_gpu not in devices or args.fault_after <= 0 or args.recover_after <= 0):
        raise ValueError("provide a selected fault GPU, positive delay, and positive recovery interval")
    for port in [*ports, args.router_port]:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
    environment = {"git_commit": checked_output(["git", "rev-parse", "HEAD"]),
                   "git_status": checked_output(["git", "status", "--porcelain"]), "model_revision": args.model_revision,
                   "served_model": args.served_model, "metrics_interval": args.metrics_interval, "devices": devices,
                   "backend_ports": ports, "router_port": args.router_port, "backend": "fake" if args.fake else "vllm"}
    if not args.fake:
        if not args.model_dir or not (args.model_dir / "config.json").is_file() or not args.model_revision:
            raise ValueError("provide the local model snapshot and its pinned revision")
        if not shutil.which("vllm"):
            raise ValueError("vllm must be installed in the active cloud environment")
        gpu_inventory = checked_output(["nvidia-smi", "--query-gpu=index,uuid,name,memory.total,driver_version", "--format=csv,noheader,nounits"])
        if not set(devices) <= {line.split(",")[0].strip() for line in gpu_inventory.splitlines()}:
            raise ValueError("GPU list does not match the instance inventory")
        environment.update(gpu_inventory=gpu_inventory, vllm_version=checked_output(["vllm", "--version"]),
                           dtype=args.dtype, gpu_memory_utilization=args.gpu_memory_utilization,
                           max_model_len=args.max_model_len)
    args.out.mkdir(parents=True)
    (args.out / "environment.json").write_text(json.dumps(environment, indent=2) + "\n", encoding="utf-8")
    shutil.copyfile(args.policy, args.out / "policy.yaml")
    children = []
    began = time.monotonic()

    def event(kind, **fields):
        record = {"event": kind, "utc": datetime.now(timezone.utc).isoformat(), "since_launch_s": time.monotonic() - began, **fields}
        with (args.out / "timeline.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")

    def spawn(command, name, device=None):
        env = os.environ.copy()
        if device is not None:
            env["CUDA_VISIBLE_DEVICES"] = device
        with (args.out / f"{name}.log").open("ab") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        children.append(process)
        event("started", name=name, pid=process.pid, argv=command)
        return process

    def backend(device, port):
        if args.fake:
            command = [str(args.fake.resolve()), "--listen", f"127.0.0.1:{port}", "--id", f"gpu-{device}",
                       "--model", args.served_model, "--base-delay", "20ms", "--token-delay", "20ms"]
        else:
            command = ["vllm", "serve", str(args.model_dir.resolve()), "--host", "127.0.0.1", "--port", str(port),
                       "--served-model-name", args.served_model, "--tensor-parallel-size", "1", "--dtype", args.dtype,
                       "--max-model-len", str(args.max_model_len), "--gpu-memory-utilization", str(args.gpu_memory_utilization),
                       "--enable-prefix-caching"]
        return spawn(command, f"gpu-{device}", device)

    def wait_for(check, process):
        deadline = time.monotonic() + args.start_timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"process {process.pid} exited during startup; see {args.out}")
            try:
                if check():
                    return
            except (URLError, OSError, ValueError):
                pass
            time.sleep(0.25)
        raise RuntimeError(f"readiness timed out; see {args.out}")

    try:
        workers = {device: backend(device, port) for device, port in zip(devices, ports, strict=True)}
        for device, port in zip(devices, ports, strict=True):
            wait_for(lambda: ready_backend(port, args.served_model), workers[device])
            (args.out / f"gpu-{device}-initial.prom").write_bytes(fetch(port, "/metrics"))
        command = [str(args.router.resolve()), "--listen", f"127.0.0.1:{args.router_port}", "--config", str(args.policy),
                   "--metrics-interval", args.metrics_interval]
        for device, port in zip(devices, ports, strict=True):
            command += ["--backend", f"gpu-{device}=http://127.0.0.1:{port}"]
        proxy = spawn(command, "router")

        def router_status():
            value = json.loads(fetch(args.router_port, "/v1/router/status"))
            if value["model"] != args.served_model:
                raise RuntimeError("router policy model differs from backend model")
            return value

        wait_for(lambda: all(endpoint["eligibleForPolicy"] for endpoint in router_status()["endpoints"]), proxy)
        event("ready")
        print(f"Ready at 127.0.0.1:{args.router_port}; logs and metrics in {args.out}", flush=True)
        fault_at = time.monotonic() + args.fault_after
        resume_at = float("inf")
        previous_state = None
        injected = recovered = False
        while proxy.poll() is None:
            now = time.monotonic()
            if fault and now >= fault_at and not injected:
                worker = workers[args.fault_gpu]
                if worker.poll() is not None:
                    raise RuntimeError("target exited before fault injection")
                os.killpg(worker.pid, signal.SIGKILL)
                event("fault_injected", gpu=args.fault_gpu, pid=worker.pid)
                injected = True
                resume_at = now + args.recover_after
            if fault and injected and now >= resume_at and not recovered:
                previous = workers[args.fault_gpu]
                previous.wait(timeout=5)
                children.remove(previous)
                workers[args.fault_gpu] = backend(args.fault_gpu, ports[devices.index(args.fault_gpu)])
                event("restart_requested", gpu=args.fault_gpu)
                recovered = True
            state = {endpoint["id"]: endpoint["eligibleForPolicy"] for endpoint in router_status()["endpoints"]}
            if state != previous_state:
                event("router_eligibility", endpoints=state)
                previous_state = state
            time.sleep(0.25)
        raise RuntimeError(f"router exited unexpectedly; see {args.out}")
    finally:
        for name, port in [*(zip((f"gpu-{g}" for g in devices), ports)), ("router", args.router_port)]:
            try:
                (args.out / f"{name}-final.prom").write_bytes(fetch(port, "/metrics"))
            except (URLError, OSError):
                pass
        for process in reversed(children):
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for process in reversed(children):
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        event("stopped")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--router", type=Path, default=Path("bin/router"))
    parser.add_argument("--served-model", required=True)
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--model-revision")
    parser.add_argument("--gpus", default="0,1,2,3")
    parser.add_argument("--backend-port", type=int, default=8001)
    parser.add_argument("--router-port", type=int, default=8080)
    parser.add_argument("--dtype", default="bfloat16", choices=("bfloat16", "float16"))
    parser.add_argument("--gpu-memory-utilization", default=0.85, type=float)
    parser.add_argument("--max-model-len", default=4096, type=int)
    parser.add_argument("--metrics-interval", default="2s")
    parser.add_argument("--start-timeout", default=300, type=float)
    parser.add_argument("--fault-gpu")
    parser.add_argument("--fault-after", default=30, type=float, help="seconds after all replicas and the router are ready")
    parser.add_argument("--recover-after", default=20, type=float)
    parser.add_argument("--fake", type=Path, help="substitute a Linux fake-backend binary for GPU preflight")
    args = parser.parse_args()

    def terminate(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    try:
        run(args)
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
