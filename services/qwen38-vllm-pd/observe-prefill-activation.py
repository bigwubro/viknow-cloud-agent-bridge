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

  # After capture, print MiB-per-1k-tokens slopes (activation proxy vs KV split):
  python3 observe-prefill-activation.py --calibrate /tmp/prefill-vram.csv \
    --kv-cap-gib 14 --gpus 2
"""
from __future__ import annotations

import argparse
import csv
import math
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


def linear_slope(xs: list[float], ys: list[float]) -> tuple[float, float] | None:
    """Return (slope, intercept) for y = slope*x + intercept."""
    if len(xs) < 2:
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    var = sum((x - mx) ** 2 for x in xs)
    if var <= 0:
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    slope = cov / var
    intercept = my - slope * mx
    return slope, intercept


def calibrate_csv(
    path: str,
    kv_cap_gib: float,
    num_gpus: int,
    min_tokens: int,
) -> None:
    """Estimate MiB per 1k batched tokens from a capture CSV."""
    rows: list[dict[str, str]] = []
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))

    kv_cap_mib = kv_cap_gib * 1024 * num_gpus
    xs: list[float] = []
    y_fb: list[float] = []
    y_dyn: list[float] = []
    y_kv: list[float] = []
    prev_kv: float | None = None
    prev_fb_max: float | None = None

    for row in rows:
        t = int(row["tokens_this_step"])
        if t < min_tokens:
            prev_kv = float(row["kv_cache_usage_perc"])
            prev_fb_max = float(row["fb_used_max_mib"])
            continue
        kv = float(row["kv_cache_usage_perc"])
        fb = float(row["fb_used_max_mib"])
        if prev_kv is not None and prev_fb_max is not None:
            kv_step_mib = max(0.0, (kv - prev_kv) * kv_cap_mib)
            fb_step_mib = fb - prev_fb_max
            dyn_mib = max(0.0, fb_step_mib - kv_step_mib)
            xs.append(float(t))
            y_fb.append(fb_step_mib)
            y_kv.append(kv_step_mib)
            y_dyn.append(dyn_mib)
        prev_kv = kv
        prev_fb_max = fb

    if len(xs) < 3:
        print(f"Not enough steps with tokens>={min_tokens} (got {len(xs)})", file=sys.stderr)
        raise SystemExit(1)

    def report(name: str, ys: list[float]) -> None:
        fit = linear_slope(xs, ys)
        if not fit:
            print(f"{name}: cannot fit")
            return
        slope, intercept = fit
        per_1k = slope * 1000.0
        mean_y = sum(ys) / len(ys)
        ss_tot = sum((y - mean_y) ** 2 for y in ys)
        ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys, strict=True))
        r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else float("nan")
        print(
            f"{name}: {per_1k:.4f} MiB / 1k batched tokens  "
            f"(intercept={intercept:.1f} MiB/step, R²={r2:.3f}, n={len(xs)})"
        )

    print(f"Assumption: KV pool cap = {kv_cap_gib} GiB × {num_gpus} GPUs = {kv_cap_mib:.0f} MiB")
    print("KV step delta = Δ(kv_cache_usage_perc) × cap; dynamic proxy = ΔFB_sum − KV step delta")
    print("(Dynamic proxy ≈ activation + allocator noise; KV slope is persistent cache growth.)")
    report("ΔFB_sum (total step)", y_fb)
    report("ΔKV (from usage%)", y_kv)
    report("dynamic proxy (activation-ish)", y_dyn)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--metrics-url", default="http://127.0.0.1:8510/metrics")
    ap.add_argument("--gpus", default="0,1", help="Comma-separated GPU indices (Prefill TP2)")
    ap.add_argument("--poll-ms", type=int, default=50, help="Poll interval while waiting for step")
    ap.add_argument("--duration", type=float, default=60.0, help="Run seconds (0 = until Ctrl+C)")
    ap.add_argument("-o", "--output", help="CSV path (default: stdout)")
    ap.add_argument("--calibrate", metavar="CSV", help="Print slopes from a prior capture")
    ap.add_argument(
        "--kv-cap-gib",
        type=float,
        default=14.0,
        help="Per-GPU KV byte cap from vllm:cache_config_info kv_cache_memory_bytes",
    )
    ap.add_argument("--num-gpus", type=int, default=2, help="TP GPUs on P (default 2)")
    ap.add_argument("--min-tokens", type=int, default=64, help="Ignore tiny steps in calibration")
    args = ap.parse_args()
    gpus = [int(x) for x in args.gpus.split(",") if x.strip()]

    if args.calibrate:
        calibrate_csv(args.calibrate, args.kv_cap_gib, args.num_gpus, args.min_tokens)
        return 0

    idle = nvidia_smi_mib(gpus)
    idle_kv = fetch_vllm(args.metrics_url).kv_cache_usage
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
        "fb_step_delta_mib",
        "kv_step_delta_mib",
        "dynamic_proxy_mib",
        "gpus",
    ]
    out_f = open(args.output, "w", newline="") if args.output else sys.stdout
    writer = csv.DictWriter(out_f, fieldnames=fieldnames)
    writer.writeheader()

    kv_cap_mib = args.kv_cap_gib * 1024 * len(gpus)
    prev_kv_pct: float | None = idle_kv
    prev_fb_max_sum: int | None = sum(idle.values())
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
            fb_step_delta = 0
            kv_step_delta = 0.0
            if prev_fb_max_sum is not None:
                fb_step_delta = fb_max_sum - prev_fb_max_sum
            if prev_kv_pct is not None:
                kv_step_delta = max(0.0, (snap.kv_cache_usage - prev_kv_pct) * kv_cap_mib)
            dynamic_proxy = max(0.0, fb_step_delta - kv_step_delta)
            writer.writerow(
                {
                    "ts": f"{time.time():.3f}",
                    "step_idx": step_idx,
                    "tokens_this_step": tokens_step,
                    "kv_cache_usage_perc": f"{snap.kv_cache_usage:.6f}",
                    "fb_used_max_mib": fb_max_sum,
                    "fb_used_min_mib": fb_min_sum,
                    "fb_step_delta_mib": fb_step_delta,
                    "kv_step_delta_mib": f"{kv_step_delta:.2f}",
                    "dynamic_proxy_mib": f"{dynamic_proxy:.2f}",
                    "gpus": args.gpus,
                }
            )
            prev_kv_pct = snap.kv_cache_usage
            prev_fb_max_sum = fb_max_sum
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