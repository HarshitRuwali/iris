#!/usr/bin/env bash
# Soloist's unit waits for the network before it starts: at boot the user manager starts before
# the network is up, and a Soloist started then stays logged out without ever failing. The wait
# must be bounded, and the start timeout must be longer than the wait.
set -u
cd "$(dirname "$0")/.." || exit 1
unit=${SOLOIST_UNIT:-deploy/voice/soloist/soloist.service}
fail() { echo "FAIL: $*"; exit 1; }

pre=$(grep -E '^ExecStartPre=' "$unit") || fail "$unit has no ExecStartPre"
case "$pre" in *"getent hosts"*) ;; *) fail "ExecStartPre does not wait for a name to resolve" ;; esac
tries=$(printf '%s\n' "$pre" | sed -nE 's/.*seq ([0-9]+).*/\1/p')
pause=$(printf '%s\n' "$pre" | sed -nE 's/.*sleep ([0-9]+).*/\1/p')
[ -n "$tries" ] && [ -n "$pause" ] || fail "the wait is not a counted loop with a sleep"
limit=$(sed -nE 's/^TimeoutStartSec=([0-9]+)$/\1/p' "$unit")
[ -n "$limit" ] || fail "$unit sets no TimeoutStartSec in seconds"
[ "$limit" -gt $((tries * pause)) ] || fail "TimeoutStartSec ($limit s) is not longer than the wait ($((tries * pause)) s)"
echo "ok: soloist waits at most $((tries * pause)) s for the network, inside a start timeout of $limit s"
