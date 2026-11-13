#!/usr/bin/env python3
"""Speculative-decoding benchmark (plan.md Phase 8): same workloads against one engine config.

Run once per config (baseline / MTP / DFlash) against a test engine, then compare.
  python3 bench/spec.py --url http://127.0.0.1:8001 --label baseline --out /tmp/spec-baseline.json

Workloads (temperature 0 so outputs can be compared across configs):
  code   write a Python module (drafting should help most)
  prose  open-ended essay (drafting helps least)
  long   ~25k-token log prompt, then a code answer, 1 stream only (the gateway runs long prompts one at a time;
         the plan warns MTP can be slower here)
code and prose at 1 and 4 concurrent streams. Reports decode tok/s per stream (after first token),
aggregate tok/s, TTFT, and keeps the outputs.
"""
import argparse, json, random, threading, time, urllib.request

M = "mlx-community/Qwen3.6-35B-A3B-4bit"
MODEL = M  # set by --model
CODE = ("Write a complete Python module implementing an LRU cache class with get, put, delete, "
        "resize and a thread-safe wrapper, with type hints, docstrings and pytest tests. Code only.")
PROSE = "Write a reflective essay about how lighthouses changed coastal towns. No headings."
LOG_LINES = ["GET /api/orders 200 12ms", "POST /api/login 401 3ms", "GET /static/app.js 304 1ms",
             "worker-3 retry job 8812 after timeout", "db pool exhausted, waiting 50ms",
             "GET /api/orders/77 500 230ms KeyError: 'sku'"]


def long_prompt(seed):
    r = random.Random(seed)
    lines = "\n".join(f"2026-11-13T04:{r.randint(0,59):02d}:{r.randint(0,59):02d} {r.choice(LOG_LINES)}"
                      for _ in range(1500))
    return (lines + "\n\nWrite a Python function that parses lines in this format and returns, per "
            "endpoint, the count of each status code and the p95 latency. Code only.")


def run_one(url, prompt, tokens, out):
    body = {"model": MODEL, "stream": True, "max_tokens": tokens, "temperature": 0,
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(url + "/v1/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    t0 = time.monotonic(); first = None; n = 0; text = []
    with urllib.request.urlopen(req, timeout=1800) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data:") or "[DONE]" in line:
                continue
            d = json.loads(line[5:])
            if not d.get("choices"):
                continue
            c = d["choices"][0].get("delta", {}).get("content")
            if c:
                n += 1; text.append(c)
                first = first or time.monotonic() - t0
    end = time.monotonic() - t0
    out.append(dict(ttft=first, total=end, chunks=n, decode_tps=(n - 1) / (end - first) if first and n > 1 else 0,
                    text="".join(text)))


def level(url, prompts, tokens):
    out = []; th = [threading.Thread(target=run_one, args=(url, p, tokens, out)) for p in prompts]
    t0 = time.monotonic()
    for t in th: t.start()
    for t in th: t.join()
    wall = time.monotonic() - t0
    return dict(streams=len(prompts), wall=wall, agg_tps=sum(o["chunks"] for o in out) / wall,
                decode_tps=sum(o["decode_tps"] for o in out) / len(out),
                ttft=sum(o["ttft"] or 0 for o in out) / len(out), outputs=[o["text"] for o in out])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8001")
    ap.add_argument("--label", required=True)
    ap.add_argument("--tokens", type=int, default=500)
    ap.add_argument("--out")
    ap.add_argument("--model", default=M, help="model the test engine serves (the engine loads any name it is sent)")
    a = ap.parse_args()
    global MODEL
    MODEL = a.model
    # warm-up (first request compiles kernels)
    level(a.url, ["Say OK."], 8)
    res = {"label": a.label, "runs": {}}
    for name in ("code", "prose", "long"):
        for n in ((1,) if name == "long" else (1, 4)):
            # distinct prompts per stream (tag / seed) so no stream reuses another's prefix
            if name == "long":
                prompts = [long_prompt(1000 + i) for i in range(n)]
            else:
                base = CODE if name == "code" else PROSE
                prompts = [f"[{i}] {base}" for i in range(n)]
            r = level(a.url, prompts, a.tokens)
            res["runs"][f"{name}x{n}"] = r
            print(f"{a.label:9} {name:5} x{n}: decode {r['decode_tps']:5.1f} tok/s/stream, "
                  f"agg {r['agg_tps']:6.1f} tok/s, ttft {r['ttft']:5.1f}s, wall {r['wall']:5.1f}s", flush=True)
    if a.out:
        json.dump(res, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    main()
