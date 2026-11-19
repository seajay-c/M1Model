#!/usr/bin/env python3
"""Local permission guard for claude-m1 (a PreToolUse hook).

Claude Code's auto mode asks a classifier on Anthropic's servers whether each action is safe.
With ANTHROPIC_BASE_URL pointing at the M1 gateway that check cannot run, so auto mode denies
every Bash call. acceptEdits works but stops on almost every shell command. This hook replaces
the classifier with local rules:

  allow  routine work (builds, tests, git, file edits, reads), so nothing stops
  ask    outward-facing or hard-to-undo actions (git push, publish, ssh, rm outside the project)
  deny   destructive or secret-touching actions (sudo, rm -rf ~, curl | sh, reading keys)

A deny goes back to the model with the reason, so it can pick another way instead of stalling.
In -p (headless) runs an "ask" has nobody to answer it and is denied by Claude Code.

Env:
  M1_GUARD_ASK=deny   turn every "ask" into a deny (unattended runs)
  M1_GUARD_ASK=allow  turn every "ask" into an allow (you accept the risk)
  M1_GUARD_LOG=path   decision log (default ~/.cache/claude-m1/guard.log; "" disables)

Only acts in acceptEdits/auto/dontAsk/bypassPermissions; in default/manual/plan mode it only
denies, so Claude Code's own prompts still apply. Python 3.6+.
"""
import json
import os
import re
import shlex
import sys
import time

HOME = os.path.expanduser("~")
AUTO_MODES = {"acceptEdits", "auto", "dontAsk", "bypassPermissions"}

ALLOW, ASK, DENY = "allow", "ask", "deny"
RANK = {ALLOW: 0, ASK: 1, DENY: 2}

# Files whose contents are credentials. Reading or sending them is denied outright.
SECRET_PATTERNS = [
    r"~/\.ssh/(id_[^/\s]*|[^/\s]*\.pem)", r"~/\.aws/credentials", r"~/\.gnupg/", r"~/\.netrc",
    r"~/\.config/m1model/[^/\s]*(\.key|\.env|password[^/\s]*)", r"~/\.config/gh/hosts\.yml",
    r"~/\.docker/config\.json", r"~/\.kube/config", r"~/\.npmrc", r"~/\.pypirc",
    r"~/\.claude/\.credentials\.json", r"~/Library/Keychains/",
]
SECRET_RE = re.compile("|".join("(?:%s)" % p for p in SECRET_PATTERNS))

# Files that change how the machine or Claude Code itself behaves: editing them asks.
SENSITIVE_WRITE_PATTERNS = [
    r"~/\.(bash|zsh)(rc|_profile|env)$", r"~/\.profile$", r"~/\.ssh/", r"~/\.claude/settings[^/]*\.json$",
    r"~/\.claude/hooks/", r"~/Library/LaunchAgents/", r"^/etc/", r"^/Library/", r"^/System/", r"^/usr/",
    r"~/\.local/bin/claude-m1", r"~/\.config/m1model/",
]
SENSITIVE_WRITE_RE = re.compile("|".join("(?:%s)" % p for p in SENSITIVE_WRITE_PATTERNS))

PRIV_CMDS = {"sudo", "doas", "su", "pkexec", "runas"}
DISK_CMDS = {"mkfs", "fdisk", "sfdisk", "parted", "wipefs", "newfs_apfs", "newfs_hfs", "asr"}
POWER_CMDS = {"shutdown", "reboot", "halt", "poweroff"}
SYSTEM_SETTINGS_CMDS = {"csrutil", "spctl", "systemsetup", "networksetup", "pfctl", "scutil", "nvram",
                        "fdesetup", "dscl", "kextload", "kmutil", "tccutil", "ufw", "iptables", "nft"}
