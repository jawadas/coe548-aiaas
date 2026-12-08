#!/usr/bin/env python3
"""Load test: N concurrent users streaming chat completions for a while.

    API_KEY=sk-... python3 scripts/load.py --users 10 --seconds 180

Reports requests, failures, time to first token, latency and throughput
(completion tokens per second across all users), and cost per million tokens
at a given GPU price. Use a key with high rate limits: the default per-key
limit (10 requests a minute) would turn most requests into 429s.
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import threading
import time
import urllib.error
import urllib.request

PROMPTS = [
    "Explain how a load balancer decides which server gets a request.",
    "Write a short story about a GPU that falls asleep between jobs.",
    "Compare containers and virtual machines in a few paragraphs.",
    "Describe how rate limiting protects an API, with an example.",
]


def one_request(base: str, key: str, prompt: str, max_tokens: int) -> dict:
    body = {
        "model": "gpt-oss-20b",
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": max_tokens,
        "reasoning_effort": "low",
        "messages": [{"role": "user", "content": prompt}],
    }
    request = urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "aiaas-load/1.0"},
    )
    started = time.perf_counter()
    first, tokens = None, 0
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            for raw in response:
                line = raw.decode().strip()
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                chunk = json.loads(line[6:])
                if first is None and chunk.get("choices"):
                    first = time.perf_counter() - started
                if chunk.get("usage"):
                    tokens = chunk["usage"].get("completion_tokens") or 0
    except urllib.error.HTTPError as error:
        return {"ok": False, "status": error.code}
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return {"ok": False, "status": type(error).__name__}
    return {"ok": True, "ttft": first, "latency": time.perf_counter() - started, "tokens": tokens}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.environ.get("BASE_URL", "https://coe548.spaincentral.cloudapp.azure.com/v1"))
    parser.add_argument("--users", type=int, default=8)
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--max-tokens", type=int, default=800)
    parser.add_argument("--gpu-price", type=float, default=0.89, help="dollars per GPU-hour")
    parser.add_argument("--gpus", type=int, default=1, help="GPUs serving during the test, for the cost figure")
    args = parser.parse_args()
    key = os.environ["API_KEY"]

    results, lock = [], threading.Lock()
    deadline = time.time() + args.seconds

    def user(index: int) -> None:
        n = index
        while time.time() < deadline:
            result = one_request(args.base, key, PROMPTS[n % len(PROMPTS)], args.max_tokens)
            with lock:
                results.append(result)
            n += 1

    started = time.time()
    threads = [threading.Thread(target=user, args=(i,), daemon=True) for i in range(args.users)]
    for thread in threads:
        thread.start()
    while any(t.is_alive() for t in threads):
        time.sleep(15)
        with lock:
            done = len(results)
        print(f"  {int(time.time() - started)}s: {done} requests finished", flush=True)
    wall = time.time() - started

    ok = [r for r in results if r["ok"]]
    failed = [r for r in results if not r["ok"]]
    tokens = sum(r["tokens"] for r in ok)
    print(f"\nusers {args.users}, {wall:.0f}s, requests {len(results)}, failed {len(failed)}")
    if failed:
        print("  failures:", sorted({str(r['status']) for r in failed}))
    if ok:
        def pct(values: list[float], p: float) -> float:
            values = sorted(values)
            return values[min(len(values) - 1, int(p * len(values)))]

        ttft = [r["ttft"] for r in ok if r["ttft"] is not None]
        latency = [r["latency"] for r in ok]
        rate = tokens / wall
        print(f"  time to first token: median {statistics.median(ttft):.2f}s, p95 {pct(ttft, 0.95):.2f}s")
        print(f"  request latency:     median {statistics.median(latency):.1f}s, p95 {pct(latency, 0.95):.1f}s")
        print(f"  throughput:          {rate:.0f} completion tokens/s, {len(ok) / wall * 60:.0f} requests/min")
        cost = args.gpu_price * args.gpus / (rate * 3600) * 1_000_000
        print(f"  cost:                ${cost:.2f} per million completion tokens at ${args.gpu_price}/GPU-hour x {args.gpus}")


if __name__ == "__main__":
    main()
