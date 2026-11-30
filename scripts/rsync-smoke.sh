#!/usr/bin/env bash
# rsync smoke test: from THIS machine to every other host in hosts.conf.
# GitHub is the primary sync path; this just proves rsync-over-SSH works
# between all boxes (Tailscale or LAN) so it's a known-good fallback.
#
# Per host it checks: SSH key auth, remote rsync present, push, pull-back,
# checksum match (incl. spaces/unicode names, symlink, exec bit, 64 MB file),
# --delete propagation, and throughput. Remote scratch dir is removed after.
#
# Usage: scripts/rsync-smoke.sh [host-name ...]   (default: all except self)
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CONF="$HERE/hosts.conf"  # copy hosts.conf.example to hosts.conf first
RSYNC_OPTS=(-a --checksum --human-readable)
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new"

work=$(mktemp -d "${TMPDIR:-/tmp}/rsync-smoke.XXXXXX")
trap 'rm -rf "$work"' EXIT
src="$work/src"; back="$work/back"
mkdir -p "$src/sub dir/ünïcode" "$back"

# Fixture
echo "hello $(date -u +%FT%TZ)" > "$src/plain.txt"
echo "spaced"  > "$src/sub dir/file with spaces.txt"
echo "uni"     > "$src/sub dir/ünïcode/naïve.txt"
printf '#!/bin/sh\necho ok\n' > "$src/run.sh"; chmod 755 "$src/run.sh"
ln -s plain.txt "$src/link-to-plain"
dd if=/dev/urandom of="$src/big.bin" bs=1M count=64 status=none 2>/dev/null \
  || dd if=/dev/urandom of="$src/big.bin" bs=1m count=64 2>/dev/null
echo "delete-me" > "$src/to-delete.txt"

manifest() { (cd "$1" && find . -type f -o -type l | LC_ALL=C sort | while read -r f; do
  if [[ -L "$f" ]]; then echo "L $f -> $(readlink "$f")"
  else echo "F $f $(ls -l "$f" | cut -c1-10) $(cksum < "$f" | awk '{print $1}')"; fi
done); }

self_ips=" $(hostname -I 2>/dev/null || ipconfig getifaddr en0 2>/dev/null) $(tailscale ip -4 2>/dev/null) "
want=("$@")
pass=0; fail=0; results=()

while read -r -u 3 name target scratch; do
  [[ -z "${name:-}" || "$name" == \#* ]] && continue
  if ((${#want[@]})) && [[ " ${want[*]} " != *" $name "* ]]; then continue; fi
  host="${target#*@}"
  if [[ "$self_ips" == *" $host "* || "$name" == "$(hostname -s | tr '[:upper:]' '[:lower:]')" ]]; then continue; fi
  if [[ "$host" == *_IP ]]; then results+=("SKIP  $name  (address not set in hosts.conf)"); continue; fi

  dest="$scratch/rsync-smoke-$(hostname -s)-$$"
  r() { results+=("$1  $name  $2"); if [[ $1 == PASS ]]; then pass=$((pass+1)); else fail=$((fail+1)); fi; }

  echo "== $name ($target)"
  if ! ssh $SSH_OPTS "$target" true 2>/dev/null; then r FAIL "ssh key auth"; continue; fi
  rver=$(ssh $SSH_OPTS "$target" 'rsync --version 2>&1 | head -1')
  [[ -n "$rver" ]] || { r FAIL "rsync missing on remote"; continue; }

  t0=$(date +%s)
  if ! rsync "${RSYNC_OPTS[@]}" -e "ssh $SSH_OPTS" "$src/" "$target:$dest/" ; then
    r FAIL "push"; ssh $SSH_OPTS "$target" "rm -rf '$dest'"; continue; fi
  t1=$(date +%s); secs=$(( t1 - t0 )); ((secs==0)) && secs=1

  rm -rf "$back"; mkdir -p "$back"
  if ! rsync "${RSYNC_OPTS[@]}" -e "ssh $SSH_OPTS" "$target:$dest/" "$back/"; then
    r FAIL "pull"; ssh $SSH_OPTS "$target" "rm -rf '$dest'"; continue; fi

  if ! diff <(manifest "$src") <(manifest "$back") >/dev/null; then
    r FAIL "round-trip mismatch"; diff <(manifest "$src") <(manifest "$back") | head
    ssh $SSH_OPTS "$target" "rm -rf '$dest'"; continue; fi

  # --delete propagation
  mv "$src/to-delete.txt" "$work/"
  rsync "${RSYNC_OPTS[@]}" --delete -e "ssh $SSH_OPTS" "$src/" "$target:$dest/"
  if ssh $SSH_OPTS "$target" "test -e '$dest/to-delete.txt'"; then
    r FAIL "--delete not propagated"
  else
    r PASS "push ~64MB in ${secs}s (~$((64/secs)) MB/s) | remote: $rver"
  fi
  mv "$work/to-delete.txt" "$src/"
  ssh $SSH_OPTS "$target" "rm -rf '$dest'"
done 3< "$CONF"

echo; echo "From: $(hostname -s) | local: $(rsync --version | head -1)"
printf '%s\n' "${results[@]}"
echo "pass=$pass fail=$fail"
((fail == 0))
