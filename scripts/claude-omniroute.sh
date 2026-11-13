#!/usr/bin/env bash
# `claude-m1 --omniroute` as a single executable, for tools that take a binary path but no
# extra arguments (T3 Code's Claude provider `binaryPath`). All arguments pass through.
# Installed on vm1 as ~/.local/bin/claude-omniroute, next to claude-m1.
set -euo pipefail
here="$(dirname "$(readlink -f "$0")")"
# Services (T3) may start this with a bare PATH; make sure claude itself is found.
export PATH="$HOME/.local/bin:$PATH"
for m1 in "$here/claude-m1" "$here/claude-m1.sh"; do
  [[ -x "$m1" ]] && exec "$m1" --omniroute "$@"
done
exec claude-m1 --omniroute "$@"
