#!/usr/bin/env bash
# Qwen4-35B-A3B-FP8 on GPU 0-3: four independent single-GPU vLLM instances behind an
# nginx least_conn LB on :8500. Each instance keeps its own prefix cache.
# Replaces qwen38-tp4. The LB keeps the port and the served model name clients already use.
#
#   run-qwen4-x4.sh up              stop the old :8500 stack, start 4 instances + LB
#   run-qwen4-x4.sh down            stop the whole Qwen4 stack
#   run-qwen4-x4.sh instance <gpu>  drain one instance at the LB, restart it, put it back
#   run-qwen4-x4.sh restart         stop all four instances and start them together
#   run-qwen4-x4.sh lb              (re)start only the LB
#   run-qwen4-x4.sh warmup          compile the per-instance JIT kernels the first requests would hit
#   run-qwen4-x4.sh status
#
# The shared LMCache server is not part of this deploy: it pinned 128 GiB and the
# hit rate did not justify it. up/down/restart remove a leftover qwen4-lmcache container.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${VLLM_IMAGE:-vllm-openai:qwen4-lmcache059}"
LB_IMAGE="${LB_IMAGE:-nginx:1.27-alpine}"
MODEL_DIR="${MODEL_DIR:-/data/likai/models/Qwen4-35B-A3B-FP8}"
SERVED="${SERVED_MODEL:-Qwen/Qwen3.6-35B-A3B-FP8}"
SERVED_ALIAS="${SERVED_MODEL_ALIAS:-Qwen/Qwen4-35B-A3B-FP8}"
PREFIX="${NAME_PREFIX:-qwen4}"
GPUS="${GPUS:-0 1 2 3}"
LB_PORT="${LB_PORT:-8500}"
BASE_PORT="${BASE_PORT:-8511}"
LMCACHE="${LMCACHE:-0}"
LMCACHE_PORT="${LMCACHE_PORT:-8520}"
LMCACHE_HTTP_PORT="${LMCACHE_HTTP_PORT:-8521}"
LMCACHE_L1_GB="${LMCACHE_L1_GB:-128}"
# 32 matches the old TP4 engine cap. KV holds about 27 full 156k sequences,
# and the scheduler queues on KV past that. 32768 batched tokens doubles the
# profiled 1.7 GiB activation at 16384, so it costs a few GiB of KV and halves
# the chunks of a 156k prefill.
MAX_NUM_SEQS="${MAX_NUM_SEQS:-32}"
MAX_BATCHED_TOKENS="${MAX_BATCHED_TOKENS:-32768}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-156000}"
GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.88}"
CACHE_DIR="${CACHE_DIR:-${DIR}/cache}"
DRAIN_TIMEOUT_S="${DRAIN_TIMEOUT_S:-300}"
SPEC='{"method":"mtp","num_speculative_tokens":3,"index_share_for_mtp_iteration":true}'
KV_TRANSFER="{\"kv_connector\":\"LMCacheMPConnector\",\"kv_role\":\"kv_both\",\"kv_connector_extra_config\":{\"lmcache.mp.port\":${LMCACHE_PORT},\"lmcache.mp.mq_timeout\":300}}"
LOG_OPTS=(--log-opt max-size=200m --log-opt max-file=5)

read -r -a GPU_LIST <<<"${GPUS}"
gpu_csv="$(IFS=,; echo "${GPU_LIST[*]}")"

port_of() {
  local i
  for i in "${!GPU_LIST[@]}"; do
    if [[ "${GPU_LIST[$i]}" == "$1" ]]; then
      echo $((BASE_PORT + i))
      return 0
    fi
  done
  echo "gpu $1 is not in GPUS='${GPUS}'" >&2
  return 1
}