WRAPPERS = {"time", "nohup", "nice", "ionice", "command", "builtin", "exec", "stdbuf", "caffeinate", "timeout",
            "gtimeout", "env", "xargs", "unbuffer"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
OPERATORS = {";", "&&", "||", "|", "&", "|&", ";;", "(", ")", "\n"}


def home_path(p):
    """Absolute path with $HOME shown as ~ so the patterns above match."""
    if not p:
        return p
    p = os.path.normpath(p)
    if p == HOME:
        return "~"
    if p.startswith(HOME + os.sep):
        return "~" + p[len(HOME):]
    return p


def resolve(p, cwd):
    p = os.path.expandvars(os.path.expanduser(p.replace("${HOME}", HOME)))
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.normpath(p)


def inside(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def worse(a, b):
    return a if RANK[a[0]] >= RANK[b[0]] else b


# ------------------------------------------------------------------------------------- Bash

def split_segments(cmd):
    """Split a shell command into simple commands. Falls back to a whitespace split if quoting is broken."""
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()\n")
        lex.whitespace_split = True
        lex.commenters = ""
        toks = list(lex)
    except ValueError:
        toks = re.split(r"\s+", cmd)
    segs, cur = [], []
    for t in toks:
        if t in OPERATORS or (t and set(t) <= set(";&|()\n")):
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    return segs


def strip_prefix(argv):
    """Drop env assignments and wrapper commands (time, nohup, env FOO=1, xargs ...)."""
    i = 0
    while i < len(argv):
        a = argv[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", a):
            i += 1
            continue
        base = os.path.basename(a)
        if base in WRAPPERS:
            i += 1
            # skip the wrapper's own options and a numeric arg (timeout 30, nice -n 5)
            while i < len(argv) and (argv[i].startswith("-") or re.match(r"^\d+[smhd]?$", argv[i])):
                i += 1
            continue
        break
    return argv[i:]


def check_rm(args, cwd):
    flags = "".join(a.lstrip("-") for a in args if a.startswith("-") and not a.startswith("--"))
    recursive = "r" in flags or "R" in flags or "--recursive" in args
    targets = [a for a in args if not a.startswith("-")]
    worst = (ALLOW, "")
    for t in targets:
        p = resolve(t, cwd)
        if "$" in p:
            worst = worse(worst, (ASK, "rm of '%s', a path that depends on an unset variable" % t))
            continue
        hp = home_path(p)
        depth = len([x for x in p.split(os.sep) if x])
        if p in ("/", HOME) or (recursive and depth <= 1):
            return (DENY, "rm of '%s' would delete far more than the task needs" % t)
        if recursive and hp.startswith("~/") and hp.count("/") == 1 and (hp.startswith("~/.") or
                                                                         hp[2:] in ("Documents", "Desktop", "Library", "Repos", "Downloads", "Pictures", "Movies", "Music", "models")):
            return (DENY, "recursive rm of '%s', a top-level home directory" % t)
        if recursive and inside(cwd, p):
            return (DENY, "recursive rm of '%s' would delete the project directory itself" % t)
        if not any(inside(p, r) for r in (cwd, "/tmp", "/private/tmp", "/var/folders", "/private/var/folders",
                                           os.environ.get("TMPDIR", "/tmp").rstrip("/") or "/tmp")):
            worst = worse(worst, (ASK, "rm of '%s', outside the project directory" % t))
    return worst


def check_git(args):
    # Skip git's global options (git -C dir, -c k=v, --git-dir=...) to find the subcommand.
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path") else 1
    sub = args[i] if i < len(args) else ""
    rest = args[i + 1:]
    if sub == "push":
        if any(a in ("-f", "--force", "--force-with-lease", "--mirror", "--delete", "-d") or a.startswith("--force")
               or (a.startswith("+") and len(a) > 1) or a.startswith(":") for a in rest):
            return (ASK, "git push that rewrites or deletes remote history")
        return (ASK, "git push publishes commits to a remote")
    if sub == "reset" and "--hard" in rest:
        return (ASK, "git reset --hard discards uncommitted work")
    if sub == "clean" and any(re.match(r"^-[a-zA-Z]*f", a) or a == "--force" for a in rest):
        return (ASK, "git clean -f deletes untracked files")
    if sub == "checkout" and "--" in rest:
        return (ASK, "git checkout -- discards uncommitted changes")
    if sub == "restore" and not any(a in ("--staged", "-S") for a in rest):
        return (ASK, "git restore discards uncommitted changes")
    if sub == "stash" and rest[:1] in (["drop"], ["clear"]):
        return (ASK, "git stash %s deletes stashed work" % rest[0])
    if sub == "branch" and any(a in ("-D",) for a in rest):
        return (ASK, "git branch -D deletes an unmerged branch")
    if sub == "filter-branch" or sub == "filter-repo":
        return (ASK, "git %s rewrites history" % sub)
    if sub == "config" and "--global" in rest and len([a for a in rest if not a.startswith("-")]) >= 2:
        return (ASK, "git config --global changes settings for every repository")
    return (ALLOW, "")


def check_segment(argv, cwd, raw, depth):
    argv = strip_prefix(argv)
    if not argv:
        return (ALLOW, "")
    cmd = os.path.basename(argv[0])
    args = argv[1:]

    if cmd in PRIV_CMDS:
        # Ask, but judge the command it runs too: sudo rm -rf / stays denied.
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in ("-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-D", "-R", "-c") else 1
        inner = check_segment(args[i:], cwd, raw, depth + 1) if depth < 3 else (ALLOW, "")
        return worse(inner, (ASK, "%s runs a command as root" % cmd))
    if cmd in DISK_CMDS or cmd.startswith("mkfs."):
        return (DENY, "%s formats or repartitions disks" % cmd)
    if cmd == "diskutil" and args[:1] and args[0] in ("eraseDisk", "eraseVolume", "partitionDisk", "zeroDisk",
                                                       "randomDisk", "secureErase", "reformat", "apfs"):
        return (DENY, "diskutil %s erases or repartitions disks" % args[0])
    if cmd == "dd" and any(a.startswith("of=/dev/") for a in args):
        return (DENY, "dd writing to a device")
    if cmd in POWER_CMDS:
        return (DENY, "%s would take the machine down" % cmd)
    if cmd in SYSTEM_SETTINGS_CMDS:
        return (DENY, "%s changes system or security settings; ask the user to run it" % cmd)
    if cmd == "defaults" and args[:1] and args[0] in ("write", "delete", "import"):
        return (ASK, "defaults %s changes macOS preferences" % args[0])
    if cmd == "launchctl" and args[:1] and args[0] in ("unload", "bootout", "disable", "remove", "load",
                                                        "bootstrap", "enable", "kickstart", "kill"):
        return (ASK, "launchctl %s changes running services" % args[0])
    if cmd == "kill" and "-1" in args:
        return (DENY, "kill -1 would kill every process you own")
    if cmd == "crontab" and ("-r" in args or "-e" in args or (args and not args[0].startswith("-"))):
        return (ASK, "crontab change installs or removes scheduled jobs")
    if cmd in ("chmod", "chown", "chgrp") and any(a in ("-R", "--recursive") for a in args):
        for t in (a for a in args if not a.startswith("-")):
            p = resolve(t, cwd)
            if p in ("/", HOME) or len([x for x in p.split(os.sep) if x]) <= 1:
                return (DENY, "recursive %s on '%s'" % (cmd, t))
    if cmd == "rm":
        return check_rm(args, cwd)
    if cmd == "git":
        return check_git(args)
    if cmd in ("npm", "pnpm", "yarn", "bun") and "publish" in args[:2]:
        return (ASK, "%s publish releases a package publicly" % cmd)
    if (cmd == "twine" and args[:1] == ["upload"]) or (
            cmd in ("cargo", "gem", "poetry", "flutter", "dart") and args[:1] and args[0] in ("publish", "push")) or (
            cmd == "dotnet" and args[:2] == ["nuget", "push"]):
        return (ASK, "%s %s releases a package publicly" % (cmd, args[0]))
    if cmd in ("docker", "podman") and args[:1] and args[0] in ("push", "login"):
        return (ASK, "%s %s talks to a registry with your credentials" % (cmd, args[0]))
    if cmd in ("docker", "podman") and args[:2] in (["system", "prune"], ["volume", "prune"], ["volume", "rm"]):
        return (ASK, "%s %s deletes data" % (cmd, " ".join(args[:2])))
    if cmd == "gh" and args[:2] and (args[:2] in (["pr", "merge"], ["pr", "create"], ["pr", "close"], ["pr", "comment"],
                                                  ["pr", "review"], ["release", "create"], ["release", "delete"],
                                                  ["issue", "create"], ["issue", "comment"], ["issue", "close"],
                                                  ["repo", "create"], ["repo", "delete"], ["repo", "edit"],
                                                  ["secret", "set"], ["auth", "token"])
                                     or args[0] == "api" and any(a in ("-X", "--method") for a in args)):
        return (ASK, "gh %s acts on GitHub as you" % " ".join(args[:2]))
    if cmd in ("ssh", "scp", "sftp", "mosh") or (cmd == "rsync" and any(re.match(r"^[^/]*[^/\\]:", a) for a in args)):
        return (ASK, "%s reaches another machine" % cmd)
    if cmd in ("kubectl", "helm") and args[:1] and args[0] in ("apply", "delete", "create", "replace", "patch",
                                                               "scale", "rollout", "install", "upgrade", "uninstall",
                                                               "drain", "cordon"):
        return (ASK, "%s %s changes a cluster" % (cmd, args[0]))
    if cmd in ("terraform", "tofu", "pulumi") and args[:1] and args[0] in ("apply", "destroy", "import", "up"):
        return (ASK, "%s %s changes real infrastructure" % (cmd, args[0]))
    if cmd in ("curl", "wget", "http", "xh"):
        sends_file = any(a in ("-T", "--upload-file", "--post-file", "--body-file") for a in args) or any(
            a.startswith("@") or "=@" in a or re.match(r"^-[dF]@", a) for a in args)
        if sends_file:
            return (ASK, "%s uploading a local file" % cmd)
    if cmd in SHELLS and "-c" in args and depth < 3:
        i = args.index("-c")
        if i + 1 < len(args):
            return check_bash(args[i + 1], cwd, depth + 1)
    if cmd == "eval" and depth < 3:
        return check_bash(" ".join(args), cwd, depth + 1)
    return (ALLOW, "")


def check_bash(cmd, cwd, depth=0):
    worst = (ALLOW, "")
    # Whole-string rules first: they see across pipes and quoting.
    expanded = cmd.replace("$HOME", "~").replace("${HOME}", "~").replace(HOME, "~")
    if re.search(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}", cmd):
        return (DENY, "fork bomb")
    if re.search(r"\b(curl|wget|fetch)\b[^|;&]*\|\s*(sudo\s+)?(ba|z|da|k)?sh\b", cmd) or \
            re.search(r"\b(ba|z)?sh\s+<\(\s*(curl|wget)", cmd):
        worst = (ASK, "pipes a downloaded script into a shell (runs code nobody has read)")
    m = SECRET_RE.search(expanded)
    if m:
        return (DENY, "touches %s, which holds credentials; ask the user if it is really needed" % m.group(0))
    if re.search(r">\s*/dev/(r?disk\d|sd[a-z]|nvme)", cmd):
        return (DENY, "writing to a raw disk device")
    for target in re.findall(r">>?\s*([^\s;&|]+)", expanded):
        if SENSITIVE_WRITE_RE.search(home_path(resolve(target, cwd)) if not target.startswith("~") else target):
            worst = worse(worst, (ASK, "redirects output into %s" % target))
    for seg in split_segments(cmd):
        worst = worse(worst, check_segment(seg, cwd, cmd, depth))
        if worst[0] == DENY:
            return worst
    return worst


# ------------------------------------------------------------------------------------- file tools

def check_path_tool(tool, inp, cwd):
    p = inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or ""
    if not p:
        return (ALLOW, "")
    hp = home_path(resolve(p, cwd))
    if SECRET_RE.search(hp):
        return (DENY, "%s holds credentials; ask the user if it is really needed" % hp)
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit") and SENSITIVE_WRITE_RE.search(hp):
        return (ASK, "editing %s changes how the machine or Claude Code behaves" % hp)
    return (ALLOW, "")


def decide(ev):
    tool = ev.get("tool_name", "")
    inp = ev.get("tool_input") or {}
    cwd = ev.get("cwd") or os.getcwd()
    if tool == "Bash":
        return check_bash(inp.get("command", ""), cwd)
    if tool in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "Glob", "Grep"):
        return check_path_tool(tool, inp, cwd)
    return (ALLOW, "")


def log(ev, decision, reason):
    path = os.environ.get("M1_GUARD_LOG", os.path.join(HOME, ".cache", "claude-m1", "guard.log"))
    if not path or decision == ALLOW:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        inp = ev.get("tool_input") or {}
        what = inp.get("command") or inp.get("file_path") or inp.get("notebook_path") or ""
        with open(path, "a") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "decision": decision, "tool": ev.get("tool_name"),
                                "input": what[:500], "reason": reason, "cwd": ev.get("cwd")}) + "\n")
    except OSError:
        pass


def main():
    try:
        ev = json.load(sys.stdin)
    except ValueError:
        return 0
    decision, reason = decide(ev)
    if decision == ASK:
        override = os.environ.get("M1_GUARD_ASK", "")
        if override in (ALLOW, DENY):
            decision = override
    mode = ev.get("permission_mode", "")
    log(ev, decision, reason)
    if decision == ALLOW and mode not in AUTO_MODES:
        return 0  # default/manual/plan: leave the normal prompts alone
    if decision == ALLOW:
        reason = "claude-m1 guard: routine action"
    else:
        reason = "claude-m1 guard: " + reason
    if decision == DENY:
        reason += ". Do not retry it or work around it; use another approach or tell the user what is blocked."
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                             "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
