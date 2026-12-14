#!/usr/bin/env python3
"""Correlate vLLM scheduler iterations with GPU memory on the Prefill engine.

vLLM does not export per-forward activation bytes on /metrics. This tool polls
iteration_tokens_total_count (one observation per engine step) and samples GPU
framebuffer used (DCGM or nvidia-smi) between step boundaries.

On a PD Prefill-only instance (:8510), each step with prefill tokens is
typically a prefill forward (possibly batched). The reported "step_delta_mib"
is whole-GPU FB change, not isolated PyTorch activation — subtract idle
baseline and KV growth for interpretation.

Usage on 236 (host network, qwen38-p01 on :8510):

  python3 observe-prefill-activation.py --gpus 0,1 --duration 120

  # Push to a file while load testing:
  python3 observe-prefill-activation.py --gpus 0,1 --duration 600 -o /tmp/prefill-vram.csv
"""
from __future__ import annotations

import argparse
import csv
import re
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass


@dataclass
class VllmSnapshot:
    iteration_count: float
    iteration_sum: float
    kv_cache_usage: float
    scheduled_tokens: int  # last histogram sum delta proxy via iteration sum


def parse_prometheus(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        m = re.match(r"^([a-zA-Z0-9_:]+)(\{[^}]*\})?\s+([0-9eE+\-.]+)$", line)
        if m:
            out[m.group(1) + (m.group(2) or "")] = float(m.group(3))
    return out


def fetch_vllm(metrics_url: str) -> VllmSnapshot:
    with urllib.request.urlopen(metrics_url, timeout=5) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    m = parse_prometheus(body)
    # engine label varies; take first matching series
    icount = isum = kv = 0.0
    for key, val in m.items():
        if key.startswith("vllm:iteration_tokens_total_count"):
            icount = val
        elif key.startswith("vllm:iteration_tokens_total_sum"):
            isum = val
        elif key.startswith("vllm:kv_cache_usage_perc"):
            kv = val
    return VllmSnapshot(iteration_count=icount, iteration_sum=isum, kv_cache_usage=kv, scheduled_tokens=0)


def nvidia_smi_mib(gpus: list[int]) -> dict[int, int]:
    """Used MiB per GPU index via nvidia-smi."""
    if not gpus:
        return {}
    ids = ",".join(str(g) for g in gpus)
    cmd = [
        "nvidia-smi",
        f"--query-gpu=index,memory.used",
        "--format=csv,noheader,nounits",
        "-i",
        ids,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout or "nvidia-smi failed")
    out: dict[int, int] = {}
    for line in proc.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2:
            out[int(parts[0])] = int(parts[1])
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--metrics-url", default="http://127.0.0.1:8510/metrics")
    ap.add_argument("--gpus", default="0,1", help="Comma-separated GPU indices (Prefill TP2)")
    ap.add_argument("--poll-ms", type=int, default=50, help="Poll interval while waiting for step")
    ap.add_argument("--duration", type=float, default=60.0, help="Run seconds (0 = until Ctrl+C)")
    ap.add_argument("-o", "--output", help="CSV path (default: stdout)")
    args = ap.parse_args()
    gpus = [int(x) for x in args.gpus.split(",") if x.strip()]

    idle = nvidia_smi_mib(gpus)
    prev = fetch_vllm(args.metrics_url)
    t0 = time.monotonic()
    deadline = t0 + args.duration if args.duration > 0 else float("inf")

    fieldnames = [
        "ts",
        "step_idx",
        "tokens_this_step",
        "kv_cache_usage_perc",
        "fb_used_max_mib",
        "fb_used_min_mib",
        "fb_above_idle_max_mib",
        "gpus",
    ]
    out_f = open(args.output, "w", newline="") if args.output else sys.stdout
    writer = csv.DictWriter(out_f, fieldnames=fieldnames)
    writer.writeheader()

    step_idx = 0
    try:
        while time.monotonic() < deadline:
            snap = fetch_vllm(args.metrics_url)
            if snap.iteration_count == prev.iteration_count:
                time.sleep(args.poll_ms / 1000.0)
                continue

            # New scheduler step started — sample FB until count advances again.
            tokens_step = max(0, int(snap.iteration_sum - prev.iteration_sum))
            fb_max = {g: 0 for g in gpus}
            fb_min = {g: 10**9 for g in gpus}
            while True:
                used = nvidia_smi_mib(gpus)
                for g in gpus:
                    if g in used:
                        fb_max[g] = max(fb_max[g], used[g])
                        fb_min[g] = min(fb_min[g], used[g])
                time.sleep(args.poll_ms / 1000.0)
                mid = fetch_vllm(args.metrics_url)
                if mid.iteration_count != snap.iteration_count:
                    break

            fb_max_sum = sum(fb_max.get(g, 0) for g in gpus)
            fb_min_sum = sum(fb_min.get(g, 0) for g in gpus)
            idle_sum = sum(idle.get(g, 0) for g in gpus)
            writer.writerow(
                {
                    "ts": f"{time.time():.3f}",
                    "step_idx": step_idx,
                    "tokens_this_step": tokens_step,
                    "kv_cache_usage_perc": f"{snap.kv_cache_usage:.6f}",
                    "fb_used_max_mib": fb_max_sum,
                    "fb_used_min_mib": fb_min_sum,
                    "fb_above_idle_max_mib": max(0, fb_max_sum - idle_sum),
                    "gpus": args.gpus,
                }
            )
            out_f.flush()
            step_idx += 1
            prev = fetch_vllm(args.metrics_url)
    except KeyboardInterrupt:
        pass
    finally:
        if args.output:
            out_f.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())