start_lmcache() {
  docker rm -f "${PREFIX}-lmcache" >/dev/null 2>&1 || true
  echo "starting ${PREFIX}-lmcache port=${LMCACHE_PORT} http=${LMCACHE_HTTP_PORT} (healthcheck, /metrics) l1=${LMCACHE_L1_GB}G"
  # --pid host keeps worker PIDs unique across the instance containers; --ipc host is what
  # CUDA IPC needs to hand KV pages between the vLLM workers and this server.
  docker run -d \
    --name "${PREFIX}-lmcache" \
    --gpus "\"device=${gpu_csv}\"" \
    --network host --ipc host --pid host \
    --ulimit memlock=-1 \
    "${LOG_OPTS[@]}" \
    -e PYTHONUNBUFFERED=1 \
    -e LMCACHE_DISABLE_BANNER=1 \
    -e LMCACHE_TRACK_USAGE=false \
    --entrypoint lmcache \
    "${IMAGE}" server \
    --port "${LMCACHE_PORT}" \
    --http-port "${LMCACHE_HTTP_PORT}" \
    --l1-size-gb "${LMCACHE_L1_GB}" \
    --l1-init-size-gb 20 \
    --max-gpu-workers "${#GPU_LIST[@]}" \
    --max-cpu-workers 8 \
    --chunk-size 1024 \
    --l1-align-bytes 16384 \
    --eviction-trigger-watermark 0.85 \
    --eviction-ratio 0.10 \
    --eviction-policy LRU \
    --supported-transfer-mode lmcache_driven >/dev/null

  local n=0
  until curl -sf -m 3 "http://127.0.0.1:${LMCACHE_HTTP_PORT}/healthcheck" >/dev/null; do
    if ! docker inspect -f '{{.State.Running}}' "${PREFIX}-lmcache" 2>/dev/null | grep -q true; then
      echo "${PREFIX}-lmcache exited" >&2
      docker logs --tail 60 "${PREFIX}-lmcache" >&2 || true
      return 1
    fi
    n=$((n + 1))
    if ((n > 60)); then
      echo "timeout waiting for lmcache healthcheck" >&2
      docker logs --tail 60 "${PREFIX}-lmcache" >&2 || true
      return 1
    fi
    sleep 2
  done
  echo "ready ${PREFIX}-lmcache"
}

# FlashInfer and Triton compile kernels on first use (about two minutes per start, plus a
# two-second stall on the first request of each new shape). Keeping their caches on the host
# makes restarts reuse them. The image ships files under /root/.cache, so seed from it.
seed_cache() {
  local cdir="$1"
  if [[ -d "${cdir}/dot-cache" ]]; then
    return 0
  fi
  mkdir -p "${cdir}/dot-cache" "${cdir}/triton"
  docker run --rm --network none -v "${cdir}/dot-cache:/seed" --entrypoint sh "${IMAGE}" \
    -c 'cp -a /root/.cache/. /seed/ 2>/dev/null || true'
}

# The LMCache server maps each instance's whole KV cache (about 41 GiB) over CUDA IPC, so
# that GPU memory outlives the instance until the server lets go of it. SIGTERM makes the
# connector unregister at once; after a SIGKILL or a crash the server only reaps the worker
# about two minutes later. An instance started before that sizes itself against a half-full
# GPU and then dies in memory profiling when the memory comes back, so wait for the GPU.
stop_instance() {
  local gpu="$1" name="${PREFIX}-gpu$1" n=0 used
  docker stop -t 60 "${name}" >/dev/null 2>&1 || true
  docker rm -f "${name}" >/dev/null 2>&1 || true
  while ((n < 100)); do
    used="$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i "${gpu}")"
    if ((used < 4000)); then
      return 0
    fi
    sleep 2
    n=$((n + 1))
  done
  echo "GPU ${gpu} still holds ${used} MiB after stopping ${name}" >&2
  return 1
}

