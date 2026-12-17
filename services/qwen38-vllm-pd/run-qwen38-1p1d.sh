#!/usr/bin/env bash
# Qwen3.8 Flash Next FP8 · 1P+1D on GPU 0-3 (TP2+EP each side), vLLM 0.35, NIXL pull.
# All four GPUs visible in both containers for UCX cuda_ipc. Do not force extensible KV:
# without /dev/nvidia-caps-imex-channels, extensible KV makes same-host NIXL use TCP (~3s/xfer).
set -euo pipefail

# Default-deny. Every Cloud Agent SSHs in as cursor-agent, so file mode cannot
# stop another session. The confirm value lives only in the host token file,
# not in git. Do not create that file, and do not read it unless the user
# explicitly asked to restart qwen38 in this conversation.
TOKEN_FILE="${QWEN38_RESTART_TOKEN_FILE:-/home/cursor-agent/.qwen38-restart-token}"
AUDIT="${QWEN38_RESTART_AUDIT:-/home/cursor-agent/.qwen38-restart-audit.log}"
_audit() { printf '%s ssh=%s %s\n' "$(date -Is)" "${SSH_CLIENT:-local}" "$*" >>"$AUDIT" 2>/dev/null || true; }
if [[ ! -f "$TOKEN_FILE" ]]; then
  _audit "REFUSED missing-token-file"
  echo "refusing: qwen38 1P1D restart is locked (token file missing)." >&2
  exit 2
fi
_expected="$(tr -d '[:space:]' <"$TOKEN_FILE")"
if [[ -z "${QWEN38_RESTART_CONFIRM:-}" || "${QWEN38_RESTART_CONFIRM}" != "$_expected" ]]; then
  _audit "REFUSED bad-confirm"
  echo "refusing: qwen38 1P1D restart is locked. Ask the operator before setting QWEN38_RESTART_CONFIRM." >&2
  exit 2
fi
unset _expected
_audit "ALLOWED"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${VLLM_IMAGE:-vllm/vllm-openai:v0.35.0}"
MODEL_DIR="${MODEL_DIR:-/data/weights/Qwen3.8-Flash-Next-FP8}"
SERVED="${SERVED_MODEL:-Qwen/Qwen3.6-35B-A3B-FP8}"
# Prefer local sitecustomize (NIXL + forward_activation); fall back to wzh tree on 236.
if [[ -n "${SITE_CUSTOMIZE:-}" ]]; then
  SITE="${SITE_CUSTOMIZE}"
elif [[ -f "${DIR}/sitecustomize.py" ]]; then
  SITE="${DIR}/sitecustomize.py"
else
  SITE="/data/wzh/qwen3.6/qwen36-vllm-pd/sitecustomize.py"
fi
FORWARD_ACT_PATCH="${FORWARD_ACT_PATCH:-${DIR}/forward_activation_prometheus.py}"
FORWARD_ACT_ENTRY="${FORWARD_ACT_ENTRY:-${DIR}/docker-entrypoint-forward-act.sh}"
# Set to 0 to disable per-forward CUDA peak histograms on P (needs container recreate).
VIKNOW_FORWARD_ACT_MEM="${VIKNOW_FORWARD_ACT_MEM:-1}"
SPEC='{"method":"mtp","num_speculative_tokens":3}'
ALL_GPUS=0,1,2,3
UCX_TLS=sm,self,cuda_ipc,cuda_copy

COMMON=(
  --model /model
  --host 127.0.0.1
  --served-model-name "${SERVED}"
  --tensor-parallel-size 2
  --enable-expert-parallel
  --dtype bfloat16
  --kv-cache-dtype fp8
  --max-model-len 156000
  --enable-prefix-caching
  # v0.35 removed --mamba-cache-mode. With prefix caching on, vLLM aligns the
  # mamba block size to the attention block size (the old "align" behavior).
  --attention-config.indexer_kv_dtype fp8
  --engram-config '{"cpu_offload":true}'
  --speculative-config "${SPEC}"
  --enable-auto-tool-choice
  --tool-call-parser qwen3_coder
  # Async scheduling overlaps the next MTP step with the previous output copy.
  # D died in that copy's synchronize (CUDA illegal address, spec tokens still -1).
  --no-async-scheduling
  --reasoning-parser qwen3
  --default-chat-template-kwargs '{"enable_thinking":false}'
  --log-error-stack
  --uvicorn-log-level warning
)

docker_rm() { docker rm -f "$1" 2>/dev/null || true; }

