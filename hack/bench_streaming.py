#!/usr/bin/env python3
"""Replay a fixed open-loop chat trace and record client-visible streaming results."""

import argparse
import concurrent.futures
import hashlib
import http.client
import json
import math
import random
import subprocess
import time
from collections import Counter
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

PRIORITIES = ("online-high", "online-normal", "batch-low")


def json_lines(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def generate(args):
    if args.rate <= 0 or args.seconds <= 0:
        raise ValueError("rate and duration must be positive")
    if args.tokenizer:
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(args.tokenizer, local_files_only=True)

        def count(messages):
            encoded = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True, return_dict=False)
            return len(encoded)
    else:
        def count(messages):
            return sum(len(message["content"].split()) for message in messages)

    rng = random.Random(args.seed)
    arrival = 0.0
    constant_step = 1 / Decimal(str(args.rate))
    with args.out.open("x", encoding="utf-8") as trace:
        index = 0
        while arrival < args.seconds:
            if args.scenario in ("mixed", "priority"):
                is_long = rng.random() < 0.3
                priority = ("batch-low" if is_long else "online-high") if args.scenario == "priority" else "online-normal"
                words, output = (2500, 256) if is_long else (220, 64)
                prefix_key = ""
                system = "Continue with several concrete examples."
            else:
                repeat = rng.random() < args.reuse_percent / 100
                group = rng.randrange(8) if repeat else index + 8
                prefix_key = f"group-{group}"
                priority = "online-normal"
                words, output = 64, 64
                system = f"Document group {group}. " + " ".join(random.Random(args.seed + group).choices(
                    ("green", "water", "house", "cloud", "early", "chair", "bird", "light"), k=2300
                ))
            user = " ".join(rng.choices(("red", "line", "soil", "road", "blue", "book", "word", "branch"), k=words))
            messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
            row = {"at_s": arrival, "priority": priority, "prefix_key": prefix_key,
                   "prompt_tokens": count(messages), "max_tokens": output, "messages": messages,
                   "tokenizer_verified": bool(args.tokenizer)}
            trace.write(json.dumps(row, ensure_ascii=False) + "\n")
            index += 1
            arrival = arrival + rng.expovariate(args.rate) if args.arrival == "poisson" else float(index * constant_step)


def stream_events(response):
    data = []
    while line := response.readline(1 << 20):
        if not line.endswith(b"\n"):
            raise ValueError("oversized or incomplete SSE line")
        line = line.rstrip(b"\r\n")
        if not line:
            if data:
                yield b"\n".join(data)
                data.clear()
        elif line.startswith(b"data:"):
            data.append(line[5:].lstrip(b" "))


