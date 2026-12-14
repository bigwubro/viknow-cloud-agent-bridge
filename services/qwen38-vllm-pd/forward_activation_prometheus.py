"""Prometheus metrics for per-forward CUDA activation peak (vLLM V1 GPUModelRunner).

Enable with environment variable VIKNOW_FORWARD_ACT_MEM=1 (requires container restart).

Metrics (scraped on the engine's /metrics endpoint via PROMETHEUS_MULTIPROC_DIR):

  viknow_forward_cuda_peak_mib          Histogram — peak MiB (torch.cuda.max_memory_allocated)
  viknow_forward_cuda_peak_delta_mib    Histogram — peak MiB − pre-forward allocated (step activation spike)
  viknow_forward_cuda_peak_delta_last_mib  Gauge — most recent step's peak_delta
  viknow_forward_cuda_peak_delta_max_mib   Gauge — highest peak_delta since worker start
  viknow_forward_batched_tokens         Histogram — scheduler batched tokens for that forward
  viknow_forward_cuda_alloc_delta_mib   Histogram — post-forward allocated − pre-forward allocated

Each tensor-parallel rank records with label tp_rank. For engine-level peak, use max() across
tp_rank in Grafana.

Mount this file on PYTHONPATH (e.g. /opt/viknow) and call install() from sitecustomize.
"""
from __future__ import annotations

import importlib.abc
import importlib.machinery
import os
import sys

_MODEL_RUNNER = "vllm.v1.worker.gpu.model_runner"

_installed = False


def _enabled() -> bool:
    return os.environ.get("VIKNOW_FORWARD_ACT_MEM", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _emit(msg: str) -> None:
    print(f"[viknow_forward_act] {msg}", flush=True)


def _get_histograms():
    import os

    from prometheus_client import Gauge, Histogram

    if not os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        _emit(
            "PROMETHEUS_MULTIPROC_DIR unset; metrics stay in worker RAM "
            "(set in docker run for /metrics scrape)"
        )

    peak = Histogram(
        "viknow_forward_cuda_peak_mib",
        "Peak CUDA memory (max_memory_allocated) during one model forward, MiB",
        labelnames=("tp_rank",),
        buckets=(32, 64, 128, 256, 384, 512, 768, 1024, 1536, 2048, 3072, 4096, 6144, 8192),
    )
    peak_delta = Histogram(
        "viknow_forward_cuda_peak_delta_mib",
        "Peak memory_allocated during forward minus pre-forward baseline, MiB",
        labelnames=("tp_rank",),
        buckets=(16, 32, 64, 128, 256, 384, 512, 768, 1024, 1536, 2048, 3072, 4096, 6144, 8192),
    )
    tokens = Histogram(
        "viknow_forward_batched_tokens",
        "total_num_scheduled_tokens for the forward where peak was measured",
        labelnames=("tp_rank",),
        buckets=(
            1, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 12288, 16384, 20000, 32768,
        ),
    )
    delta = Histogram(
        "viknow_forward_cuda_alloc_delta_mib",
        "Increase in memory_allocated across the forward, MiB",
        labelnames=("tp_rank",),
        buckets=(0, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096),
    )
    # liveall: last step on each worker. max: high-water since that process started.
    last = Gauge(
        "viknow_forward_cuda_peak_delta_last_mib",
        "Most recent forward peak_delta (max_memory_allocated − pre-forward baseline), MiB",
        labelnames=("tp_rank",),
        multiprocess_mode="liveall",
    )
    high = Gauge(
        "viknow_forward_cuda_peak_delta_max_mib",
        "Highest peak_delta since this worker process started, MiB",
        labelnames=("tp_rank",),
        multiprocess_mode="max",
    )
    return peak, peak_delta, tokens, delta, last, high


_peak_hist = _peak_delta_hist = _tok_hist = _delta_hist = None
_last_gauge = _max_gauge = None
_hwm: dict[int, float] = {}


def _observe(
    tp_rank: int, num_toks: int, peak_mib: float, peak_delta_mib: float, delta_mib: float
) -> None:
    global _peak_hist, _peak_delta_hist, _tok_hist, _delta_hist, _last_gauge, _max_gauge
    if _peak_hist is None:
        (
            _peak_hist,
            _peak_delta_hist,
            _tok_hist,
            _delta_hist,
            _last_gauge,
            _max_gauge,
        ) = _get_histograms()
    labels = {"tp_rank": str(tp_rank)}
    peak_delta_mib = max(0.0, peak_delta_mib)
    _peak_hist.labels(**labels).observe(peak_mib)
    _peak_delta_hist.labels(**labels).observe(peak_delta_mib)
    _tok_hist.labels(**labels).observe(float(num_toks))
    _delta_hist.labels(**labels).observe(max(0.0, delta_mib))
    _last_gauge.labels(**labels).set(peak_delta_mib)
    prev = _hwm.get(tp_rank, 0.0)
    if peak_delta_mib >= prev:
        _hwm[tp_rank] = peak_delta_mib
        _max_gauge.labels(**labels).set(peak_delta_mib)


def _patch_gpu_model_runner(mod) -> None:
    import torch

    cls = getattr(mod, "GPUModelRunner", None)
    if cls is None or getattr(cls, "_viknow_forward_act_patched", False):
        return
    orig = cls.execute_model

    def execute_model(self, scheduler_output, *args, **kwargs):
        if not _enabled():
            return orig(self, scheduler_output, *args, **kwargs)

        dummy_run = kwargs.get("dummy_run", False)
        is_profile = kwargs.get("is_profile", False)
        num_toks = int(getattr(scheduler_output, "total_num_scheduled_tokens", 0) or 0)
        # Never touch Prometheus during warmup/profile/dummy — breaks multiproc mmap.
        if dummy_run or is_profile or num_toks <= 0:
            return orig(self, scheduler_output, *args, **kwargs)

        tp_rank = int(getattr(self, "tp_rank", 0))
        device = torch.cuda.current_device() if torch.cuda.is_available() else None
        if device is not None:
            torch.cuda.synchronize(device)
            mem_before = torch.cuda.memory_allocated(device)
            torch.cuda.reset_peak_memory_stats(device)

        out = orig(self, scheduler_output, *args, **kwargs)

        if device is not None:
            torch.cuda.synchronize(device)
            mem_before_mib = mem_before / (1024.0**2)
            peak_mib = torch.cuda.max_memory_allocated(device) / (1024.0**2)
            peak_delta_mib = max(0.0, peak_mib - mem_before_mib)
            mem_after = torch.cuda.memory_allocated(device)
            delta_mib = (mem_after - mem_before) / (1024.0**2)
            _observe(tp_rank, num_toks, peak_mib, peak_delta_mib, delta_mib)

        return out

    cls.execute_model = execute_model
    cls._viknow_forward_act_patched = True
    _emit(f"patched {cls.__name__}.execute_model for CUDA forward peak metrics")


class _ForwardActFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):  # noqa: ANN001
        if fullname != _MODEL_RUNNER:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or spec.loader is None:
            return None
        orig_exec = spec.loader.exec_module

        def exec_module(module):
            orig_exec(module)
            if _enabled():
                _patch_gpu_model_runner(module)

        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


def install() -> None:
    global _installed
    if _installed:
        return
    _installed = True
    if not _enabled():
        _emit("VIKNOW_FORWARD_ACT_MEM disabled; skip forward activation metrics")
        return
    if not any(isinstance(f, _ForwardActFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _ForwardActFinder())
    _emit("MetaPathFinder installed for forward activation Prometheus metrics")