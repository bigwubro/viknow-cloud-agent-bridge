# Qwen3.8 Prefill 激活显存观测

vLLM **0.34** 的 `/metrics` **没有**「每次 prefill forward 的 PyTorch 激活字节」这类指标；只有：

- `vllm:iteration_tokens_total` — **每个 scheduler step** 处理的 token 数（P 上绝大多数 step 即 prefill batch）
- `vllm:kv_cache_usage_perc` — KV 池占用比例
- DCGM `DCGM_FI_DEV_FB_USED` — **整卡** framebuffer，含权重、固定 KV、图、激活与缓存

因此「每次 prefill 激活」需要 **代理观测** 或 **进程内埋点**。

## 方案 A：不改容器（推荐先做）

在 236 上对 **P（:8510）** 跑跳板仓脚本，在 **每个 iteration 边界** 采样 GPU 显存：

```bash
# 236 上（qwen38-p01 运行中）
python3 /path/to/observe-prefill-activation.py \
  --gpus 0,1 \
  --duration 300 \
  -o /tmp/prefill-vram.csv
```

同时在另一终端打负载（agent / workload）。CSV 列含义：

| 列 | 含义 |
|----|------|
| `tokens_this_step` | 本 step 的 `iteration_tokens` 增量 ≈ 本步 batched prefill tokens |
| `fb_used_max_mib` | 本 step 期间 GPU0+1 `memory.used` 峰值之和 |
| `fb_above_idle_max_mib` | 相对脚本启动时 idle 的增量（仍含 KV 增长、碎片，非纯激活） |

**解读：**

- P 实例若几乎只做 prefill，**step ≈ prefill forward**。
- 若要逼近「激活」：在 **KV 变化很小** 的窗口看 `fb_above_idle_max_mib`；或减估算  
  `ΔKV ≈ Δ(kv_cache_usage_perc) × 14GiB`（固定 KV 上限时）。
- Grafana 上可把 DCGM 与 `rate(vllm:iteration_tokens_total_count[1m])` 同屏，但 scrape 间隔通常 **≥1s**，细于 step 的尖峰会漏，需本脚本或提高 DCGM scrape（仅短时可接受）。

## 方案 A2：进程内真值 + Prometheus（已选实现）

`forward_activation_prometheus.py` 钩住 `GPUModelRunner.execute_model`（仅 `VIKNOW_FORWARD_ACT_MEM=1` 且 `total_num_scheduled_tokens>0`）：

| 指标 | 含义 |
|------|------|
| `viknow_forward_cuda_peak_mib{tp_rank}` | 单次 forward 内 `torch.cuda.max_memory_allocated` 峰值（MiB） |
| `viknow_forward_batched_tokens{tp_rank}` | 同一步的 batched tokens |
| `viknow_forward_cuda_alloc_delta_mib{tp_rank}` | forward 前后 `memory_allocated` 差 |

**部署（236）：**

1. 把 `forward_activation_prometheus.py` 挂到 `/opt/viknow`（`run-qwen38-1p1d.sh` 已加 volume + `PYTHONPATH`）。
2. 将 `sitecustomize-forward-act-snippet.py` 内容 **追加** 进 `sitecustomize.py`。
3. **重建** `qwen38-p01`（`VIKNOW_FORWARD_ACT_MEM=1` 默认仅 P）。

**Grafana 里看「tokens ↔ 激活」：**

- 峰值 P99：`histogram_quantile(0.99, sum(rate(viknow_forward_cuda_peak_mib_bucket[5m])) by (le, tp_rank))`
- 粗斜率（MiB/1k tokens，全局均值比）：  
  `(sum(rate(viknow_forward_cuda_peak_mib_sum[10m])) / sum(rate(viknow_forward_cuda_peak_mib_count[10m]))) / (sum(rate(viknow_forward_batched_tokens_sum[10m])) / sum(rate(viknow_forward_batched_tokens_count[10m]))) * 1000`

**读数注意：**

- 含 **整段 execute_model**（含 prepare + forward），不仅是 logits 前最后一层；比 DCGM 接近「每次 forward」真值。
- `peak_mib` 是该 **TP rank 本地 GPU** 的 allocator 峰值，不是 KV 池字节数；两卡看 `tp_rank=0/1`，引擎级取 `max`。
- 每步一次 `cuda.synchronize`，有 **轻微** 性能开销；不需要时 `VIKNOW_FORWARD_ACT_MEM=0` 重建容器。

## 方案 B：进程内精确（日志版，未选）

在已有 **`sitecustomize.py`** 里对 `GPUWorker.execute_model` / `GPUModelRunner.execute_model` 打补丁（与 NIXL patch 同路径挂载）：