start_instance() {
  local gpu="$1" port name cdir
  port="$(port_of "${gpu}")"
  name="${PREFIX}-gpu${gpu}"
  cdir="${CACHE_DIR}/gpu${gpu}"
  seed_cache "${cdir}"
  local kv_args=()
  if [[ "${LMCACHE}" == "1" ]]; then
    kv_args=(--kv-transfer-config "${KV_TRANSFER}")
  fi
  stop_instance "${gpu}"
  echo "starting ${name} GPU=${gpu} port=${port} seqs=${MAX_NUM_SEQS} batched=${MAX_BATCHED_TOKENS} len=${MAX_MODEL_LEN} lmcache=${LMCACHE}"
  docker run -d \
    --name "${name}" \
    --gpus "\"device=${gpu}\"" \
    --network host --ipc host --pid host \
    --ulimit memlock=-1 \
    --ulimit stack=67108864 \
    "${LOG_OPTS[@]}" \
    -v "${MODEL_DIR}:/model:ro" \
    -v "${cdir}/dot-cache:/root/.cache" \
    -v "${cdir}/triton:/root/.triton" \
    -e PYTHONUNBUFFERED=1 \
    -e HF_HUB_OFFLINE=1 \
    -e VLLM_NO_USAGE_STATS=1 \
    -e VLLM_ENGINE_READY_TIMEOUT_S=1800 \
    -e LMCACHE_DISABLE_BANNER=1 \
    -e LMCACHE_TRACK_USAGE=false \
    "${IMAGE}" \
    /model \
    --host 0.0.0.0 \
    --port "${port}" \
    --served-model-name "${SERVED}" "${SERVED_ALIAS}" \
    --trust-remote-code \
    --tensor-parallel-size 1 \
    --kv-cache-dtype nvfp4 \
    --attention-config.indexer_kv_dtype fp8 \
    --max-model-len "${MAX_MODEL_LEN}" \
    --enable-prefix-caching \
    --disable-flashinfer-autotune \
    --speculative-config "${SPEC}" \
    --enable-auto-tool-choice \
    --tool-call-parser qwen4 \
    --reasoning-parser qwen4 \
    --default-chat-template-kwargs '{"enable_thinking":false}' \
    --uvicorn-log-level warning \
    --gpu-memory-utilization "${GPU_MEM_UTIL}" \
    --scheduling-policy priority \
    --max-num-seqs "${MAX_NUM_SEQS}" \
    --max-num-batched-tokens "${MAX_BATCHED_TOKENS}" \
    "${kv_args[@]}" >/dev/null
}

# $1 is an optional GPU whose backend is marked down, so nginx stops sending it new requests.
write_lb_conf() {
  local conf="${DIR}/nginx-${PREFIX}-lb.conf" drain="${1:-}" gpu flag
  {
    cat <<EOF
worker_processes 4;
worker_rlimit_nofile 65535;
error_log /dev/stderr warn;
pid /tmp/nginx.pid;
events { worker_connections 8192; }
http {
  log_format lb '\$remote_addr [\$time_iso8601] "\$request" \$status \$body_bytes_sent '
                'rt=\$request_time urt=\$upstream_response_time up=\$upstream_addr us=\$upstream_status';
  access_log /dev/stdout lb;

  upstream ${PREFIX}_backends {
    # The zone shares connection counts across workers so least_conn sees the real load.
    zone ${PREFIX}_backends 256k;
    least_conn;
EOF
    for gpu in "${GPU_LIST[@]}"; do
      flag=""
      if [[ "${gpu}" == "${drain}" ]]; then
        flag=" down"
      fi
      echo "    server 127.0.0.1:$(port_of "${gpu}") max_fails=2 fail_timeout=10s${flag};"
    done
    cat <<EOF
    keepalive 256;
  }

  server {
    listen ${LB_PORT} backlog=4096;
    server_name _;
    client_max_body_size 0;
    client_body_buffer_size 8m;

    location / {
      proxy_pass http://${PREFIX}_backends;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_set_header Host \$http_host;
      proxy_set_header X-Real-IP \$remote_addr;
      proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
      # SSE tokens must not sit in a proxy buffer.
      proxy_buffering off;
      proxy_connect_timeout 3s;
      proxy_read_timeout 3600s;
      proxy_send_timeout 3600s;
      proxy_next_upstream error timeout;
      proxy_next_upstream_tries ${#GPU_LIST[@]};
      add_header X-Qwen4-Upstream \$upstream_addr always;
    }
  }
}
EOF
  } >"${conf}"
  echo "${conf}"
}

start_lb() {
  local conf
  conf="$(write_lb_conf)"
  docker run --rm --network none -v "${conf}:/etc/nginx/nginx.conf:ro" "${LB_IMAGE}" nginx -t
  docker rm -f "${PREFIX}-lb" >/dev/null 2>&1 || true
  echo "starting ${PREFIX}-lb :${LB_PORT} -> $(for g in "${GPU_LIST[@]}"; do printf ':%s ' "$(port_of "$g")"; done)"
  docker run -d \
    --name "${PREFIX}-lb" \
    --network host \
    --restart unless-stopped \
    --log-opt max-size=100m --log-opt max-file=5 \
    -v "${conf}:/etc/nginx/nginx.conf:ro" \
    "${LB_IMAGE}" >/dev/null
}

lb_running() {
  docker inspect -f '{{.State.Running}}' "${PREFIX}-lb" 2>/dev/null | grep -q true
}

# Rewrites the conf in place (the container bind-mounts the file) and reloads nginx, which
# lets requests already in flight finish on the old workers.
lb_reload() {
  write_lb_conf "${1:-}" >/dev/null
  docker exec "${PREFIX}-lb" nginx -t -q
  docker exec "${PREFIX}-lb" nginx -s reload
}

drain_instance() {
  local gpu="$1" port n=0 busy idle=0
  port="$(port_of "${gpu}")"
  lb_reload "${gpu}"
  echo "draining ${PREFIX}-gpu${gpu} (up to ${DRAIN_TIMEOUT_S}s)"
  while ((n < DRAIN_TIMEOUT_S)); do
    busy="$({ curl -s -m 3 "http://127.0.0.1:${port}/metrics" || true; } |
      awk '/^vllm:num_requests_(running|waiting)\{/ {s += $NF} END {print s + 0}')"
    if [[ "${busy}" == "0" ]]; then
      idle=$((idle + 1))
      if ((idle >= 3)); then
        return 0
      fi
    else
      idle=0
    fi
    sleep 1
    n=$((n + 1))
  done
  echo "${PREFIX}-gpu${gpu} still has ${busy} requests after ${DRAIN_TIMEOUT_S}s, restarting anyway" >&2
}

