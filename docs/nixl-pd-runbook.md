# NIXL + 3P+1D 落地说明（给接手的 Agent）

236 上 Qwen3.6 **Prefill/Decode 分离**传 KV 走 **vLLM `NixlConnector`（pull / `ucp_get`）+ UCX**。本文是我们在无 NVLink、PCIe 同 NUMA 四卡上踩坑后的**可复现清单**，不是 vLLM 官方文档全文。

**代码位置**（GitHub 跳板仓）：`services/qwen36-vllm-pd/`（在分支 `cursor/embed-vl-dp3-c2ee` 等含 PD 的分支上；`main` 可能尚未合并）。

| 文件 | 作用 |
|------|------|
| `run-pd-3p1d.sh` | 现网 3P+1D 启动（GPU0–3、:8510–8513、:8500） |
| `run-pd-1p1d.sh` | 两路 1P+1D（调试 NIXL 时更简单） |
| `sitecustomize.py` | **必须**挂进容器：UCX `error_handling`、ZMQ 握手、可选 Mooncake 回移植 |
| `pd_pair_proxy.py` | P 选路 + 把 `kv_transfer_params` 转给 D |
| `loadtests/workload-b-vs-sf/RESULTS_PD.md` | NIXL 各阶段压测与现象 |

**环境约束**：只动 **GPU 0–3** 与 **:8500**；不要停 `viknow2-test`、embed/whisper（它们在 1/2/7 等卡上，但 P 的 KV 20GiB 是为邻卡留余量）。

---

## 1. 架构一页纸

```text
Client → nginx :8500 → pd_pair_proxy :8520
           → 某张 P :8510|8511|8512（kv_producer，prefill，max_tokens=1 或代理拆分）
           → NIXL 把 KV 从 P VRAM READ 到 D
           → D :8513（kv_consumer，decode 全量 max_tokens）
```

- **连接器**：`NixlConnector` only（Mooncake 是另一条线，见 §9）。
- **方向**：**Pull / GET**（D 从 P 拉）。**不要用 `NixlPushConnector` WRITE**——我们 1+1 短请求会挂死 60s+。
- **侧信道**：每个引擎独立 `VLLM_NIXL_SIDE_CHANNEL_PORT`（5600–5603），ZMQ 握手；端口冲突或握手线程死掉会导致 **某一整张 P 上 D 全部 pull 失败**。
- **块对齐**：P/D 必须同一 **`--speculative-config`（MTP-1）**、`--mamba-cache-mode align`、`--max-model-len` 等，否则 block size 不一致（2096 vs 2128）→ 出词乱码或 NIXL 失败。

**推荐镜像**：`vllm/vllm-openai:v0.29.0`（0.26 + MTP + 长前缀 NIXL 会在 D 上 `SSM can only have one local block`）。

---

## 2. kv-transfer-config（复制即可改端口）

**Prefill（producer）**：

```json
{
  "kv_connector": "NixlConnector",
  "kv_role": "kv_producer",
  "kv_load_failure_policy": "fail",
  "kv_connector_extra_config": {
    "kv_lease_duration": 120,
    "num_threads": 8
  }
}
```

**Decode（consumer）**：

```json
{
  "kv_connector": "NixlConnector",
  "kv_role": "kv_consumer",
  "kv_load_failure_policy": "fail",
  "kv_connector_extra_config": {
    "num_threads": 8
  }
}
```

CLI：`vllm serve ... --kv-transfer-config '<上 JSON 单行>'`

---

## 3. Docker：GPU 可见性是第一条硬要求

NIXL 跨卡要走 **CUDA IPC**。若容器只 `--gpus device=1`，**对端 GPU 不可见**，UCX 会退化成 **tcp + cuda_copy**，墙钟约 **330MB/s**；并发稍高时 D 长期 `WAITING_FOR_REMOTE_KVS`，E2E 十几秒～几十秒。

### 3.1 两路 1P+1D（`run-pd-1p1d.sh`）

| 容器 | 物理 GPU 都可见 | `CUDA_VISIBLE_DEVICES`（计算卡在前） |
|------|-----------------|-------------------------------------|
| qwen36-p0 | `0,1` | `0,1` → P 算在 0 |
| qwen36-d1 | `0,1` | `1,0` → D 算在 1 |
| qwen36-p2 | `2,3` | `0,1` → P 算在 2 |
| qwen36-d3 | `2,3` | `1,0` → D 算在 3 |

`--gpus '"device=0,1"'` 这种形式：**device 列表 = 该对里两张卡**。

### 3.2 3P+1D（`run-pd-3p1d.sh`）

四容器都 `--gpus '"device=0,1,2,3"'`，`CUDA_VISIBLE_DEVICES` 把**本进程用的那张物理卡放在 index 0**，后面跟 D 或其它 P，例如：

- `qwen36-p0` → `0,3,1,2`
- `qwen36-p1` → `1,3,0,2`
- `qwen36-p2` → `2,3,0,1`
- `qwen36-d3` → `3,0,1,2`（D 要从三张 P 拉 KV）

