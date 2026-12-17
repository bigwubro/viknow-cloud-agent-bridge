#!/usr/bin/env python3
"""Load test for the Qwen4 x4 stack through the LB (needs aiohttp).

Three request classes run together, shaped after what :8500 saw in production:
  index  unique 0.3k-2k token prompts, body priority 10 (background indexing), closed loop
  image  the same, with one generated PNG attached (a share of the index workers' requests)
  chat   multi-turn sessions over a long document, body priority 0 (interactive)

Each stage fixes the number of index workers and chat sessions. For every stage the script
reports client-side TTFT / end-to-end latency, throughput, errors, which backend the LB picked,
and what each instance's scheduler saw (running / waiting, preemptions, cache hits).

  python3 loadtest.py --out /tmp/qwen4-load
  python3 loadtest.py --stages chat-only:0:6:60,c64:64:6:120
"""
import argparse
import asyncio
import base64
import json
import math
import random
import re
import struct
import time
import zlib
from collections import Counter, defaultdict

import aiohttp

WORDS = (
    "合同 条款 甲方 乙方 交付 验收 付款 违约 责任 期限 项目 预算 采购 供应商 发票 审批 流程 风险 "
    "数据 接口 模型 部署 监控 告警 容量 延迟 吞吐 缓存 调度 队列 节点 集群 版本 回滚 灰度 日志 "
    "知识库 文档 章节 段落 摘要 实体 关系 索引 检索 向量 召回 排序 问答 会话 用户 权限 审计 备份"
).split()
COUNTERS = (
    "vllm:prompt_tokens_total",
    "vllm:generation_tokens_total",
    "vllm:request_success_total",
    "vllm:prefix_cache_queries_total",
    "vllm:prefix_cache_hits_total",
    "vllm:external_prefix_cache_queries_total",
    "vllm:external_prefix_cache_hits_total",
    "vllm:num_preemptions_total",
)
GAUGES = ("vllm:num_requests_running", "vllm:num_requests_waiting")
METRIC_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{[^}]*\})? ([0-9.eE+-]+)$", re.M)


def record(rng, i):
    code = "%08X" % rng.getrandbits(32)
    words = "".join(rng.choice(WORDS) for _ in range(rng.randint(8, 16)))
    return f"第{i}条 编号 {code} 金额 {rng.randint(1000, 999999)} 元：{words}。"


def document(rng, chars):
    out, n, i = [], 0, 1
    while n < chars:
        line = record(rng, i)
        out.append(line)
        n += len(line) + 1
        i += 1
    return "\n".join(out), i - 1


