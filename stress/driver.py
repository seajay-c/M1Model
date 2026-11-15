#!/usr/bin/env python3
"""Long-run stress driver. Runs on vm1, drives the real `claude-m1` wrapper against the M1 gateway.

    python3 driver.py --run-dir ~/stress/runs/<name> --corpus ~/stress/corpus

Layout of the run dir:
    control.json     edit live; re-read every loop (lanes, mix per phase, limits, extra env, pause/stop)
    state.json       start time (so a restarted driver keeps its place in the schedule)
    results.jsonl    one line per Claude Code session
    probes.jsonl     one line per tier-0 API probe
    heartbeat.json   what each lane is doing right now
    sessions/        filtered stream-json transcripts (gzip), one per session
    ws/              live workspaces; failed ones are kept (up to keep_failed_ws) for inspection
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import probe  # noqa: E402
import tasks as T  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONTROL = {
    "stop": False,
    "pause": False,
    "duration_h": 26,
    # Escalate: small fish first. Phases are by elapsed hours since the run started.
    "schedule": [
        {"until_h": 1.5, "lanes": 2, "mix": {"t1": 1}},
        {"until_h": 5, "lanes": 2, "mix": {"t1": 1, "t2": 1}},
        {"until_h": 999, "lanes": 2, "mix": {"t1": 1, "t2": 2, "t3": 3}},
    ],
    "limits": {
        "t1": {"timeout_s": 1500, "max_turns": 15},
        "t2": {"timeout_s": 3600, "max_turns": 40},
        "t3": {"timeout_s": 7200, "max_turns": 80},
    },
    "campaign_len": 3,
    "probe_interval_s": 120,
    "burst_every_s": 1800,
    "burst_n": 4,
    "env": {},
    "projects": [],          # empty = all available
    "keep_failed_ws": 25,
    "pause_between_s": 5,
}

LOCK = threading.Lock()
STOP = threading.Event()
CHILDREN: set[int] = set()


def jdump(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def append(path, rec):
    with LOCK, open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")


class Run:
    def __init__(self, run_dir: str, corpus: str):
        self.dir = run_dir
        self.corpus = corpus
        os.makedirs(os.path.join(run_dir, "sessions"), exist_ok=True)
        os.makedirs(os.path.join(run_dir, "ws"), exist_ok=True)
        os.makedirs(os.path.join(run_dir, "cfg"), exist_ok=True)
        self.control_path = os.path.join(run_dir, "control.json")
        if not os.path.exists(self.control_path):
            jdump(self.control_path, DEFAULT_CONTROL)
        sp = os.path.join(run_dir, "state.json")
        if not os.path.exists(sp):
            jdump(sp, {"started": time.time()})
        self.started = json.load(open(sp))["started"]
        self.avail = T.available(corpus)
        self.heart: dict = {}
        self.seq = 0
        self.settings = os.path.join(HERE, "session-settings.json")

    def control(self) -> dict:
        try:
            c = json.load(open(self.control_path))
        except Exception as e:  # a half-saved edit must not kill a 24 h run
            print("control.json unreadable, using defaults:", e, flush=True)
            c = {}
        return {**DEFAULT_CONTROL, **c}

    def elapsed_h(self) -> float:
        return (time.time() - self.started) / 3600

    def phase(self, c) -> dict:
        h = self.elapsed_h()
        for p in c["schedule"]:
            if h < p["until_h"]:
                return p
        return c["schedule"][-1]

    def beat(self, lane, **kw):
        with LOCK:
            self.heart[lane] = {**kw, "at": time.time()}
            jdump(os.path.join(self.dir, "heartbeat.json"),
                  {"elapsed_h": round(self.elapsed_h(), 3), "lanes": self.heart})

    def next_id(self, lane) -> str:
        with LOCK:
            self.seq += 1
            return f"{time.strftime('%m%d-%H%M%S')}-{lane}-{self.seq:04d}"


# ------------------------------------------------------------------------- one Claude Code session

def run_session(run: Run, lane: str, task: T.Task, ws: str, c: dict) -> dict:
    sid = run.next_id(lane)
    lim = c["limits"][task.tier]
    cfg = os.path.join(run.dir, "cfg", sid)
    os.makedirs(cfg)
    env = dict(os.environ)
    env["PATH"] = os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")
    env["CLAUDE_CONFIG_DIR"] = cfg        # fresh config per session: no cross-session memory, no pollution of ~/.claude
    env.update({k: str(v) for k, v in c.get("env", {}).items()})
    cmd = ["claude-m1", "-p", task.prompt, "--settings", run.settings, "--output-format", "stream-json",
           "--verbose", "--max-turns", str(lim["max_turns"])]
    if task.read_only:
        cmd += ["--disallowedTools", "Edit", "Write", "NotebookEdit"]

    rec = {"id": sid, "lane": lane, "tier": task.tier, "kind": task.kind, "project": task.project, "ref": task.ref,
           "phase_h": round(run.elapsed_h(), 2), "ts_start": time.time(), "timed_out": False, "env": c.get("env", {})}
    run.beat(lane, session=sid, tier=task.tier, kind=task.kind, project=task.project, ref=task.ref, started=time.time())

    tpath = os.path.join(run.dir, "sessions", sid + ".jsonl.gz")
    stats = {"thinking_events": 0, "system": {}, "tool_uses": {}, "tool_errors": 0, "tool_error_samples": [],
             "assistant_errors": [], "n_assistant": 0, "lines": 0, "bad_json": 0}
    result = None
    stderr_path = os.path.join(cfg, "stderr.txt")
    with open(stderr_path, "w") as ef:
        p = subprocess.Popen(cmd, cwd=ws, env=env, stdout=subprocess.PIPE, stderr=ef, start_new_session=True, text=True)
    CHILDREN.add(p.pid)
    deadline = time.time() + lim["timeout_s"]

    def killer():
        while p.poll() is None:
            if time.time() > deadline or STOP.is_set() and c.get("kill_on_stop"):
                rec["timed_out"] = time.time() > deadline
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                    time.sleep(10)
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return
            time.sleep(2)
    threading.Thread(target=killer, daemon=True).start()

    with gzip.open(tpath, "wt") as tf:
        for line in p.stdout:
            stats["lines"] += 1
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                stats["bad_json"] += 1
                tf.write(json.dumps({"_raw": line[:2000]}) + "\n")
                continue
            t, st = e.get("type"), e.get("subtype")
            if t == "system" and st == "thinking_tokens":
                stats["thinking_events"] += 1
                continue
            e["_t"] = round(time.time(), 2)   # receive time: lines up client events with server logs
            tf.write(json.dumps(e) + "\n")
            if t == "system":
                stats["system"][st] = stats["system"].get(st, 0) + 1
                if st not in ("init",):
                    stats.setdefault("system_samples", []).append({k: e.get(k) for k in list(e)[:10]})
            elif t == "assistant":
                stats["n_assistant"] += 1
                m = e.get("message", {})
                if e.get("error") or e.get("isApiErrorMessage"):
                    stats["assistant_errors"].append(str(e.get("error") or m.get("content"))[:400])
                for b in m.get("content", []) or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        stats["tool_uses"][b.get("name")] = stats["tool_uses"].get(b.get("name"), 0) + 1
                    if isinstance(b, dict) and b.get("type") == "text" and "API Error" in (b.get("text") or ""):
                        stats["assistant_errors"].append(b["text"][:400])
            elif t == "user":
                for b in (e.get("message", {}).get("content") or []):
                    if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"):
                        stats["tool_errors"] += 1
                        if len(stats["tool_error_samples"]) < 5:
                            stats["tool_error_samples"].append(str(b.get("content"))[:300])
            elif t == "result":
                result = e
    rc = p.wait()
    CHILDREN.discard(p.pid)
    stats.setdefault("system_samples", [])
    stats["system_samples"] = stats["system_samples"][:8]
    rec["rc"] = rc
    rec["ts_end"] = time.time()
    rec["wall_s"] = round(rec["ts_end"] - rec["ts_start"], 1)
    rec["stderr_tail"] = open(stderr_path, errors="replace").read()[-1500:]
    rec.update(stats)
    text = ""
    if result:
        u = result.get("usage") or {}
        text = result.get("result") or ""
        rec.update({
            "result_subtype": result.get("subtype"), "is_error": result.get("is_error"),
            "api_error_status": result.get("api_error_status"), "terminal_reason": result.get("terminal_reason"),
            "num_turns": result.get("num_turns"), "duration_ms": result.get("duration_ms"),
            "duration_api_ms": result.get("duration_api_ms"), "ttft_ms": result.get("ttft_ms"),
            "in_tok": u.get("input_tokens"), "cache_read_tok": u.get("cache_read_input_tokens"),
            "out_tok": u.get("output_tokens"), "permission_denials": len(result.get("permission_denials") or []),
            "result_tail": text[-600:],
        })
    else:
        rec["result_subtype"] = "no_result_event"
    try:
        ok, detail = task.check(ws, text)
    except Exception as ex:
        ok, detail = False, f"check crashed: {ex}"
    rec["check_pass"], rec["check_detail"] = ok, detail
    # Transport verdict: did the server/client path work, regardless of answer quality?
    rec["transport_ok"] = bool(result) and not rec["timed_out"] and not result.get("is_error") \
        and not stats["assistant_errors"] and rc == 0
    rec["outcome"] = ("aborted" if STOP.is_set() and not rec["transport_ok"] else
                      "pass" if rec["transport_ok"] and ok else
                      "wrong_answer" if rec["transport_ok"] else
                      "timeout" if rec["timed_out"] else
                      "max_turns" if (result or {}).get("subtype") == "error_max_turns" else "error")
    if rec["outcome"] != "pass" or stats["system"].get("api_retry"):
        # Claude Code's own transcript has per-request timestamps and API error details.
        for root, _, files in os.walk(os.path.join(cfg, "projects")):
            for f in files:
                if f.endswith(".jsonl"):
                    with open(os.path.join(root, f), "rb") as src, \
                            gzip.open(os.path.join(run.dir, "sessions", f"{sid}.cc-{f}.gz"), "wb") as dst:
                        shutil.copyfileobj(src, dst)
    shutil.rmtree(cfg, ignore_errors=True)
    append(os.path.join(run.dir, "results.jsonl"), rec)
    run.beat(lane, idle_since=time.time(), last=sid, last_outcome=rec["outcome"])
    print(f"[{lane}] {sid} {task.tier}/{task.kind} {task.project} -> {rec['outcome']} "
          f"{rec['wall_s']}s turns={rec.get('num_turns')} {detail}", flush=True)
    return rec


def fresh_ws(run: Run, proj: str, tag: str) -> str:
    ws = os.path.join(run.dir, "ws", tag)
    subprocess.run(["rsync", "-a", "--delete", run.avail[proj]["abs"] + "/", ws + "/"], check=True)
    return ws


def prune_failed(run: Run, keep: int):
    d = os.path.join(run.dir, "ws")
    kept = sorted((os.path.getmtime(os.path.join(d, x)), x) for x in os.listdir(d) if x.startswith("FAILED-"))
    for _, x in kept[:-keep] if keep else kept:
        shutil.rmtree(os.path.join(d, x), ignore_errors=True)


def pick(weights: dict, rng: random.Random) -> str:
    ks = [k for k, v in weights.items() if v > 0]
    return rng.choices(ks, [weights[k] for k in ks])[0]


def lane_loop(run: Run, idx: int):
    lane = "L%d" % idx
    rng = random.Random(idx * 7919 + int(time.time()))
    campaign = None   # {"project", "ws", "step", "left"}
    while not STOP.is_set():
        c = run.control()
        ph = run.phase(c)
        if c["stop"] or run.elapsed_h() >= c["duration_h"]:
            break
        if c["pause"] or idx >= ph["lanes"]:
            run.beat(lane, paused=True)
            time.sleep(30)
            continue
        projs = [p for p in (c["projects"] or run.avail) if p in run.avail]
        try:
            tier = "t3" if campaign else pick(ph["mix"], rng)
            if tier == "t3":
                if not campaign:
                    cands = [p for p in T.t3_projects(run.avail) if p in projs]
                    if not cands:
                        time.sleep(30)
                        continue
                    proj = rng.choice(cands)
                    campaign = {"project": proj, "ws": fresh_ws(run, proj, f"{lane}-campaign"), "step": 0,
                                "left": c["campaign_len"]}
                task = T.t3(campaign["project"], run.avail[campaign["project"]], campaign["step"])
                ws = campaign["ws"]
            else:
                proj = rng.choice(projs)
                task = (T.t1 if tier == "t1" else T.t2)(proj, run.avail[proj], rng)
                ws = fresh_ws(run, proj, f"{lane}-{tier}")
            rec = run_session(run, lane, task, ws, c)
            if tier == "t3":
                campaign["step"] += 1
                campaign["left"] -= 1
                # A transport failure ends the campaign: the workspace may be half-edited.
                if campaign["left"] <= 0 or not rec["transport_ok"] or "t3" not in ph["mix"]:
                    if not rec["transport_ok"]:
                        os.rename(ws, os.path.join(run.dir, "ws", f"FAILED-{rec['id']}"))
                    else:
                        shutil.rmtree(ws, ignore_errors=True)
                    campaign = None
            elif rec["outcome"] != "pass":
                os.rename(ws, os.path.join(run.dir, "ws", f"FAILED-{rec['id']}"))
            prune_failed(run, c["keep_failed_ws"])
        except Exception:
            err = traceback.format_exc()
            print(f"[{lane}] driver error:\n{err}", flush=True)
            append(os.path.join(run.dir, "driver_errors.jsonl"), {"ts": time.time(), "lane": lane, "tb": err})
            campaign = None
            time.sleep(30)
        time.sleep(c["pause_between_s"])
    run.beat(lane, finished=True)


def probe_loop(run: Run):
    last_burst = 0.0
    path = os.path.join(run.dir, "probes.jsonl")
    while not STOP.is_set():
        c = run.control()
        if c["stop"] or run.elapsed_h() >= c["duration_h"]:
            break
        if not c["pause"]:
            t0 = time.time()
            for r in probe.probe_round():
                r["phase_h"] = round(run.elapsed_h(), 2)
                append(path, r)
            if time.time() - last_burst > c["burst_every_s"]:
                last_burst = time.time()
                for r in probe.burst(c["burst_n"]):
                    r["phase_h"] = round(run.elapsed_h(), 2)
                    append(path, r)
            STOP.wait(max(5, c["probe_interval_s"] - (time.time() - t0)))
        else:
            STOP.wait(30)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--corpus", default=os.path.expanduser("~/stress/corpus"))
    ap.add_argument("--max-lanes", type=int, default=4)
    a = ap.parse_args()
    run = Run(os.path.abspath(os.path.expanduser(a.run_dir)), os.path.expanduser(a.corpus))
    print("projects:", {k: (len(v["src"]), len(v["increments"]), bool(v["master"]), bool(v["srs"]))
                        for k, v in run.avail.items()}, flush=True)

    def on_term(*_):
        STOP.set()
        for pid in list(CHILDREN):
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    threads = [threading.Thread(target=probe_loop, args=(run,), daemon=True)]
    threads += [threading.Thread(target=lane_loop, args=(run, i), daemon=True) for i in range(a.max_lanes)]
    for t in threads:
        t.start()
    for t in threads[1:]:
        t.join()
    STOP.set()
    print("run finished", flush=True)


if __name__ == "__main__":
    main()
