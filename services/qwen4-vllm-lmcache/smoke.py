#!/usr/bin/env python3
"""Smoke test for the Qwen4 x4 + LMCache stack. Stdlib only; run on the host.

    python3 smoke.py                 # API checks through the LB, then the shared-cache check
    python3 smoke.py api | cache

The shared-cache check sends one long unique document to instance A, then asks instance B
about the same document. B has never seen it, so a fast and correct answer there can only
come from KV that A stored in LMCache.
"""
import base64
import json
import os
import random
import struct
import sys
import time
import urllib.request
import zlib

LB = os.environ.get("LB_URL", "http://127.0.0.1:8500")
BACKENDS = os.environ.get(
    "BACKEND_URLS",
    "http://127.0.0.1:8511,http://127.0.0.1:8512,http://127.0.0.1:8513,http://127.0.0.1:8514",
).split(",")
MODEL = os.environ.get("MODEL", "Qwen/Qwen3.6-35B-A3B-FP8")
ALIAS = os.environ.get("MODEL_ALIAS", "Qwen/Qwen4-35B-A3B-FP8")
FAILED = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")
    if not ok:
        FAILED.append(name)


def post(base, body, timeout=300):
    req = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read())
        return out, time.time() - t0, r.headers.get("X-Qwen4-Upstream")


def stream(base, body, timeout=300):
    """Returns (text, reasoning, ttft_seconds, total_seconds, usage)."""
    body = dict(body, stream=True, stream_options={"include_usage": True})
    req = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    ttft = None
    text, reasoning, usage = [], [], None
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data:") or line == "data: [DONE]":
                continue
            ev = json.loads(line[5:])
            if ev.get("usage"):
                usage = ev["usage"]
            for ch in ev.get("choices", []):
                d = ch.get("delta", {})
                piece = d.get("content") or ""
                think = d.get("reasoning_content") or d.get("reasoning") or ""
                if (piece or think) and ttft is None:
                    ttft = time.time() - t0
                text.append(piece)
                reasoning.append(think)
    return "".join(text), "".join(reasoning), ttft, time.time() - t0, usage


def metric(base, name):
    with urllib.request.urlopen(base + "/metrics", timeout=10) as r:
        for line in r.read().decode().splitlines():
            if line.startswith(name + "{") or line.startswith(name + " "):
                return float(line.rsplit(" ", 1)[1])
    return 0.0


