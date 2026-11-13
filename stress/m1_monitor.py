#!/usr/bin/env python3
"""M1-side collector for the stress study. Runs on the M1 itself (LaunchAgent local.m1model.stressmon).

Every INTERVAL seconds it appends one JSON line to <out>/m1metrics.jsonl: swap, memory, compressor, load,
thermal limit, engine/gateway RSS, gateway /status. It also tails the engine, gateway and health logs and copies
every new error-looking line (with its source) to <out>/m1errors.jsonl, so nothing is lost to log rotation.

    python3 m1_monitor.py --out ~/stress-runs/<name>
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import urllib.request

LOGS = {n: os.path.expanduser(f"~/Library/Logs/llm/{n}.log") for n in ("engine", "gateway", "health")}
ERR_RE = re.compile(r"error|exception|traceback|timed out|failed|ALERT|restart|miss \d|\" (4\d\d|5\d\d) |killed|memory",
                    re.I)
NOISE_RE = re.compile(r"GET /health HTTP/1.1\" 200|\" 401 Unauthorized")


def sh(cmd: str) -> str:
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=20).stdout
    except Exception as e:
        return f"ERR {e}"


def health_key() -> str:
    try:
        env = open(os.path.expanduser("~/.config/m1model/gateway.env")).read()
        m = re.search(r"health:([^,\"\s]+)", env)
        return m.group(1) if m else ""
    except OSError:
        return ""


def metrics(key: str) -> dict:
    r: dict = {"ts": time.time()}
    sw = sh("sysctl -n vm.swapusage")
    m = re.search(r"used = ([\d.]+)M", sw)
    r["swap_used_mb"] = float(m.group(1)) if m else None
    vm = sh("vm_stat")
    page = 16384
    for k, pat in {"free": "Pages free", "active": "Pages active", "wired": "Pages wired down",
                   "compressed": "Pages occupied by compressor", "inactive": "Pages inactive"}.items():
        m = re.search(pat + r":\s+(\d+)", vm)
        r[f"{k}_gb"] = round(int(m.group(1)) * page / 2**30, 2) if m else None
    for k, pat in {"swapins": "Swapins", "swapouts": "Swapouts", "pageouts": "Pageouts"}.items():
        m = re.search(pat + r":\s+(\d+)", vm)
        r[k] = int(m.group(1)) if m else None
    mp = sh("memory_pressure -Q")
    m = re.search(r"free percentage:\s*(\d+)%", mp)
    r["mem_free_pct"] = int(m.group(1)) if m else None
    r["load1"] = float(sh("sysctl -n vm.loadavg").split()[1])
    th = sh("pmset -g therm")
    m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", th)
    r["cpu_speed_limit"] = int(m.group(1)) if m else 100
    r["thermal_warning"] = "No thermal warning" not in th
    ps = sh("ps -axo pid,rss,etime,command")
    for name, pat in (("engine", "mlx_vlm.server"), ("gateway", "uvicorn")):
        rows = [l for l in ps.splitlines() if pat in l and "grep" not in l]
        if rows:
            f = rows[0].split()
            r[f"{name}_pid"], r[f"{name}_rss_gb"], r[f"{name}_etime"] = int(f[0]), round(int(f[1]) / 2**20, 2), f[2]
        else:
            r[f"{name}_pid"] = None
    try:
        req = urllib.request.Request("http://127.0.0.1:8080/status", headers={"authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            r["gw_status"] = json.loads(resp.read())
    except Exception as e:
        r["gw_status"] = {"error": str(e)[:200]}
    return r


def tail_errors(offsets: dict, out_path: str):
    for name, path in LOGS.items():
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        off = offsets.get(name)
        if off is None or size < off:   # first pass: start at the end; rotated/truncated: start over
            offsets[name] = size if off is None else 0
            if off is None:
                continue
        with open(path, "rb") as f:
            f.seek(offsets[name])
            chunk = f.read(8 * 2**20)
            offsets[name] += len(chunk)
        lines = chunk.decode("utf-8", "replace").splitlines()
        with open(out_path, "a") as o:
            for i, l in enumerate(lines):
                if ERR_RE.search(l) and not NOISE_RE.search(l):
                    o.write(json.dumps({"ts": time.time(), "src": name, "line": l[:1500]}) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--interval", type=int, default=60)
    a = ap.parse_args()
    out = os.path.expanduser(a.out)
    os.makedirs(out, exist_ok=True)
    key = health_key()
    offsets: dict = {}
    while not os.path.exists(os.path.join(out, "STOP")):
        t0 = time.time()
        try:
            with open(os.path.join(out, "m1metrics.jsonl"), "a") as f:
                f.write(json.dumps(metrics(key)) + "\n")
            tail_errors(offsets, os.path.join(out, "m1errors.jsonl"))
        except Exception as e:
            with open(os.path.join(out, "monitor_errors.log"), "a") as f:
                f.write(f"{time.ctime()} {e!r}\n")
        time.sleep(max(1, a.interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