### 3.3 其它 Docker 选项（和脚本保持一致）

- `--network host --ipc host --pid host`
- `--cap-add SYS_PTRACE`（主机 `kernel.yama.ptrace_scope=1` 时，没有它 cuda_ipc 常失败）
- `--device /dev/nvidia-caps/nvidia-cap1` 与 `nvidia-cap2`
- **挂载** `sitecustomize.py` 到 **Python 3.12 与 3.13** 的 `sitecustomize.py`（镜像用哪个版本就生效哪个）

---

## 4. UCX / NIXL 环境变量（现网生效组合）

```bash
UCX_TLS=sm,self,cuda_ipc,cuda_copy
UCX_MEMTYPE_CACHE=n
UCX_CUDA_IPC_ENABLE_GET_ZCOPY=on
UCX_CUDA_IPC_BW=50000MBs
VLLM_NIXL_SIDE_CHANNEL_HOST=127.0.0.1
VLLM_NIXL_SIDE_CHANNEL_PORT=<每引擎唯一，如 5600>
```

### 4.1 不要做什么

| 误区 | 后果 |
|------|------|
| `UCX_TLS=all` 或 `UCX_NET_DEVICES=all` | AM 走 tcp，VRAM 路径 ~330MB/s，D 排队等 KV |
| TLS 里去掉 `cuda_copy` | UCX 把 VRAM 当 host，注册/传输全错 |
| TLS 里保留 `tcp`（在修 AM 之前） | 与 peer error handling 叠加，仍卡 tcp |
| 单卡 `device=N` 容器 | 对端不可见 → 无真 IPC |
| `NixlPushConnector` | 我们 hybrid Mamba 上短请求挂死 |
| P/D **不同的** `--speculative-config` 或关 MTP 只一侧 | Mamba block 大小不一致 |
| 不设 `sitecustomize.py` | 默认 `ucx_error_handling_mode=peer` 拒 sm，回到慢路径 |
| 多个引擎 **共用** 同一个 `VLLM_NIXL_SIDE_CHANNEL_PORT` | 握手混乱 |
| `torch.cuda` / `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` 与 NIXL 叠用 | 有环境会拒注册（我们未作为默认） |

### 4.2 `sitecustomize.py` 在干什么（必须挂）

1. **Hook `nixl_agent.create_backend`**：对 backend `UCX` 设 `ucx_error_handling_mode=none`，让 **sm** 能做 AM（否则只有 tcp，~330MB/s）。
2. **Guard `_nixl_handshake_listener`**：ZMQ 收到 **2 帧**脏包时原版会 `ValueError` 整条线程退出、**:5601 不再监听** → D 对该 P 的 `failed_transfers` 飙升；补丁会 **重绑 listen**。
3. （若开 Mooncake MultiConnector）回移植 #50388 / #54643 / #54870 — **纯 Nixl-only 可不依赖 3**，但不要删掉 1、2。

启动后容器 stdout 应有：`[nixl_force_cuda_ipc] patched ... ucx_error_handling_mode=none`。

### 4.3 无 NVLink 时为什么还要 `UCX_CUDA_IPC_ENABLE_GET_ZCOPY`

`NixlConnector` 在 D 侧是 **`ucp_get`（READ）**。UCX 1.21 在无 NVLink 时默认 **不** 对 GET 走 cuda_ipc，会选：

`software emulation | sysv/memory`（~700MB/s，仍比 tcp 好，但高并发不够）

打开 `GET_ZCOPY=on` 后，日志里应出现：

`remote memory read ... → zero-copy | cuda_ipc/cuda`

我们短请求 NIXL 单次 ~10–15ms 量级（~246–303MB KV）。

---

## 5. 验证流程（接手 Agent 按顺序做）

### 5.1 进程与端口

```bash
curl -sf http://127.0.0.1:8510/v1/models
curl -sf http://127.0.0.1:8513/v1/models
curl -sf http://127.0.0.1:8500/health
ss -lntp | grep -E '560[0-3]|851[0-3]|8520'
```

### 5.2 短请求冒烟（经 :8500）

```bash
# thinking 关、短 prompt，期望很快返回，且内容是正常算术而非乱码
curl -sS http://127.0.0.1:8500/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"Qwen/Qwen3.6-35B-A3B-FP8","messages":[{"role":"user","content":"1+1=?"}],"max_tokens":16,"temperature":0}'
```

- 乱码 → 先查 **P/D block size / MTP 是否一致**，不要先怪 NIXL。
- 60s 超时 → 查 **Push 是否误开**、D 是否 `Waiting=Deferred` 长期不 decode。

### 5.3 看 D 日志（10s 一行）

```bash
docker logs qwen36-d3 --since 5m 2>&1 | tail -30
```

健康态应类似：

- `Running: >0`，`Waiting: 0`（或极低）
- `KV Transfer metrics: Avg xfer time (ms)=10–20` 量级（视前缀大小）
- **不要**长期全是 `Running: 0, Waiting=Deferred` 且 generation 几乎为 0