def png(width=96, height=96):
    """Left half red, right half blue."""
    row = b"\x00" + b"\xff\x00\x00" * (width // 2) + b"\x00\x00\xff" * (width - width // 2)
    raw = row * height

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def api_checks():
    with urllib.request.urlopen(LB + "/v1/models", timeout=10) as r:
        ids = [m["id"] for m in json.loads(r.read())["data"]]
    check("models list keeps the old name", MODEL in ids, str(ids))

    out, dt, up = post(LB, {"model": MODEL, "messages": [{"role": "user", "content": "1+1等于几？只回答数字。"}], "max_tokens": 64, "temperature": 0})
    msg = out["choices"][0]["message"]
    think = msg.get("reasoning_content") or msg.get("reasoning")
    check("chat (non-stream)", "2" in (msg.get("content") or ""), f"content={msg.get('content')!r} model={out.get('model')!r} {dt:.2f}s via {up}")
    check("thinking is off by default", not think, f"reasoning={think!r}")

    out, dt, up = post(LB, {"model": ALIAS, "messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 16, "temperature": 0})
    check("alias model name", bool(out["choices"][0]["message"].get("content")), f"model={out.get('model')!r}")

    text, think, ttft, total, usage = stream(LB, {"model": MODEL, "messages": [{"role": "user", "content": "用一句话介绍杭州。"}], "max_tokens": 80, "temperature": 0})
    check("chat (stream)", bool(text) and ttft is not None, f"ttft={ttft:.2f}s total={total:.2f}s usage={usage} text={text[:40]!r}")

    out, dt, up = post(LB, {
        "model": MODEL,
        "messages": [{"role": "user", "content": "杭州现在天气怎么样？"}],
        "tools": [{"type": "function", "function": {"name": "get_weather", "description": "查询城市天气", "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}],
        "max_tokens": 200, "temperature": 0,
    })
    calls = out["choices"][0]["message"].get("tool_calls") or []
    check("tool call", bool(calls) and calls[0]["function"]["name"] == "get_weather", f"{[c['function'] for c in calls]}")

    b64 = base64.b64encode(png()).decode()
    out, dt, up = post(LB, {
        "model": MODEL,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            {"type": "text", "text": "图片左半边和右半边分别是什么颜色？"},
        ]}],
        "max_tokens": 64, "temperature": 0,
    })
    ans = out["choices"][0]["message"].get("content") or ""
    check("image input", "红" in ans and "蓝" in ans, f"{ans!r} {dt:.2f}s")

    out, dt, up = post(LB, {"model": MODEL, "messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 16, "temperature": 0, "priority": 10})
    check("body priority accepted", bool(out["choices"][0]["message"].get("content")), f"{dt:.2f}s")

    out, dt, up = post(LB, {"model": MODEL, "messages": [{"role": "user", "content": "17*23等于多少？"}], "max_tokens": 600, "temperature": 0, "chat_template_kwargs": {"enable_thinking": True}})
    msg = out["choices"][0]["message"]
    think = msg.get("reasoning_content") or msg.get("reasoning")
    check("thinking can still be turned on per request", bool(think) and "391" in (msg.get("content") or ""), f"reasoning_chars={len(think or '')} content={msg.get('content')!r}")


def cache_check():
    if len(BACKENDS) < 2:
        print("need two backends for the shared-cache check")
        return
    a, b = BACKENDS[0], BACKENDS[1]
    nonce = random.randrange(10**9)
    rnd = random.Random(nonce)
    values = {i: rnd.randrange(100000, 999999) for i in range(900)}
    doc = f"档案批次 {nonce}\n" + "\n".join(f"记录 {i}：设备 alpha-{i} 的校验码是 {v}。" for i, v in values.items())
    pick1, pick2, pick3 = 137, 642, 418

    def ask(base, idx):
        return stream(base, {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": "你是档案查询助手，只回答校验码数字。\n" + doc},
                {"role": "user", "content": f"设备 alpha-{idx} 的校验码是多少？"},
            ],
            "max_tokens": 24, "temperature": 0,
        })

    hit_b0 = metric(b, "vllm:external_prefix_cache_hits_total")
    text, _, ttft_cold, _, usage = ask(a, pick1)
    check("cold request on A is correct", str(values[pick1]) in text, f"prompt_tokens={usage and usage.get('prompt_tokens')} ttft={ttft_cold:.2f}s answer={text!r}")
    time.sleep(3)

    text, _, ttft_shared, _, usage = ask(b, pick2)
    hit_b1 = metric(b, "vllm:external_prefix_cache_hits_total")
    check("B answers correctly from KV that A stored", str(values[pick2]) in text, f"ttft={ttft_shared:.2f}s answer={text!r}")
    check("B loaded the prefix from LMCache", hit_b1 - hit_b0 > 0, f"external_prefix_cache_hits +{hit_b1 - hit_b0:.0f} tokens")

    text, _, ttft_local, _, usage = ask(b, pick3)
    check("B local prefix hit is correct", str(values[pick3]) in text, f"ttft={ttft_local:.2f}s answer={text!r}")
    print(f"TTFT cold on A {ttft_cold:.2f}s | on B via LMCache {ttft_shared:.2f}s | on B local hit {ttft_local:.2f}s")


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    if what in ("all", "api"):
        api_checks()
    if what in ("all", "cache"):
        cache_check()
    print("FAILED: " + ", ".join(FAILED) if FAILED else "ALL PASS")
    sys.exit(1 if FAILED else 0)
