#!/usr/bin/env bash
# The listener unmutes the microphone only through MIC_UNMUTE_CMD (its one shell command, see
# docs/invariants.md), so a unit that never sets it never unmutes a mute set on purpose. This
# fails when an uncommented line of an iris-listen unit names MIC_UNMUTE_CMD.
set -u
cd "$(dirname "$0")/.." || exit 1
fail=0
units=$(git ls-files 'deploy/**/iris-listen*.service' 'deploy/**/iris-listen*.conf')
[ -n "$units" ] || { echo "FAIL: no iris-listen unit found"; exit 1; }
for unit in $units; do
  if grep -nE '^[[:space:]]*[^#[:space:]].*MIC_UNMUTE_CMD' "$unit"; then
    echo "FAIL: $unit sets MIC_UNMUTE_CMD"
    fail=1
  fi
done
[ "$fail" -eq 0 ] && echo "ok: no iris-listen unit sets MIC_UNMUTE_CMD"
exit "$fail"
