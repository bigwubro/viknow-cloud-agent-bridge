#!/usr/bin/env bash
# Wipe prometheus multiprocess dir once per container start, then exec vLLM.
set -euo pipefail
dir="${PROMETHEUS_MULTIPROC_DIR:-/tmp/viknow-vllm-prom}"
rm -rf "${dir}"
mkdir -p "${dir}"
exec vllm serve "$@"