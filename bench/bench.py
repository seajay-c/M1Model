#!/usr/bin/env python3
"""Concurrency benchmark for an OpenAI-compatible engine (plan.md Phases 3-4).

Usage:
  python3 bench/bench.py [--levels 1,2,4,8,12] [--prompt-tokens 4000] [--tokens 400]
  python3 bench/bench.py --long 32000 --levels 4     # N short streams + one long prompt

Stdlib only. Each level fires N simultaneous streaming requests and reports aggregate
tok/s, mean per-stream decode tok/s, TTFT, and the lowest memory-free % and highest swap
seen while the level ran. Every prompt starts with a random tag so the prefix cache can't
reuse another request's work. Output tokens are counted as streamed chunks.
"""
import argparse, json, random, re, subprocess, threading, time, urllib.request

WORDS = ("the quarterly report shows revenue growth across regions while costs for vendors "
         "network hardware licensing and support contracts rose slightly invoices were paid "
         "late in march customers asked about outages backups email migration and pricing").split()
TASK = "\n\nSummarize the notes above in detail, then list every action item you can find."


def filler(n_words, seed):
    r = random.Random(seed)
    return " ".join(r.choice(WORDS) for _ in range(n_words))


def post(url, body, stream):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=1800)


def calibrate(url, model):
    """Words-per-token ratio for the filler text, via the usage field."""
    body = {"model": model, "max_tokens": 1,
            "messages": [{"role": "user", "content": filler(2000, 0)}]}
    pt = json.load(post(url, body, False))["usage"]["prompt_tokens"]
    return 2000 / pt


def make_prompt(tokens, wpt, seed):
    tag = f"[job {seed}-{random.random():.9f}]\n"
    return tag + filler(max(1, int(tokens * wpt)), seed) + TASK


def one(url, model, max_tokens, prompt, out, i):
    body = {"model": model, "stream": True, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    t0 = time.time(); first = None; n = 0
    try:
        for line in post(url, body, True):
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
        out[i] = dict(n=n, ttft=first - t0, decode=(n - 1) / (end - first) if n > 1 else 0,
                      end=end, total=end - t0)
    except Exception as e:  # report, don't crash the run
        out[i] = dict(error=repr(e))


class MemWatch(threading.Thread):
    """Samples memory-free % and swap used once a second."""
    def __init__(self):
        super().__init__(daemon=True); self.stop = threading.Event()
        self.free_min = 100; self.swap_max = 0.0
    def run(self):
        while not self.stop.is_set():
            try:
                mp = subprocess.run(["memory_pressure"], capture_output=True, text=True).stdout
                self.free_min = min(self.free_min, int(re.search(r"percentage: (\d+)%", mp).group(1)))
                sw = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True).stdout
                self.swap_max = max(self.swap_max, float(re.search(r"used = ([\d.]+)M", sw).group(1)))
            except Exception:
                pass
            self.stop.wait(1)


def level(a, wpt, c):
    jobs = [(a.tokens, make_prompt(a.prompt_tokens, wpt, i)) for i in range(c)]
    if a.long:
        jobs.append((a.tokens, make_prompt(a.long, wpt, 999)))
    out = [None] * len(jobs)
    ts = [threading.Thread(target=one, args=(a.url, a.model, mt, p, out, i))
          for i, (mt, p) in enumerate(jobs)]
    mw = MemWatch(); mw.start()
    t0 = time.time()
    for t in ts: t.start()
    for t in ts: t.join()
    mw.stop.set(); mw.join()
    short = out[:c]
    errs = [r["error"] for r in out if "error" in r]
    good = [r for r in short if "error" not in r]
    wall = max(r["end"] for r in good) - t0 if good else 0
    mean = lambda k: sum(r[k] for r in good) / max(len(good), 1)
    res = dict(c=c, errors=len(errs), err=errs[:1], wall=wall,
               agg=sum(r["n"] for r in good) / wall if wall else 0,
               per=mean("decode"), ttft=mean("ttft"),
               ttft_max=max((r["ttft"] for r in good), default=0),
               free_min=mw.free_min, swap_max=mw.swap_max)
    if a.long and "error" not in out[-1]:
        res["long"] = out[-1]
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000/v1/chat/completions")
    ap.add_argument("--model", default="mlx-community/Qwen3.6-35B-A3B-4bit")
    ap.add_argument("--levels", default="1,2,4,8,12")
    ap.add_argument("--prompt-tokens", type=int, default=4000)
    ap.add_argument("--tokens", type=int, default=400, help="max output tokens per request")
    ap.add_argument("--long", type=int, default=0, help="add one extra request with this many prompt tokens")
    a = ap.parse_args()
    wpt = calibrate(a.url, a.model)
    print(f"<!-- prompt ~{a.prompt_tokens} tok, output <= {a.tokens} tok, long={a.long}, "
          f"{wpt:.2f} words/token -->")
    print("| streams | aggregate tok/s | per-stream tok/s | TTFT mean | TTFT max | wall | mem free min | swap max | errors |")
    print("|---|---|---|---|---|---|---|---|---|")
    for c in map(int, a.levels.split(",")):
        r = level(a, wpt, c)
        e = f"{r['errors']}{' ' + r['err'][0][:60] if r['err'] else ''}"
        print(f"| {c} | {r['agg']:.1f} | {r['per']:.1f} | {r['ttft']:.2f} s | {r['ttft_max']:.2f} s "
              f"| {r['wall']:.1f} s | {r['free_min']}% | {r['swap_max']:.0f} MB | {e} |", flush=True)
        if "long" in r:
            L = r["long"]
            print(f"<!-- long request: TTFT {L['ttft']:.1f} s, decode {L['decode']:.1f} tok/s, "
                  f"total {L['total']:.1f} s -->", flush=True)


if __name__ == "__main__":
    main()
