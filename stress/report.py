#!/usr/bin/env python3
"""Summarise a stress run: client-side results (from vm1) + M1 metrics and server errors.

    python3 stress/report.py ~/stress-runs/<name>          # expects vm1/ (synced) and m1metrics.jsonl there
    python3 stress/report.py ~/stress-runs/<name> --since-h 2   # only the last 2 hours
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import statistics
import time


def load(path):
    if not os.path.exists(path):
        return []
    out = []
    for l in open(path, errors="replace"):
        try:
            out.append(json.loads(l))
        except json.JSONDecodeError:
            pass
    return out


def pct(xs, p):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def fmt_s(x):
    return "-" if x is None else (f"{x/60:.1f}m" if x >= 120 else f"{x:.0f}s")


def bucket(line: str) -> str:
    """Collapse a server log line into an error class."""
    l = re.sub(r"\d+\.\d+\.\d+\.\d+:\d+", "IP", line)
    for pat, name in [
        (r"stream_closed_before_completion", "engine: stream closed before completion (client went away)"),
        (r"Timed out waiting for \d+s for the next generated token", "engine: next-token timeout"),
        (r"\" 500 ", "http 500"), (r"\" 502 ", "http 502"), (r"\" 503 ", "http 503"), (r"\" 504 ", "http 504"),
        (r"\" 4\d\d ", "http 4xx"), (r"ALERT", "health: ALERT/restart"), (r"miss \d", "health: miss"),
        (r"Traceback", "traceback"), (r"memory|Metal|OOM|kIOGPU", "memory/metal"),
    ]:
        if re.search(pat, l, re.I):
            return name
    return re.sub(r"\d+", "N", l)[:90]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--since-h", type=float, default=None)
    a = ap.parse_args()
    d = os.path.expanduser(a.dir)
    res = load(os.path.join(d, "vm1", "results.jsonl"))
    prb = load(os.path.join(d, "vm1", "probes.jsonl"))
    met = load(os.path.join(d, "m1metrics.jsonl"))
    errs = load(os.path.join(d, "m1errors.jsonl"))
    derr = load(os.path.join(d, "vm1", "driver_errors.jsonl"))
    hb = {}
    if os.path.exists(os.path.join(d, "vm1", "heartbeat.json")):
        hb = json.load(open(os.path.join(d, "vm1", "heartbeat.json")))
    cutoff = time.time() - a.since_h * 3600 if a.since_h else 0
    res = [r for r in res if r.get("ts_end", r["ts_start"]) >= cutoff]  # finished in window
    prb = [r for r in prb if r["ts"] >= cutoff]
    met = [r for r in met if r["ts"] >= cutoff]
    errs = [r for r in errs if r["ts"] >= cutoff]
    P = print

    P(f"# Stress report: {os.path.basename(d.rstrip('/'))}")
    P(f"\nGenerated {time.strftime('%Y-%m-%d %H:%M')}; run elapsed {hb.get('elapsed_h', '?')} h"
      + (f"; window: last {a.since_h} h" if a.since_h else ""))
    if hb.get("lanes"):
        P("\n**Lanes now:** " + "; ".join(
            f"{k}: " + (f"{v.get('tier')}/{v.get('kind')} {v.get('project')} for {fmt_s(time.time()-v['started'])}"
                        if v.get("session") and not v.get("idle_since") else
                        f"last {v.get('last_outcome', v.get('paused') and 'paused' or '-')}")
            for k, v in sorted(hb["lanes"].items())))

    # ---- sessions
    P("\n## Claude Code sessions\n")
    if res:
        P("| tier | n | pass | wrong answer | timeout | max turns | error | wall p50 | wall p90 | TTFT p50 | turns p50 |")
        P("|---|---|---|---|---|---|---|---|---|---|---|")
        for tier in sorted({r["tier"] for r in res}):
            rs = [r for r in res if r["tier"] == tier]
            c = collections.Counter(r["outcome"] for r in rs)
            P(f"| {tier} | {len(rs)} | {c['pass']} | {c['wrong_answer']} | {c['timeout']} | {c['max_turns']} | {c['error']} "
              f"| {fmt_s(pct([r['wall_s'] for r in rs], 50))} | {fmt_s(pct([r['wall_s'] for r in rs], 90))} "
              f"| {fmt_s((pct([r.get('ttft_ms') for r in rs], 50) or 0)/1000)} | {pct([r.get('num_turns') for r in rs], 50)} |")
        P("\n**By kind:** " + ", ".join(
            f"{k} {sum(r['outcome']=='pass' for r in rs)}/{len(rs)}"
            for k, rs in sorted(collections.defaultdict(list, {k: [r for r in res if r['kind'] == k]
                                                               for k in {r['kind'] for r in res}}).items())))
        sysc = collections.Counter()
        for r in res:
            sysc.update(r.get("system", {}))
        if sysc:
            P("\n**Client system events (retries etc.):** " + ", ".join(f"{k}×{v}" for k, v in sysc.most_common()))
        te = collections.Counter()
        for r in res:
            for s in r.get("tool_error_samples", []):
                te[re.sub(r"/[\w./-]+", "<path>", s)[:110]] += 1
        P(f"\n**Tool errors:** {sum(r.get('tool_errors', 0) for r in res)} across {sum(1 for r in res if r.get('tool_errors'))} sessions")
        for k, v in te.most_common(8):
            P(f"- {v}× `{k}`")
        bad = [r for r in res if r["outcome"] not in ("pass",)]
        if bad:
            P("\n### Non-passing sessions\n")
            for r in bad[-25:]:
                why = (r.get("assistant_errors") or [None])[0] or r.get("check_detail")
                P(f"- `{r['id']}` {r['tier']}/{r['kind']} {r['project']} `{r['ref']}` → **{r['outcome']}** "
                  f"({fmt_s(r['wall_s'])}, turns {r.get('num_turns')}, api_status {r.get('api_error_status')}, "
                  f"rc {r.get('rc')}): {str(why)[:220]!r}")
                if r.get("system_samples"):
                    P(f"  - system: {json.dumps(r['system_samples'][:2])[:300]}")
                tail = (r.get("stderr_tail") or "").strip().splitlines()
                tail = [t for t in tail if "unrecognized_model" not in t]
                if tail:
                    P(f"  - stderr: `{tail[-1][:200]}`")
    else:
        P("No sessions yet.")

    # ---- probes
    P("\n## Tier-0 API probes\n")
    if prb:
        P("| probe | n | ok | p50 | p90 | max |")
        P("|---|---|---|---|---|---|")
        for name in sorted({r["probe"] for r in prb}):
            rs = [r for r in prb if r["probe"] == name]
            P(f"| {name} | {len(rs)} | {sum(r['ok'] for r in rs)} | {fmt_s(pct([r['total_s'] for r in rs], 50))} "
              f"| {fmt_s(pct([r['total_s'] for r in rs], 90))} | {fmt_s(max(r['total_s'] or 0 for r in rs))} |")
        fails = collections.Counter((r["probe"], r["status"], re.sub(r"\d+", "N", str(r["err"]))[:120])
                                    for r in prb if not r["ok"])
        for (n, s, e), v in fails.most_common(10):
            P(f"- {v}× {n} status={s}: `{e}`")

    # ---- M1
    P("\n## M1 server\n")
    if met:
        sw = [m["swap_used_mb"] for m in met if m.get("swap_used_mb") is not None]
        P(f"- samples {len(met)}; swap max {max(sw) if sw else '-'} MB; "
          f"mem free min {min((m['mem_free_pct'] for m in met if m.get('mem_free_pct') is not None), default='-')}%; "
          f"compressed max {max((m.get('compressed_gb') or 0 for m in met), default=0)} GB")
        P(f"- engine RSS max {max((m.get('engine_rss_gb') or 0 for m in met), default=0)} GB; "
          f"CPU speed limit min {min((m.get('cpu_speed_limit', 100) for m in met), default=100)}%; "
          f"thermal warnings {sum(m.get('thermal_warning', False) for m in met)}")
        pids = [m.get("engine_pid") for m in met]
        restarts = sum(1 for a_, b_ in zip(pids, pids[1:]) if a_ != b_)
        gpids = [m.get("gateway_pid") for m in met]
        P(f"- engine restarts/absences seen: {restarts}; gateway: {sum(1 for a_, b_ in zip(gpids, gpids[1:]) if a_ != b_)}")
        q = [m.get("gw_status", {}) for m in met]
        qs = [json.dumps(x)[:0] or x for x in q if isinstance(x, dict) and "error" not in x]
        if qs:
            P(f"- gateway status sample (latest): `{json.dumps(qs[-1])[:300]}`")
    if errs:
        P(f"\n**Server error lines:** {len(errs)}")
        c = collections.Counter((e["src"], bucket(e["line"])) for e in errs)
        for (s, b), v in c.most_common(15):
            P(f"- {v}× [{s}] {b}")
    if derr:
        P(f"\n**Driver errors:** {len(derr)}; last: `{derr[-1]['tb'].strip().splitlines()[-1][:200]}`")

    # ---- timeline
    if res:
        P("\n## Timeline (per hour of run)\n")
        P("| hour | sessions | pass | fail | probe fails | server err lines |")
        P("|---|---|---|---|---|---|")
        hours = collections.defaultdict(lambda: [0, 0, 0, 0, 0])
        for r in res:
            h = int(r["phase_h"])
            hours[h][0] += 1
            hours[h][1 if r["outcome"] == "pass" else 2] += 1
        for r in prb:
            if not r["ok"]:
                hours[int(r.get("phase_h", 0))][3] += 1
        t0 = min(r["ts_start"] - r["phase_h"] * 3600 for r in res)
        for e in errs:
            hours[int((e["ts"] - t0) / 3600)][4] += 1
        for h in sorted(hours):
            v = hours[h]
            P(f"| {h} | {v[0]} | {v[1]} | {v[2]} | {v[3]} | {v[4]} |")


if __name__ == "__main__":
    main()
