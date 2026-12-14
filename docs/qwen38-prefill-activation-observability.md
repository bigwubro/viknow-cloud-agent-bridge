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

## 方案 B：进程内精确（要重启 P）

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

## 建议顺序

1. **方案 A** 打一轮负载 → 得到「tokens vs FB 峰值」曲线，确认 OOM 前 step 级尖峰。
2. 若需要 **allocator 意义的激活** → **方案 B** 小 patch + 短窗口日志。
3. 调参验证（降 `max-num-batched-tokens` / active seqs）后重复 A。

## 相关文件

- `services/qwen38-vllm-pd/observe-prefill-activation.py`
- `services/qwen38-vllm-pd/run-qwen38-1p1d.sh` — P 的 batched/active/KV 参数
- `grafana/qwen38-1p1d.json` — DCGM FB Used/Free 面板