wait_instances() {
  local gpus=("$@") n=0 gpu port name pending
  while ((n < 180)); do
    pending=()
    for gpu in "${gpus[@]}"; do
      port="$(port_of "${gpu}")"
      name="${PREFIX}-gpu${gpu}"
      if curl -sf -m 5 "http://127.0.0.1:${port}/health" >/dev/null; then
        continue
      fi
      if ! docker inspect -f '{{.State.Running}}' "${name}" 2>/dev/null | grep -q true; then
        echo "${name} exited" >&2
        docker logs --tail 80 "${name}" >&2 || true
        return 1
      fi
      pending+=("${name}")
    done
    if ((${#pending[@]} == 0)); then
      echo "ready: ${gpus[*]/#/${PREFIX}-gpu}"
      return 0
    fi
    sleep 10
    n=$((n + 1))
  done
  echo "timeout waiting for: ${pending[*]}" >&2
  return 1
}

# One pass per instance: a cold long prompt, then the same prefix arriving from a neighbour.
# That covers the prefill and the load-from-LMCache shapes before real traffic reaches them.
warmup() {
  local gpus=("$@") gpu i n a b
  n=${#GPU_LIST[@]}
  for gpu in "${gpus[@]}"; do
    for i in "${!GPU_LIST[@]}"; do
      if [[ "${GPU_LIST[$i]}" == "${gpu}" ]]; then
        b="http://127.0.0.1:$((BASE_PORT + i))"
        a="http://127.0.0.1:$((BASE_PORT + (i + 1) % n))"
        BACKEND_URLS="${a},${b}" MODEL="${SERVED}" python3 "${DIR}/smoke.py" cache | tail -2
        BACKEND_URLS="${b},${a}" MODEL="${SERVED}" python3 "${DIR}/smoke.py" cache | tail -2
      fi
    done
  done
}

stop_old_stack() {
  echo "stopping qwen38 stack and anything on :${LB_PORT}"
  docker rm -f qwen38-tp4 qwen38-p01 qwen38-d23 v07-q38-isolated >/dev/null 2>&1 || true
  if command -v fuser >/dev/null 2>&1; then
    fuser -k "${LB_PORT}/tcp" 2>/dev/null || true
  fi
  local n=0 used
  while ((n < 30)); do
    used="$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i "${gpu_csv}" | sort -n | tail -1)"
    if ((used < 2000)); then
      return 0
    fi
    sleep 2
    n=$((n + 1))
  done
  echo "GPU ${gpu_csv} still holds ${used} MiB after stopping the old stack" >&2
  return 1
}

down() {
  local gpu
  docker rm -f "${PREFIX}-lb" >/dev/null 2>&1 || true
  for gpu in "${GPU_LIST[@]}"; do
    docker rm -f "${PREFIX}-gpu${gpu}" >/dev/null 2>&1 || true
  done
  docker rm -f "${PREFIX}-lmcache" >/dev/null 2>&1 || true
}

status() {
  local gpu port
  docker ps -a --filter "name=^${PREFIX}-" --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
  for gpu in "${GPU_LIST[@]}"; do
    port="$(port_of "${gpu}")"
    printf '%s-gpu%s :%s health=%s\n' "${PREFIX}" "${gpu}" "${port}" \
      "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:${port}/health" || true)"
  done
  printf 'lb :%s health=%s\n' "${LB_PORT}" \
    "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:${LB_PORT}/health" || true)"
  if [[ "${LMCACHE}" == "1" ]]; then
    printf 'lmcache :%s %s\n' "${LMCACHE_HTTP_PORT}" \
      "$(curl -s -m 5 "http://127.0.0.1:${LMCACHE_HTTP_PORT}/healthcheck" || true)"
  fi
}

case "${1:-}" in
  up)
    down
    stop_old_stack
    if [[ "${LMCACHE}" == "1" ]]; then
      start_lmcache
    fi
    for gpu in "${GPU_LIST[@]}"; do
      start_instance "${gpu}"
    done
    start_lb
    wait_instances "${GPU_LIST[@]}"
    if [[ "${LMCACHE}" == "1" ]]; then
      warmup "${GPU_LIST[@]}" || echo "warmup failed, the stack is still serving" >&2
    fi
    curl -sS -m 10 "http://127.0.0.1:${LB_PORT}/v1/models"
    echo
    ;;
  down)
    down
    ;;
  restart)
    echo "restarting ${GPU_LIST[*]/#/${PREFIX}-gpu} together; :${LB_PORT} fails until they are back"
    if [[ "${LMCACHE}" != "1" ]]; then
      docker rm -f "${PREFIX}-lmcache" >/dev/null 2>&1 || true
    fi
    pids=()
    for gpu in "${GPU_LIST[@]}"; do
      start_instance "${gpu}" &
      pids+=("$!")
    done
    rc=0
    for pid in "${pids[@]}"; do
      wait "${pid}" || rc=1
    done
    if ((rc != 0)); then
      echo "one or more instances failed to start" >&2
      exit 1
    fi
    wait_instances "${GPU_LIST[@]}"
    if lb_running; then
      lb_reload
      echo "all instances are back in the LB"
    fi
    if [[ "${LMCACHE}" == "1" ]]; then
      for gpu in "${GPU_LIST[@]}"; do
        warmup "${gpu}" &
      done
      wait || echo "warmup failed, the instances are still serving" >&2
    fi
    ;;
  instance)
    port_of "${2:?usage: $0 instance <gpu>}" >/dev/null
    if lb_running; then
      drain_instance "$2"
    fi
    start_instance "$2"
    wait_instances "$2"
    if [[ "${LMCACHE}" == "1" ]]; then
      warmup "$2" || echo "warmup failed, the instance is still serving" >&2
    fi
    if lb_running; then
      lb_reload
      echo "${PREFIX}-gpu$2 is back in the LB"
    fi
    ;;
  lb)
    start_lb
    ;;
  warmup)
    warmup "${GPU_LIST[@]}"
    ;;
  status)
    status
    ;;
  *)
    sed -n '2,16p' "${BASH_SOURCE[0]}" >&2
    exit 2
    ;;
esac
