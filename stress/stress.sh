#!/usr/bin/env bash
# Control the long-run stress study from the M1.
#
#   stress/stress.sh start <name>     copy corpus on vm1, push the suite, start driver (vm1) + monitor (M1)
#   stress/stress.sh sync  <name>     pull vm1 results to ~/stress-runs/<name>/vm1 (no transcripts/workspaces)
#   stress/stress.sh report <name> [--since-h N]
#   stress/stress.sh status <name>    systemd + monitor status, heartbeat
#   stress/stress.sh control <name>   print control.json on vm1 (edit with: ssh vm1 ... or `set`)
#   stress/stress.sh set <name> '<python expr on c>'   e.g. "c['pause']=True"  or "c['schedule'][2]['lanes']=3"
#   stress/stress.sh stop <name>      drain: lanes finish their current session, then exit
#   stress/stress.sh kill <name>      stop now
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
VM=vm1@100.100.88.116
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 "$VM")
cmd="${1:?cmd}"; name="${2:?run name}"; shift 2
LOCAL="$HOME/stress-runs/$name"
REMOTE="stress/runs/$name"
UNIT="m1stress-$name"
PLIST="$HOME/Library/LaunchAgents/local.m1model.stressmon.plist"

case "$cmd" in
  start)
    mkdir -p "$LOCAL"
    # Corpus: copy of ~/Repos/mine on vm1 without .git (refreshed each start, data never leaves vm1).
    "${SSH[@]}" "mkdir -p ~/stress/suite ~/$REMOTE && rsync -a --delete --exclude .git ~/Repos/mine/ ~/stress/corpus/ && du -sh ~/stress/corpus"
    rsync -a "$HERE/driver.py" "$HERE/tasks.py" "$HERE/probe.py" "$HERE/session-settings.json" "$VM:stress/suite/"
    "${SSH[@]}" "systemd-run --user --unit=$UNIT --collect -p WorkingDirectory=/home/vm1/stress/suite \
       -E PATH=/home/vm1/.local/bin:/usr/local/bin:/usr/bin:/bin -E PYTHONUNBUFFERED=1 \
       /usr/bin/python3 /home/vm1/stress/suite/driver.py --run-dir /home/vm1/$REMOTE --corpus /home/vm1/stress/corpus"
    # Monitor on the M1 as a LaunchAgent (survives this shell / the Claude session).
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>local.m1model.stressmon</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string><string>$HERE/m1_monitor.py</string><string>--out</string><string>$LOCAL</string>
  </array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>$LOCAL/monitor.stderr</string>
</dict></plist>
EOF
    rm -f "$LOCAL/STOP"
    launchctl bootout "gui/$(id -u)/local.m1model.stressmon" 2>/dev/null || true
    sleep 1
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    echo "started: vm1 unit $UNIT, M1 monitor -> $LOCAL"
    ;;
  sync)
    mkdir -p "$LOCAL/vm1"
    rsync -a --exclude ws --exclude sessions --exclude cfg "$VM:$REMOTE/" "$LOCAL/vm1/"
    ;;
  report)
    "$0" sync "$name"
    python3 "$HERE/report.py" "$LOCAL" "$@"
    ;;
  status)
    "${SSH[@]}" "systemctl --user status $UNIT --no-pager | head -5; journalctl --user -u $UNIT --no-pager -n 15 -o cat; cat ~/$REMOTE/heartbeat.json 2>/dev/null; df -h ~ | tail -1"
    launchctl print "gui/$(id -u)/local.m1model.stressmon" 2>/dev/null | grep -E "state|pid" | head -3
    ;;
  control)
    "${SSH[@]}" "cat ~/$REMOTE/control.json"
    ;;
  set)
    expr="${1:?python expression}"
    "${SSH[@]}" "python3 - ~/$REMOTE/control.json" <<EOF
import json,sys,os
p=sys.argv[1]; c=json.load(open(p))
$expr
json.dump(c,open(p+'.tmp','w'),indent=2); os.replace(p+'.tmp',p); print(json.dumps(c,indent=1))
EOF
    ;;
  stop)
    "$0" set "$name" "c['stop']=True"
    ;;
  restart)
    # Pick up new suite code without killing in-flight sessions: drain, push code, relaunch (state.json keeps the clock).
    "$0" set "$name" "c['stop']=True" >/dev/null
    echo "draining $UNIT ..."
    until ! "${SSH[@]}" "systemctl --user is-active --quiet $UNIT"; do sleep 20; done
    "$0" set "$name" "c['stop']=False" >/dev/null
    rsync -a "$HERE/driver.py" "$HERE/tasks.py" "$HERE/probe.py" "$HERE/session-settings.json" "$VM:stress/suite/"
    "${SSH[@]}" "systemd-run --user --unit=$UNIT --collect -p WorkingDirectory=/home/vm1/stress/suite \
       -E PATH=/home/vm1/.local/bin:/usr/local/bin:/usr/bin:/bin -E PYTHONUNBUFFERED=1 \
       /usr/bin/python3 /home/vm1/stress/suite/driver.py --run-dir /home/vm1/$REMOTE --corpus /home/vm1/stress/corpus"
    echo "restarted $UNIT"
    ;;
  kill)
    "${SSH[@]}" "systemctl --user stop $UNIT" || true
    touch "$LOCAL/STOP"; launchctl bootout "gui/$(id -u)/local.m1model.stressmon" 2>/dev/null || true
    ;;
  *) echo "unknown command $cmd" >&2; exit 1 ;;
esac
