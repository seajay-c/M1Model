#!/usr/bin/env python3
"""Concurrency benchmark for an OpenAI-compatible engine (plan.md Phases 3-4).

Usage: python3 bench/bench.py [--url URL] [--model M] [--levels 1,2,4,8] [--tokens 400]
Stdlib only. Each level fires N simultaneous streaming requests and reports
aggregate tok/s, mean per-stream decode tok/s and mean/max time to first token.
Tokens are counted as streamed chunks (one token per chunk on vLLM/mlx-lm).
"""
import argparse, json, threading, time, urllib.request

PROMPTS = [
    "Write a long story about a lighthouse keeper.",
    "Explain in detail how a hash map works, with examples in Python.",
    "Describe the history of the printing press at length.",
    "Write a detailed guide to brewing coffee with a pour-over.",
]


def one(url, model, tokens, prompt, out, i):
    body = {"model": model, "stream": True, "max_tokens": tokens,
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time(); first = None; n = 0
    try:
        for line in urllib.request.urlopen(req, timeout=600):
            line = line.decode().strip()
            if not line.startswith("data:") or line.endswith("[DONE]"):
                continue
            d = json.loads(line[5:])
            if not d.get("choices"):
                continue
            delta = d["choices"][0].get("delta", {})
            if any(delta.get(k) for k in ("content", "reasoning_content", "reasoning")):
                n += 1
                first = first or time.time()
        end = time.time()
        out[i] = dict(n=n, ttft=first - t0, decode=(n - 1) / (end - first) if n > 1 else 0, end=end)
    except Exception as e:  # report, don't crash the run
        out[i] = dict(error=repr(e))


def level(url, model, tokens, c):
    out = [None] * c
    ts = [threading.Thread(target=one, args=(url, model, tokens, PROMPTS[i % len(PROMPTS)], out, i)) for i in range(c)]
    t0 = time.time()
    for t in ts: t.start()
    for t in ts: t.join()
    errs = [r["error"] for r in out if "error" in r]
    good = [r for r in out if "error" not in r]
    wall = max(r["end"] for r in good) - t0 if good else 0
    total = sum(r["n"] for r in good)
    return dict(c=c, errors=len(errs), agg=total / wall if wall else 0,
                per=sum(r["decode"] for r in good) / max(len(good), 1),
                ttft=sum(r["ttft"] for r in good) / max(len(good), 1),
                ttft_max=max((r["ttft"] for r in good), default=0), wall=wall, err=errs[:1])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000/v1/chat/completions")
    ap.add_argument("--model", default="mlx-community/Qwen3.6-35B-A3B-4bit")
    ap.add_argument("--levels", default="1,2,4,8")
    ap.add_argument("--tokens", type=int, default=400)
    a = ap.parse_args()
    level(a.url, a.model, 20, 1)  # warm-up
    print("| streams | aggregate tok/s | per-stream tok/s | TTFT mean | TTFT max | wall | errors |")
    print("|---|---|---|---|---|---|---|")
    for c in map(int, a.levels.split(",")):
        r = level(a.url, a.model, a.tokens, c)
        print(f"| {c} | {r['agg']:.1f} | {r['per']:.1f} | {r['ttft']:.2f} s | {r['ttft_max']:.2f} s | {r['wall']:.1f} s | {r['errors']}{' ' + r['err'][0] if r['err'] else ''} |", flush=True)


if __name__ == "__main__":
    main()