start_engine() {
  local name="$1" port="$2" role="$3" nixl_port="$4" cuda_visible="$5" util="$6"
  shift 6
  local extra=("$@")
  local act_env=()
  local act_mount=()
  local docker_entry=()
  if [[ "$role" == p && "${VIKNOW_FORWARD_ACT_MEM}" != "0" ]]; then
    act_env=(
      -e VIKNOW_FORWARD_ACT_MEM=1
      -e "PROMETHEUS_MULTIPROC_DIR=${PROMETHEUS_MULTIPROC_DIR:-/tmp/viknow-vllm-prom}"
    )
    act_mount=(-v "${FORWARD_ACT_ENTRY}:/opt/viknow/entrypoint-forward-act.sh:ro")
    docker_entry=(--entrypoint /opt/viknow/entrypoint-forward-act.sh)
  fi
  local kv
  if [[ "$role" == p ]]; then
    kv='{"kv_connector":"NixlConnector","kv_role":"kv_producer","kv_load_failure_policy":"fail","kv_connector_extra_config":{"kv_lease_duration":120,"num_threads":8}}'
  else
    kv='{"kv_connector":"NixlConnector","kv_role":"kv_consumer","kv_load_failure_policy":"fail","kv_connector_extra_config":{"num_threads":8}}'
  fi
  docker_rm "$name"
  docker run -d \
    --name "$name" \
    --gpus "\"device=${ALL_GPUS}\"" \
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
    -v "${FORWARD_ACT_PATCH}:/opt/viknow/forward_activation_prometheus.py:ro" \
    "${act_mount[@]}" \
    -e NVIDIA_VISIBLE_DEVICES="${ALL_GPUS}" \
    -e PYTHONPATH=/opt/viknow \
    -e CUDA_VISIBLE_DEVICES="${cuda_visible}" \
    -e PYTHONUNBUFFERED=1 \
    -e VLLM_USE_DEEP_GEMM=0 \
    -e VLLM_ENGINE_READY_TIMEOUT_S=1800 \
    -e VLLM_NIXL_SIDE_CHANNEL_HOST=127.0.0.1 \
    -e VLLM_NIXL_SIDE_CHANNEL_PORT="${nixl_port}" \
    -e VLLM_SSM_CONV_STATE_LAYOUT=DS \
    -e UCX_TLS="${UCX_TLS}" \
    -e UCX_MEMTYPE_CACHE=n \
    -e UCX_RNDV_SCHEME=put_zcopy \
    -e UCX_RNDV_THRESH=0 \
    -e UCX_PROTO_ENABLE=y \
    -e UCX_PROTO_INFO=y \
    -e UCX_LOG_LEVEL=warn \
    -e UCX_CUDA_IPC_ENABLE_GET_ZCOPY=on \
    -e UCX_CUDA_IPC_BW=50000MBs \
    -e CUDA_DEVICE_MAX_CONNECTIONS=8 \
    "${docker_entry[@]}" \
    "${act_env[@]}" \
    "${IMAGE}" \
    "${COMMON[@]}" \
    --port "${port}" \
    --gpu-memory-utilization "${util}" \
    --kv-transfer-config "${kv}" \
    "${extra[@]}"
  echo "started ${name} port=${port} role=${role} cuda_visible=${cuda_visible} nixl=${nixl_port}"
}

# v0.35 is Python 3.14 and has no /usr/lib/python3.13. v0.34 has 3.12 and 3.13.
# Mount sitecustomize only onto lib dirs this image actually has.
SITE_MOUNTS=()
for py in 3.12 3.13 3.14; do
  if docker run --rm --entrypoint test "${IMAGE}" -d "/usr/lib/python${py}"; then
    SITE_MOUNTS+=(-v "${SITE}:/usr/lib/python${py}/sitecustomize.py:ro")
  fi
done
if [[ ${#SITE_MOUNTS[@]} -eq 0 ]]; then
  echo "refusing: ${IMAGE} has no /usr/lib/python3.{12,13,14} for sitecustomize" >&2
  exit 1
fi

if [[ "${RESTART_P_ONLY:-}" == "1" ]]; then
  docker_rm qwen38-p01
else
  docker_rm qwen38-p01
  docker_rm qwen38-d23
fi

# P: KV stays 14GiB so 64 running seqs can stay resident. With
# --kv-cache-memory-bytes set, gpu-memory-utilization is only the boot
# free-memory check; it does not reserve activation headroom.
# Batch 32000 comes out of the ~7GiB driver free. If the startup max-batch
# probe OOMs, drop this to 28000. Do not set --max-num-active-seqs: unset
# means the running cap is max-num-seqs.
start_engine qwen38-p01 8510 p 5600 "0,1,2,3" 0.90 \
  --kv-cache-memory-bytes 15032385536 \
  --scheduling-policy fcfs \
  --max-num-seqs 64 \
  --max-num-batched-tokens 32000 \
  --long-prefill-token-threshold 2048 \
  --long-prefill-token-threshold-adaptive \
  --max-num-queued-reqs 128

if [[ "${RESTART_P_ONLY:-}" == "1" ]]; then
  exit 0
fi

start_engine qwen38-d23 8513 d 5603 "2,3,0,1" 0.92 \
  --kv-cache-memory-bytes 21474836480 \
  --max-num-seqs 64 --max-num-batched-tokens 4096

wait_http() {
  local url="$1" n=0
  while (( n < 240 )); do
    if curl -sf -m 5 "$url" >/dev/null; then
      echo "ready $url"
      return 0
    fi
    sleep 10
    n=$((n + 1))
  done
  echo "timeout $url"
  return 1
}

wait_http "http://127.0.0.1:8510/v1/models"
wait_http "http://127.0.0.1:8513/v1/models"
echo "done"