def send_request(endpoint, model, ignore_eos, timeout, row, request_id, due, start):
    result = {"id": request_id, "priority": row["priority"], "at_s": row["at_s"],
              "prompt_tokens": row["prompt_tokens"], "status": None, "outcome": "network_error"}
    body = {"model": model, "messages": row["messages"], "stream": True, "max_tokens": row["max_tokens"],
            "temperature": 0, "stream_options": {"include_usage": True}}
    if ignore_eos:
        body["ignore_eos"] = True
    body = json.dumps(body, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json", "X-Request-ID": request_id, "X-Request-Priority": row["priority"],
               "X-Tenant-ID": "cloud-benchmark", "X-Prompt-Tokens": str(row["prompt_tokens"])}
    if row.get("prefix_key"):
        headers["X-Prefix-Key"] = row["prefix_key"]
    connection_class = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
    connection = connection_class(endpoint.hostname, endpoint.port, timeout=timeout)
    first_content = last_content = None
    usage = {}
    began = time.monotonic()
    result.update(sent_s=began - start, send_lag_ms=(began - due) * 1000)
    try:
        connection.request("POST", endpoint.path, body=body, headers=headers)
        response = connection.getresponse()
        result.update(status=response.status, endpoint=response.getheader("X-LLM-Endpoint"),
                      retry_count=response.getheader("X-LLM-Retry-Count"),
                      retry_after=response.getheader("Retry-After"),
                      decision_reason=response.getheader("X-LLM-Decision-Reason"))
        if response.status != 200:
            result["outcome"] = f"http_{response.status}"
            return result
        if not response.getheader("Content-Type", "").startswith("text/event-stream"):
            result["outcome"] = "non_sse_response"
            return result
        finished = False
        for data in stream_events(response):
            now = time.monotonic()
            if now - began >= timeout:
                raise TimeoutError
            if connection.sock:
                connection.sock.settimeout(max(0.001, timeout - (now - began)))
            if data == b"[DONE]":
                result["outcome"] = "complete" if finished and first_content is not None else "incomplete_stream"
                break
            event = json.loads(data)
            if event.get("error"):
                result["outcome"] = "sse_error"
                break
            if event.get("usage"):
                usage = event["usage"]
            for choice in event.get("choices", []):
                delta = choice.get("delta", {})
                if delta.get("content") or delta.get("reasoning") or delta.get("reasoning_content"):
                    if first_content is None:
                        first_content = now
                    last_content = now
                if choice.get("finish_reason") in ("length", "stop"):
                    finished = True
        else:
            result["outcome"] = "incomplete_stream"
    except TimeoutError:
        result["outcome"] = "timeout"
    except (OSError, http.client.HTTPException):
        result["outcome"] = "incomplete_stream" if result["status"] == 200 else "network_error"
    except (ValueError, TypeError, AttributeError):
        result["outcome"] = "invalid_sse"
    finally:
        connection.close()
        result["end_s"] = time.monotonic() - start
        result["e2e_ms"] = (result["end_s"] - result["sent_s"]) * 1000
        result["completion_tokens"] = usage.get("completion_tokens")
        prompt_details = usage.get("prompt_tokens_details") or {}
        result["observed_prompt_tokens"] = usage.get("prompt_tokens")
        result["cached_tokens"] = prompt_details.get("cached_tokens")
        if first_content is not None:
            result["ttft_ms"] = (first_content - began) * 1000
        output_tokens = result["completion_tokens"]
        if isinstance(output_tokens, int) and output_tokens > 1 and last_content is not None:
            result["tpot_ms"] = (last_content - first_content) * 1000 / (output_tokens - 1)
    return result


def percentile(values, fraction):
    return sorted(values)[math.ceil(len(values) * fraction) - 1] if values else None


def summarize(rows, seconds, ttft_ms, tpot_ms):
    complete = [row for row in rows if row["outcome"] == "complete"]
    measurable = [row for row in complete if "ttft_ms" in row and "tpot_ms" in row]
    good = sum(row["ttft_ms"] <= ttft_ms and row["tpot_ms"] <= tpot_ms for row in measurable)
    lags = [row["send_lag_ms"] for row in rows if "send_lag_ms" in row]
    ttfts = [row["ttft_ms"] for row in complete if "ttft_ms" in row]
    return {"attempts": len(rows), "completed": len(complete), "outcomes": dict(Counter(row["outcome"] for row in rows)),
            "endpoint_counts": dict(Counter(row["endpoint"] for row in rows if row.get("endpoint"))),
            "admission_reasons": dict(Counter(row["decision_reason"] for row in rows
                                              if row.get("status") == 429 and row.get("decision_reason"))),
            "retry_successes": sum(row.get("retry_count") == "1" for row in complete),
            "complete_without_slo_measurement": len(complete) - len(measurable), "on_slo": good,
            "slo_attainment": good / len(rows) if rows else None, "goodput_rps": good / seconds,
            "completion_rate": len(complete) / len(rows) if rows else None,
            "ttft_p95_ms": percentile(ttfts, 0.95), "ttft_p99_ms": percentile(ttfts, 0.99),
            "tpot_p95_ms": percentile([row["tpot_ms"] for row in measurable], 0.95),
            "send_lag_p95_ms": percentile(lags, 0.95)}