1. `torch.cuda.synchronize()`
2. `mem0 = torch.cuda.memory_allocated()`；可选 `reset_peak_memory_stats()`
3. 调用原 `execute_model`
4. `sync` 后记录 `memory_allocated()` 与 `max_memory_allocated()` 差值
5. 打 **结构化日志**（json line），字段：`total_num_scheduled_tokens`、per-GPU peak、delta

Prometheus 侧目前没有官方 histogram 字段；若要上图，可：

- 先用 **日志 + Loki/离线分析**，或
- 在 API 进程用 `prometheus_client` 起 sidecar exporter（改动较大）。

**代价：** 重启 `qwen38-p01`；每 step 多一次 `synchronize`，对延迟有轻微影响，仅建议在压测/诊断窗口开启（可用环境变量 `VIKNOW_PREFILL_MEM=1` 门控）。

## 方案 C：离线剖析（抽样几次）

```bash
# vLLM 内置 profiler（需 --profiler-config，会重启）
# 或单次 Nsight / torch.profiler 包在 prefill 请求上
```

适合对齐算子级激活，不适合 7×24 连续观测。

## batch tokens ↔ 显存：两个斜率

你需要的关系一般拆成两项（同一 scheduler step 里 batched tokens = `T`）：

```text
Δ显存_step ≈ (MiB/1k)_KV × (T/1000) + (MiB/1k)_act × (T/1000) + 噪声
```

| 分量 | 含义 | 方案 1 能否估计 | 典型可信度 |
|------|------|----------------|------------|
| **(MiB/1k)_KV** | 本步写入 KV 池的持久缓存 | **能**，用 `Δ(kv_cache_usage_perc) × KV_cap` | 中等：块对齐会阶梯跳变 |
| **(MiB/1k)_act** | prefill forward **瞬时激活**尖峰 | **仅在有 headroom 时** | 卡已顶满时 FB 不动 → 斜率测出来是 0 |

### 推荐常数（来自 P 上 `vllm:cache_config_info`，不跑负载）

Prometheus（`:8510`）里：

- `kv_cache_memory_bytes` = `15032385536`（14 GiB，**按 TP rank / GPU** 理解，与脚本 `--kv-cap-gib 14 --num-gpus 2` 一致）
- `kv_cache_size_tokens` = `1399783`（池满时可存 token 数）

```text
(MiB/1k)_KV ≈ kv_cache_memory_bytes / kv_cache_size_tokens × 1000 / 2^20
            ≈ 10.3 MiB / 1k tokens（双卡池合计的持久 KV，不是激活）
```

这是 **池设计比**，比用单步 `Δkv%×cap` 稳定（后者在块分配时会夸大，例如一次 step 塞 25k token 会整块跳）。

### (MiB/1k)_act 怎么标定（仍不改 vLLM）

1. 选 **有 headroom** 时段：单卡 `memory.used` 明显低于稳态顶（例如重启后、低 KV%、或刚降载）。  
2. 跑 `observe-prefill-activation.py` + `--calibrate`，看 **dynamic proxy** 斜率。  
3. 若 ΔFB 全程为 0（现网长期 ~88.5 GiB/卡已顶死），**不能**用方案 1 从 Prometheus 推出激活斜率；需要 **单独 benchmark 窗口**（短时抬负载 + 重启后前几分钟的 CSV），或接受 **解析上界**。

**精度结论（实话）：**

- **KV / 1k tokens**：用上面 **10.3 MiB/1k** 做容量规划，误差主要来自 **fp8 KV + block_size=3200 对齐**，量级可信。  
- **激活 / 1k tokens**：方案 1 **没有** vLLM 内置真值；在满卡稳态下会 **系统性低估**（激活在 allocator 池里周转，不体现为 `nvidia-smi` 抬升）。要数字就去 **有 headroom 的标定** 或 **一次性埋点/Nsight**。

Grafana 上用现有指标只能画 **相关曲线**（`rate(iteration_tokens_sum)` 与 `FB_USED`），在未满卡时看是否同向；**不要**在满卡时把斜率当激活。

## 建议顺序

1. **方案 A** 打一轮负载 → 得到「tokens vs FB 峰值」曲线，确认 OOM 前 step 级尖峰。
2. 若需要 **allocator 意义的激活** → **方案 B** 小 patch + 短窗口日志。
3. 调参验证（降 `max-num-batched-tokens` / active seqs）后重复 A。

## 相关文件

- `services/qwen38-vllm-pd/observe-prefill-activation.py`
- `services/qwen38-vllm-pd/run-qwen38-1p1d.sh` — P 的 batched/active/KV 参数
- `grafana/qwen38-1p1d.json` — DCGM FB Used/Free 面板