### 5.4 Prometheus（sidecar :9108，instance 8513）

```promql
sum(rate(vllm:nixl_xfer_time_seconds_sum{instance="127.0.0.1:8513"}[5m]))
  / sum(rate(vllm:nixl_xfer_time_seconds_count{instance="127.0.0.1:8513"}[5m]))
```

优化前常 **>1s**；CUDA IPC GET 后常 **<0.05s**（与并发共享带宽有关）。

### 5.5 UCX 协议表（排障金标准）

临时把某引擎 `UCX_LOG_LEVEL=info`，发一条会触发 KV 转的请求，在日志里搜：

- **好**：`cuda_ipc/cuda`、`zero-copy`
- **差**：`software emulation | sysv`、`tcp`

---

## 6. 常见问题对照表

| 现象 | 优先查 |
|------|--------|
| D E2E 很长，日志 `Waiting=Deferred`，decode 几乎不动 | NIXL 慢或失败；GPU 不可见；UCX 未走 cuda_ipc GET；`UCX_TLS=all` |
| 只有 **某一个 P** 的请求慢/500，其它 P 正常 | 该 P 的 **:560x 握手线程死了**（ZMQ 2 帧）；`sitecustomize` 未挂载；重启该 P |
| 出词乱码 | MTP/block size；`--mamba-cache-mode align`；`VLLM_SSM_CONV_STATE_LAYOUT=DS` |
| `failed_transfers` 涨、`remote_port=5601` 握手失败 | 上一条；确认 `VLLM_NIXL_SIDE_CHANNEL_PORT` 与 `ss` 一致 |
| 1+1 挂 60s | 是否误用 **Push**；D 是否在等永远不会到的 KV |
| P 能起 D OOM / P1 P2 起不来 | **邻卡** embed/whisper 占显存；P 用 `--kv-cache-memory 20GiB` + batched 65536，不要 131072 |
| 长前缀 + MTP 0.26 D 崩溃 | 升到 **0.29** 或关 MTP |
| Mooncake 一开就 hybrid unpack 崩 | 用 `sitecustomize` 回移植；**D 不要挂 Mooncake consumer**（0.29 断言） |

---

## 7. 与 PD 代理的关系（NIXL 前提）

NIXL 只负责 **P 算完 prefill 后 KV 到 D**。对外一次 chat 仍是：

1. 代理选 P → P 跑 prefill（常 `max_tokens=1` 或内部阶段）
2. 代理带 `kv_transfer_params` 调 D → D pull KV → decode

`pd_pair_proxy.py` 默认 **`least_inflight`** 分 P；`prefix_hash` 会把负载打到单 P（我们 Workload B 上 **QPS 暴跌**，除非就是为了 cache 实验）。

---

## 8. 性能预期（别用错指标）

- 单次 KV **~246–303MB**（视序列长度），优化后 **无争用 ~10–20ms**。
- Prometheus `nixl_xfer` 的 **MB/s = 总字节/各次耗时之和**，并发重叠时 **不能**当墙钟带宽。
- 墙钟带宽历史上：**~330MB/s（tcp）→ ~700MB/s（sysv GET）→ CUDA IPC GET 后 E2E 瓶颈回到 P 算力与单 D decode 并发**（见 `RESULTS_PD.md`）。

---

## 9. Mooncake / LMCache（易与 NIXL 混）

- **现网推理路径**：`NixlConnector` only，`./run-pd-3p1d.sh`。
- **LMCache MultiConnector**：我们 hybrid Qwen3.6 上 **c20 QPS 0.45**，已撤。
- **Mooncake Store**：仅 P、多连接器；D 必须 Nixl-only；需 `sitecustomize` 回移植 + master TTL；B workload 收益有限。脚本：`run-pd-3p1d-mooncake.sh`。**接 NIXL 不要先上 Mooncake。**

---

## 10. 回滚

```bash
cd services/qwen36-vllm-pd
./stop-pd-restore-dp4.sh   # 恢复四卡 DP4 vllm-vlm :8500
```

---

## 11. 给接手 Agent 的最小任务单

1. 从分支拉 `services/qwen36-vllm-pd/`，在 236 同路径或 `rsync`，**不要手搓一半环境变量**。
2. 确认 **四卡互相可见** + **sitecustomize 双路径挂载** + **5600–5603 独立**。
3. `run-pd-1p1d.sh` 先打通 **一对** P/D，再扩 3P+1D。
4. 冒烟 **1+1** + 看 D **KV Transfer ms** + UCX 日志 **cuda_ipc**。
5. 仍失败：贴 **D 日志 20 行**、**P 侧 channel 端口 `ss`**、**`docker inspect` 的 `--gpus` 与 `CUDA_VISIBLE_DEVICES`**，再改配置。

---

*维护：与 `services/qwen36-vllm-pd/README.md`、`loadtests/workload-b-vs-sf/RESULTS_PD.md` 同步；236 现网以实际 `docker inspect qwen36-p0` / `qwen36-d3` 为准。*