#!/usr/bin/env python3
"""Fairness load test through the gateway (plan.md Phase 5 exit).

One "heavy" key floods the gateway; a "light" key sends a few requests shortly after.
With per-key caps, the light key should start almost immediately instead of waiting
behind the heavy key's whole backlog. Polls /status to record peak active per key.

Usage: gateway/.venv/bin/python bench/fairness.py [--heavy 10] [--light 3] [--tokens 200]
Keys are read from ~/.config/m1model/gateway.env (first key = heavy, second = light).
"""
import argparse, asyncio, os, re, time

import httpx

M = "mlx-community/Qwen3.6-35B-A3B-4bit"


async def one(c, key, name, i, tokens, t0, out):
    body = {"model": M, "stream": True, "max_tokens": tokens,
            "messages": [{"role": "user", "content": f"[{name}-{i}-{time.time()}] Write a short story about a lighthouse."}]}
    sent = time.monotonic() - t0; first = None; n = 0
    async with c.stream("POST", "/v1/chat/completions", json=body,
                        headers={"Authorization": f"Bearer {key}"}) as r:
        status = r.status_code
        async for line in r.aiter_lines():
            if line.startswith("data:") and "[DONE]" not in line:
                n += 1
                first = first or time.monotonic() - t0
    out.append(dict(name=name, i=i, status=status, sent=sent, first=first,
                    done=time.monotonic() - t0, chunks=n))


async def watch(c, key, peaks, stop):
    while not stop.is_set():
        try:
            s = (await c.get("/status", headers={"Authorization": f"Bearer {key}"})).json()
            for k, v in s["active_by_key"].items():
                peaks[k] = max(peaks.get(k, 0), v)
            peaks["_waiting"] = max(peaks.get("_waiting", 0), s["waiting"])
            peaks["_active"] = max(peaks.get("_active", 0), s["active"])
        except Exception:
            pass
        await asyncio.sleep(0.2)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--heavy", type=int, default=10)
    ap.add_argument("--light", type=int, default=3)
    ap.add_argument("--tokens", type=int, default=200)
    a = ap.parse_args()
    env = open(os.path.expanduser("~/.config/m1model/gateway.env")).read()
    pairs = [p.split(":", 1) for p in re.search(r"GATEWAY_KEYS=(\S+)", env).group(1).split(",")]
    (hn, hk), (ln, lk) = pairs[0], pairs[1]
    out, peaks, stop = [], {}, asyncio.Event()
    async with httpx.AsyncClient(base_url=a.url, timeout=1800) as c:
        w = asyncio.create_task(watch(c, hk, peaks, stop))
        t0 = time.monotonic()
        tasks = [asyncio.create_task(one(c, hk, hn, i, a.tokens, t0, out)) for i in range(a.heavy)]
        await asyncio.sleep(1.0)  # heavy backlog is already queued when light arrives
        tasks += [asyncio.create_task(one(c, lk, ln, i, a.tokens, t0, out)) for i in range(a.light)]
        await asyncio.gather(*tasks)
        stop.set(); await w
    print(f"| client | req | status | sent | first token | done |")
    print("|---|---|---|---|---|---|")
    for r in sorted(out, key=lambda r: (r["first"] or 1e9)):
        print(f"| {r['name']} | {r['i']} | {r['status']} | {r['sent']:.1f} s | {r['first']:.1f} s | {r['done']:.1f} s |")
    for name in (hn, ln):
        rs = [r for r in out if r["name"] == name]
        wait = sum(r["first"] - r["sent"] for r in rs) / len(rs)
        print(f"\n{name}: {len(rs)} requests, mean wait to first token {wait:.1f} s, peak active {peaks.get(name, 0)}")
    print(f"peak gateway active {peaks.get('_active')}, peak waiting {peaks.get('_waiting')}")


if __name__ == "__main__":
    asyncio.run(main())