def png(rng, size=192):
    """A small RGB PNG of random colour blocks, different for every call."""
    cells = [[bytes(rng.randrange(256) for _ in range(3)) for _ in range(6)] for _ in range(6)]
    step = size // 6
    rows = b"".join(b"\x00" + b"".join(cells[y // step][x // step] for x in range(size)) for y in range(size))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows, 6))
        + chunk(b"IEND", b"")
    )


def pct(values, q):
    if not values:
        return float("nan")
    s = sorted(values)
    return s[min(len(s) - 1, max(0, math.ceil(q * len(s)) - 1))]


class Run:
    def __init__(self, args):
        self.args = args
        self.rng = random.Random(args.seed)
        self.results = []
        self.samples = []
        self.stage = None
        self.chars_per_token = 1.0
        self.session = None

    async def chat(self, kind, messages, max_tokens, priority, extra=None):
        body = {
            "model": self.args.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.7,
            "stream": True,
            "stream_options": {"include_usage": True},
            "priority": priority,
        }
        rec = {"stage": self.stage, "kind": kind, "t0": time.time(), "status": None, "error": None,
               "ttft": None, "e2e": None, "prompt_tokens": 0, "completion_tokens": 0, "upstream": None}
        rec.update(extra or {})
        start = time.perf_counter()
        text, done = [], False
        try:
            async with self.session.post(self.args.url + "/v1/chat/completions", json=body) as resp:
                rec["status"] = resp.status
                rec["upstream"] = resp.headers.get("X-Qwen4-Upstream")
                if resp.status != 200:
                    rec["error"] = (await resp.text())[:300]
                else:
                    async for raw in resp.content:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            done = True
                            break
                        obj = json.loads(data)
                        if obj.get("usage"):
                            rec["prompt_tokens"] = obj["usage"].get("prompt_tokens", 0)
                            rec["completion_tokens"] = obj["usage"].get("completion_tokens", 0)
                        for choice in obj.get("choices") or []:
                            delta = choice.get("delta") or {}
                            piece = delta.get("content") or delta.get("reasoning_content") or ""
                            if piece:
                                if rec["ttft"] is None:
                                    rec["ttft"] = time.perf_counter() - start
                                text.append(piece)
                    if not done:
                        rec["error"] = "stream ended without [DONE]"
        except Exception as exc:  # noqa: BLE001 - every failure is a data point here
            rec["error"] = f"{type(exc).__name__}: {exc}"[:300]
        rec["e2e"] = time.perf_counter() - start
        self.results.append(rec)
        return rec, "".join(text)

    async def calibrate(self):
        doc, _ = document(self.rng, 6000)
        rec, _ = await self.chat("calibrate", [{"role": "user", "content": doc}], 1, 0)
        if rec["error"] or not rec["prompt_tokens"]:
            raise SystemExit(f"calibration request failed: {rec}")
        self.chars_per_token = len(doc) / rec["prompt_tokens"]
        print(f"calibration: {self.chars_per_token:.2f} chars per token", flush=True)

    def index_request(self, rng):
        # Production prompt length: p50 about 1.0k tokens, p95 1.9k, p99 2.0k.
        tokens = min(2050, max(300, rng.lognormvariate(math.log(1000), 0.45)))
        doc, _ = document(rng, int(tokens * self.chars_per_token))
        # Production generation length: p50 about 195 tokens, p95 790.
        max_tokens = int(min(1200, max(16, rng.lognormvariate(math.log(195), 0.85))))
        ask = "请抽取上面每条记录的编号、金额和关键词，逐条写出详细分析，再给出整体总结，写得越完整越好。"
        return doc + "\n\n" + ask, max_tokens

    async def index_worker(self, wid, until):
        rng = random.Random(self.rng.getrandbits(64))
        while time.time() < until:
            prompt, max_tokens = self.index_request(rng)
            if rng.random() < self.args.image_share:
                url = "data:image/png;base64," + base64.b64encode(png(rng)).decode()
                content = [{"type": "image_url", "image_url": {"url": url}},
                           {"type": "text", "text": "先描述这张图片里的色块，再处理下面的记录。\n" + prompt}]
                await self.chat("image", [{"role": "user", "content": content}], max_tokens, 10)
            else:
                await self.chat("index", [{"role": "user", "content": prompt}], max_tokens, 10)

    async def chat_worker(self, wid, until):
        rng = random.Random(self.rng.getrandbits(64))
        while time.time() < until:
            doc_tokens = rng.choices([6000, 12000, 24000, 48000], weights=[4, 3, 2, 1])[0]
            doc, n = document(rng, int(doc_tokens * self.chars_per_token))
            messages = [{"role": "system", "content": "你是文档问答助手，只根据下面的文档回答。\n\n" + doc}]
            seen = set()
            for turn in range(1, self.args.turns + 1):
                if time.time() >= until:
                    break
                k = rng.randint(1, n)
                messages.append({"role": "user", "content": f"第{k}条记录的编号和金额分别是多少？再用两句话概括这条记录。"})
                rec, answer = await self.chat("chat", messages, 160, 0,
                                              {"turn": turn, "doc_tokens": doc_tokens, "seen": sorted(seen)})
                if rec["error"]:
                    break
                seen.add(rec["upstream"])
                messages.append({"role": "assistant", "content": answer})
                await asyncio.sleep(rng.uniform(0.5, 2.0))

    async def scrape(self):
        out = {}
        for backend in self.args.backends:
            try:
                async with self.session.get(backend + "/metrics", timeout=aiohttp.ClientTimeout(total=3)) as resp:
                    text = await resp.text()
            except Exception:  # noqa: BLE001 - a missed scrape must not stop the test
                continue
            vals = defaultdict(float)
            for name, value in METRIC_RE.findall(text):
                if name in COUNTERS or name in GAUGES:
                    vals[name] += float(value)
            out[backend] = dict(vals)
        return out

    async def sampler(self):
        while True:
            snap = await self.scrape()
            self.samples.append({"stage": self.stage, "t": time.time(), "backends": {
                b: {"running": v.get(GAUGES[0], 0.0), "waiting": v.get(GAUGES[1], 0.0)} for b, v in snap.items()}})
            await asyncio.sleep(1.0)

    def report(self, name, seconds, before, after):
        recs = [r for r in self.results if r["stage"] == name]
        lines = [f"== stage {name}: {len(recs)} requests in {seconds:.0f}s"]
        errors = [r for r in recs if r["error"]]
        lines.append(f"errors: {len(errors)}  " + (json.dumps(Counter(str(r["status"]) + " " + str(r["error"])[:80] for r in errors).most_common(5), ensure_ascii=False) if errors else ""))
        ok = [r for r in recs if not r["error"]]
        lines.append(f"client throughput: {len(ok) / seconds:.2f} req/s, prompt {sum(r['prompt_tokens'] for r in ok) / seconds:.0f} tok/s, "
                     f"generation {sum(r['completion_tokens'] for r in ok) / seconds:.0f} tok/s")
        lines.append(f"{'class':<22}{'n':>6}{'prompt':>8}{'gen':>6}{'ttft p50':>10}{'p95':>8}{'p99':>8}{'max':>8}{'e2e p50':>9}{'p95':>8}{'p99':>8}")

        def row(label, rs):
            if not rs:
                return
            t = [r["ttft"] for r in rs if r["ttft"] is not None]
            e = [r["e2e"] for r in rs]
            lines.append(f"{label:<22}{len(rs):>6}{sum(r['prompt_tokens'] for r in rs) / len(rs):>8.0f}"
                         f"{sum(r['completion_tokens'] for r in rs) / len(rs):>6.0f}"
                         f"{pct(t, .5):>10.3f}{pct(t, .95):>8.3f}{pct(t, .99):>8.3f}{max(t, default=float('nan')):>8.3f}"
                         f"{pct(e, .5):>9.2f}{pct(e, .95):>8.2f}{pct(e, .99):>8.2f}")

        row("index (priority 10)", [r for r in ok if r["kind"] == "index"])
        row("image (priority 10)", [r for r in ok if r["kind"] == "image"])
        chat = [r for r in ok if r["kind"] == "chat"]
        row("chat (priority 0)", chat)
        row("  turn 1, cold", [r for r in chat if r["turn"] == 1])
        row("  later, same backend", [r for r in chat if r["turn"] > 1 and r["upstream"] in r["seen"]])
        row("  later, new backend", [r for r in chat if r["turn"] > 1 and r["upstream"] not in r["seen"]])
        lines.append("LB picks: " + json.dumps(dict(sorted(Counter(r["upstream"] for r in recs).items(), key=lambda kv: str(kv[0])))))
        samples = [s for s in self.samples if s["stage"] == name]
        for backend in self.args.backends:
            run = [s["backends"][backend]["running"] for s in samples if backend in s["backends"]]
            wait = [s["backends"][backend]["waiting"] for s in samples if backend in s["backends"]]
            delta = {c: after.get(backend, {}).get(c, 0.0) - before.get(backend, {}).get(c, 0.0) for c in COUNTERS}
            local = delta[COUNTERS[4]] / delta[COUNTERS[3]] if delta[COUNTERS[3]] else 0.0
            lines.append(
                f"{backend.rsplit(':', 1)[-1]}: running avg {sum(run) / max(1, len(run)):.1f} max {max(run, default=0):.0f} | "
                f"waiting avg {sum(wait) / max(1, len(wait)):.1f} max {max(wait, default=0):.0f} | "
                f"success {delta[COUNTERS[2]]:.0f} | prompt {delta[COUNTERS[0]] / seconds:.0f} tok/s gen {delta[COUNTERS[1]] / seconds:.0f} tok/s | "
                f"local prefix hit {local:.1%} | lmcache hit tokens {delta[COUNTERS[6]]:.0f} | preemptions {delta[COUNTERS[7]]:.0f}")
        text = "\n".join(lines)
        print(text, flush=True)
        return text

    async def main(self):
        timeout = aiohttp.ClientTimeout(total=self.args.timeout, sock_connect=10)
        connector = aiohttp.TCPConnector(limit=0)
        reports = []
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as self.session:
            self.stage = "calibrate"
            await self.calibrate()
            sampler = asyncio.create_task(self.sampler())
            for spec in self.args.stages.split(","):
                name, index_n, chat_n, seconds = spec.split(":")
                self.stage = name
                before = await self.scrape()
                start = time.time()
                until = start + float(seconds)
                print(f"-- {name}: {index_n} index workers, {chat_n} chat sessions, {seconds}s", flush=True)
                tasks = [asyncio.create_task(self.index_worker(i, until)) for i in range(int(index_n))]
                tasks += [asyncio.create_task(self.chat_worker(i, until)) for i in range(int(chat_n))]
                await asyncio.gather(*tasks)
                elapsed = time.time() - start
                after = await self.scrape()
                reports.append(self.report(name, elapsed, before, after))
            sampler.cancel()
        if self.args.out:
            with open(self.args.out + ".requests.jsonl", "w") as f:
                for r in self.results:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            with open(self.args.out + ".samples.jsonl", "w") as f:
                for s in self.samples:
                    f.write(json.dumps(s) + "\n")
            with open(self.args.out + ".summary.txt", "w") as f:
                f.write("\n\n".join(reports) + "\n")
        return 1 if any(r["error"] for r in self.results) else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8500")
    ap.add_argument("--backends", default="http://127.0.0.1:8511,http://127.0.0.1:8512,http://127.0.0.1:8513,http://127.0.0.1:8514",
                    type=lambda s: s.split(","))
    ap.add_argument("--model", default="Qwen/Qwen3.6-35B-A3B-FP8")
    ap.add_argument("--stages", default="chat-only:0:6:60,c16:16:6:100,c32:32:6:100,c48:48:6:100,c64:64:6:100,c96:96:6:100,c128:128:6:100",
                    help="comma separated name:index_workers:chat_sessions:seconds")
    ap.add_argument("--turns", type=int, default=4)
    ap.add_argument("--image-share", type=float, default=0.05)
    ap.add_argument("--timeout", type=float, default=900)
    ap.add_argument("--seed", type=int, default=20261217)
    ap.add_argument("--out", default="")
    raise SystemExit(asyncio.run(Run(ap.parse_args()).main()))
