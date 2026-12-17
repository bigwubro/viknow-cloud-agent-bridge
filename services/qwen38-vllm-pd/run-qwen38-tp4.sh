#!/usr/bin/env bash
# Qwen3.8 Flash Next FP8 · unified TP4+EP on GPU 0-3, vLLM 0.35.
# Replaces 1P1D + NIXL. Serves the old client name on :8500.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${VLLM_IMAGE:-vllm/vllm-openai:v0.35.0}"
MODEL_DIR="${MODEL_DIR:-/data/weights/Qwen3.8-Flash-Next-FP8}"
SERVED="${SERVED_MODEL:-Qwen/Qwen3.6-35B-A3B-FP8}"
NAME="${CONTAINER_NAME:-qwen38-tp4}"
PORT="${PORT:-8500}"
GPUS="${GPUS:-0,1,2,3}"
SPEC='{"method":"mtp","num_speculative_tokens":3}'

if [[ -n "${SITE_CUSTOMIZE:-}" ]]; then
  SITE="${SITE_CUSTOMIZE}"
elif [[ -f "${DIR}/sitecustomize.py" ]]; then
  SITE="${DIR}/sitecustomize.py"
else
  SITE="/data/wzh/qwen3.6/qwen36-vllm-pd/sitecustomize.py"
fi

SITE_MOUNTS=()
for py in 3.12 3.13 3.14; do
  if docker run --rm --entrypoint test "${IMAGE}" -d "/usr/lib/python${py}"; then
    SITE_MOUNTS+=(-v "${SITE}:/usr/lib/python${py}/sitecustomize.py:ro")
  fi
done

echo "stopping 1P1D, isolated TP2, the Qwen4 x4 stack, and :${PORT} proxy"
docker rm -f qwen38-p01 qwen38-d23 v07-q38-isolated "${NAME}" 2>/dev/null || true
# qwen4-lb restarts itself unless removed, and would take :${PORT} back.
docker rm -f qwen4-lb qwen4-gpu0 qwen4-gpu1 qwen4-gpu2 qwen4-gpu3 qwen4-lmcache 2>/dev/null || true
# pd_pair_proxy holds :8500 for 1P1D
if command -v fuser >/dev/null 2>&1; then
  fuser -k "${PORT}/tcp" 2>/dev/null || true
else
  ss -ltnp | awk -v p=":${PORT}" '$4 ~ p"$" {print}' || true
  pids=$(ss -ltnp | awk -v p=":${PORT}" '$4 ~ p"$" {print}' | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u || true)
  if [[ -n "${pids}" ]]; then
    # shellcheck disable=SC2086
    kill ${pids} 2>/dev/null || true
  fi
fi
sleep 2

echo "starting ${NAME} TP4 GPU=${GPUS} port=${PORT} seqs=32 batched=16384 len=156000"
docker run -d \
  --name "${NAME}" \
  --gpus "\"device=${GPUS}\"" \
  --network host \
  --ipc host \
  --pid host \
  --cap-add SYS_PTRACE \
  --security-opt seccomp=unconfined \
  --ulimit memlock=-1 \
  --ulimit stack=67108864 \
  --device /dev/nvidia-caps/nvidia-cap1 \
  --device /dev/nvidia-caps/nvidia-cap2 \
  -v "${MODEL_DIR}:/model:ro" \
  "${SITE_MOUNTS[@]}" \
  -e NVIDIA_VISIBLE_DEVICES="${GPUS}" \
  -e CUDA_VISIBLE_DEVICES="${GPUS}" \
  -e PYTHONUNBUFFERED=1 \
  -e VLLM_USE_DEEP_GEMM=0 \
  -e VLLM_ENGINE_READY_TIMEOUT_S=1800 \
  -e VLLM_SSM_CONV_STATE_LAYOUT=DS \
  -e CUDA_DEVICE_MAX_CONNECTIONS=8 \
  "${IMAGE}" \
  --model /model \
  --host 0.0.0.0 \
  --port "${PORT}" \
  --served-model-name "${SERVED}" \
  --tensor-parallel-size 4 \
  --enable-expert-parallel \
  --dtype bfloat16 \
  --kv-cache-dtype fp8 \
  --max-model-len 156000 \
  --enable-prefix-caching \
  --attention-config.indexer_kv_dtype fp8 \
  --engram-config '{"cpu_offload":true}' \
  --speculative-config "${SPEC}" \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --no-async-scheduling \
  --reasoning-parser qwen3 \
  --default-chat-template-kwargs '{"enable_thinking":false}' \
  --log-error-stack \
  --uvicorn-log-level warning \
  --gpu-memory-utilization 0.90 \
  --scheduling-policy fcfs \
  --max-num-seqs 32 \
  --max-num-batched-tokens 16384 \
  --long-prefill-token-threshold 2048 \
  --long-prefill-token-threshold-adaptive

echo "waiting for http://127.0.0.1:${PORT}/v1/models"
n=0
while (( n < 240 )); do
  if curl -sf -m 5 "http://127.0.0.1:${PORT}/v1/models" >/dev/null; then
    echo "ready ${NAME} :${PORT}"
    curl -sS -m 5 "http://127.0.0.1:${PORT}/v1/models"
    echo
    exit 0
  fi
  if ! docker inspect -f '{{.State.Running}}' "${NAME}" 2>/dev/null | grep -q true; then
    echo "container exited" >&2
    docker logs --tail 80 "${NAME}" >&2 || true
    exit 1
  fi
  sleep 10
  n=$((n + 1))
done
echo "timeout waiting for :${PORT}" >&2
docker logs --tail 80 "${NAME}" >&2 || true
exit 1
