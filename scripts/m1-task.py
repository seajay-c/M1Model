#!/usr/bin/env python3
"""Run one Claude Code task on the M1 (claude-m1 -p) and print a short report.

Meant to be called by another Claude Code session (e.g. Opus delegating a subtask via the /m1
skill), so the output is small: the M1's final answer, status, turns, time, anything the
permission guard refused, and which files changed. The full stream-json transcript is kept in
~/.cache/claude-m1/tasks/<id>.jsonl for a closer look.

  m1-task.py [--cwd DIR] [--max-turns N] [--timeout MIN] [--read-only] [--route direct|omniroute] PROMPT
  echo PROMPT | m1-task.py [options] -

Unattended: the guard's "ask" decisions (git push, sudo, ssh, ...) are denied, never prompted.
Exit code: 0 done, 1 the M1 reported an error, 2 timed out, 3 could not start.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
LOG_DIR = os.path.join(os.path.expanduser("~"), ".cache", "claude-m1", "tasks")


def find_wrapper():
    for p in (os.path.join(HERE, "claude-m1.sh"), os.path.join(HERE, "claude-m1"), shutil.which("claude-m1") or ""):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def git_changes(cwd):
    try:
        out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=cwd,
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return [l for l in out.stdout.splitlines() if l.strip()]


def git_head(cwd):
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("prompt", help="task text, or - to read it from stdin")
    ap.add_argument("--cwd", default=os.getcwd(), help="directory the M1 works in (default: here)")
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--timeout", type=float, default=60, help="minutes before the task is killed (default 60)")
    ap.add_argument("--read-only", action="store_true", help="no Edit/Write/NotebookEdit (review, research)")
    ap.add_argument("--route", choices=("direct", "omniroute"), default="direct")
    a = ap.parse_args()

    prompt = sys.stdin.read() if a.prompt == "-" else a.prompt
    if not prompt.strip():
        print("m1-task: empty prompt", file=sys.stderr)
        return 3
    wrapper = find_wrapper()
    if not wrapper:
        print("m1-task: claude-m1 not found next to this script or on PATH", file=sys.stderr)
        return 3
    cwd = os.path.abspath(os.path.expanduser(a.cwd))
    before = set(git_changes(cwd) or [])
    head0 = git_head(cwd)

    os.makedirs(LOG_DIR, exist_ok=True)
    tid = time.strftime("%Y%m%d-%H%M%S") + "-%d" % os.getpid()
    log_path = os.path.join(LOG_DIR, tid + ".jsonl")

    cmd = [wrapper] + (["--omniroute"] if a.route == "omniroute" else []) + [
        "-p", prompt, "--output-format", "stream-json", "--verbose", "--max-turns", str(a.max_turns),
        "--permission-mode", "acceptEdits"]
    if a.read_only:
        cmd += ["--disallowedTools", "Edit", "Write", "NotebookEdit"]
    env = dict(os.environ, M1_GUARD_ASK="deny")

    t0 = time.time()
    result, denials, tools, turns, err_lines = None, [], {}, 0, []
    timed_out = False
    with open(log_path, "w") as log, open(log_path + ".stderr", "w") as errf:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=errf, text=True,
                             start_new_session=True)
        deadline = t0 + a.timeout * 60
        try:
            for line in p.stdout:
                log.write(line)
                if time.time() > deadline:
                    timed_out = True
                    break
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                t = j.get("type")
                if t == "assistant":
                    for c in j.get("message", {}).get("content", []):
                        if c.get("type") == "tool_use":
                            tools[c.get("name")] = tools.get(c.get("name"), 0) + 1
                elif t == "system" and j.get("subtype") == "api_retry":
                    err_lines.append("api_retry %s %s" % (j.get("error_status"), j.get("error")))
                elif t == "result":
                    result = j
        finally:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, 15)
                except OSError:
                    pass
            p.wait()
    dt = time.time() - t0

    after = git_changes(cwd)
    print("## M1 task %s" % ("TIMED OUT" if timed_out else ("ERROR" if not result or result.get("is_error") else "done")))
    print("time %.1f min | turns %s | tools %s" % (dt / 60, (result or {}).get("num_turns", "?"),
                                                  ", ".join("%s×%d" % kv for kv in sorted(tools.items())) or "none"))
    for d in (result or {}).get("permission_denials") or []:
        inp = d.get("tool_input") or {}
        denials.append("%s: %s" % (d.get("tool_name"), (inp.get("command") or inp.get("file_path") or "")[:200]))
    if denials:
        print("refused by the guard (not run): " + " ; ".join(denials))
    if err_lines:
        print("retries: %d (%s)" % (len(err_lines), err_lines[-1]))
    if after is not None:
        new = [l for l in after if l not in before]
        print("uncommitted changes: " + (", ".join(l[3:] for l in new) if new else "none"))
    head1 = git_head(cwd)
    if head1 and head1 != head0:
        rng = "%s..%s" % (head0, head1) if head0 else head1
        log = subprocess.run(["git", "log", "--oneline", "--stat=100", "--format=%h %s", rng], cwd=cwd,
                             capture_output=True, text=True).stdout.strip()
        print("new commits (%s):\n%s" % (rng, log))
    print("transcript: " + log_path)
    print()
    if result:
        print(result.get("result") or "(no final text)")
    else:
        try:
            tail = open(log_path + ".stderr").read()[-1500:]
        except OSError:
            tail = ""
        print("(no result event)" + ("\nstderr tail:\n" + tail if tail.strip() else ""))
    if timed_out:
        return 2
    return 1 if not result or result.get("is_error") else 0


if __name__ == "__main__":
    sys.exit(main())