def replay(args):
    if not 0 <= args.warmup < args.seconds or min(args.max_inflight, args.timeout, args.ttft_ms, args.tpot_ms) <= 0:
        raise ValueError("invalid measurement window, concurrency, timeout, or SLO")
    endpoint = urlsplit(args.url)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname or not endpoint.path:
        raise ValueError("specify a complete HTTP chat endpoint URL")
    rows = json_lines(args.trace)
    offsets = [row["at_s"] for row in rows]
    if not offsets or any(not 0 <= value < args.seconds for value in offsets) or offsets != sorted(offsets):
        raise ValueError("trace offsets must be sorted and within the run window")
    if not args.allow_unverified_tokens and any(not row.get("tokenizer_verified") for row in rows):
        raise ValueError("use a pinned tokenizer trace for GPU measurements")
    args.out.mkdir(parents=True)
    pending = set()
    manifest = {"run_id": args.out.name, "trace_sha256": hashlib.sha256(args.trace.read_bytes()).hexdigest(),
                "git_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                "git_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], text=True).strip()),
                "model": args.model, "measurement_seconds": args.seconds - args.warmup, "warmup_seconds": args.warmup,
                "objectives_ms": {"ttft": args.ttft_ms, "tpot": args.tpot_ms},
                "started_at": datetime.now(timezone.utc).isoformat(), "max_inflight": args.max_inflight,
                "timeout_seconds": args.timeout, "ignore_eos": args.ignore_eos,
                "tokenizer_verified": all(row.get("tokenizer_verified") for row in rows)}
    (args.out / "client-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    request_path = args.out / "requests.jsonl"
    with request_path.open("x", encoding="utf-8") as raw, concurrent.futures.ThreadPoolExecutor(args.max_inflight) as pool:
        def record_ready():
            for future in {future for future in pending if future.done()}:
                raw.write(json.dumps(future.result()) + "\n")
                pending.remove(future)
            raw.flush()

        start = time.monotonic() + 0.05
        for index, row in enumerate(rows):
            due = start + row["at_s"]
            time.sleep(max(0, due - time.monotonic()))
            record_ready()
            request_id = f"{args.out.name}-{index:06d}"
            if len(pending) >= args.max_inflight:
                raw.write(json.dumps({"id": request_id, "priority": row["priority"], "at_s": row["at_s"],
                                      "outcome": "loadgen_shed"}) + "\n")
                continue
            pending.add(pool.submit(send_request, endpoint, args.model, args.ignore_eos, args.timeout, row, request_id, due, start))
        concurrent.futures.wait(pending)
        record_ready()
    measured = [row for row in json_lines(request_path) if row["at_s"] >= args.warmup]
    window = args.seconds - args.warmup
    summary = {"measurement_seconds": window, "overall": summarize(measured, window, args.ttft_ms, args.tpot_ms),
               "by_priority": {priority: summarize([row for row in measured if row["priority"] == priority], window,
                                                   args.ttft_ms, args.tpot_ms) for priority in PRIORITIES}}
    (args.out / "client-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary["overall"], indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    trace = commands.add_parser("generate")
    trace.add_argument("--scenario", choices=("mixed", "prefix", "priority"), required=True)
    trace.add_argument("--arrival", choices=("constant", "poisson"), default="poisson")
    trace.add_argument("--rate", type=float, required=True)
    trace.add_argument("--seconds", type=float, required=True)
    trace.add_argument("--seed", type=int, required=True)
    trace.add_argument("--reuse-percent", type=int, choices=range(101), default=80, metavar="0-100")
    token_mode = trace.add_mutually_exclusive_group(required=True)
    token_mode.add_argument("--tokenizer", type=Path)
    token_mode.add_argument("--synthetic-smoke", action="store_true")
    trace.add_argument("--out", type=Path, required=True)
    run = commands.add_parser("replay")
    run.add_argument("--trace", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--url", default="http://127.0.0.1:8080/v1/chat/completions")
    run.add_argument("--model", required=True)
    run.add_argument("--seconds", type=float, required=True)
    run.add_argument("--warmup", type=float, default=0)
    run.add_argument("--ttft-ms", type=float, default=800)
    run.add_argument("--tpot-ms", type=float, default=80)
    run.add_argument("--timeout", type=float, default=30)
    run.add_argument("--max-inflight", type=int, default=128)
    run.add_argument("--allow-unverified-tokens", action="store_true")
    run.add_argument("--ignore-eos", action="store_true")
    args = parser.parse_args()
    try:
        (generate if args.command == "generate" else replay)(args)
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
