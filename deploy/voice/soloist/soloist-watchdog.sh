#!/usr/bin/env bash
# Restart Spotify Soloist when it stops answering. After a Wi-Fi drop on 2026-11-15 the
# daemon stayed alive but deadlocked: `soloist ctl status` hung, Spotify dropped the "Iris"
# device, and Restart=on-failure never fired because the process did not exit.
# soloist-watchdog.timer runs this every 2 minutes. Each run asks `soloist ctl status`
# (bounded by a timeout); a run where it fails, hangs or reports "logged in: no" is a failed
# check, and FAILS failed checks in a row restart soloist.service. A healthy check clears the
# count. Nothing is checked while the service is not active or during GRACE_S after it
# started, so a fresh start has time to log in.
set -euo pipefail

bin="${SOLOIST_BIN:-$HOME/.local/bin/soloist}"
fails_needed="${SOLOIST_WATCHDOG_FAILS:-2}"
grace_s="${SOLOIST_WATCHDOG_GRACE_S:-90}"
timeout_s="${SOLOIST_WATCHDOG_TIMEOUT_S:-10}"
# Holds the number of failed checks in a row.
count_file="${XDG_STATE_HOME:-$HOME/.local/state}/iris/soloist-watchdog-fails"

usage() {
  cat <<'USAGE'
usage: soloist-watchdog [--dry-run] [--help]

  --dry-run   check and report, never restart and never change the failure count
  --help      show this text

Asks `soloist ctl status`; after SOLOIST_WATCHDOG_FAILS (default 2) failed checks in a
row (no answer within SOLOIST_WATCHDOG_TIMEOUT_S, default 10 s, an error, or
"logged in: no"), restarts soloist.service. Skips the check while the service is not
active or started less than SOLOIST_WATCHDOG_GRACE_S (default 90) seconds ago.
USAGE
}

dry=0
case "${1:-}" in
  --dry-run) dry=1 ;;
  -h | --help)
    usage
    exit 0
    ;;
  "") ;;
  *)
    usage >&2
    exit 2
    ;;
esac

set_count() {
  [ "$dry" -eq 1 ] && return 0
  if [ "$1" -eq 0 ]; then
    rm -f "$count_file"
  else
    mkdir -p "$(dirname "$count_file")"
    echo "$1" >"$count_file"
  fi
}

if ! systemctl --user is-active --quiet soloist.service; then
  set_count 0
  echo "soloist.service is not active; nothing to check"
  exit 0
fi

started=$(systemctl --user show -p ActiveEnterTimestamp --value soloist.service)
started_s=$(date -d "$started" +%s 2>/dev/null || echo 0)
age=$(($(date +%s) - started_s))
if [ "$age" -lt "$grace_s" ]; then
  echo "soloist.service started ${age}s ago; checking from ${grace_s}s"
  exit 0
fi

status=""
rc=0
status=$(timeout "$timeout_s" "$bin" ctl status 2>&1) || rc=$?
if [ "$rc" -eq 0 ] && grep -q "logged in: yes" <<<"$status"; then
  set_count 0
  echo "soloist ok"
  exit 0
fi
if [ "$rc" -eq 124 ]; then
  why="no answer from soloist ctl status within ${timeout_s}s"
elif [ "$rc" -ne 0 ]; then
  why="soloist ctl status exited $rc"
else
  why="soloist is not logged in"
fi

count=$(cat "$count_file" 2>/dev/null || echo 0)
case "$count" in '' | *[!0-9]*) count=0 ;; esac
count=$((count + 1))
if [ "$count" -lt "$fails_needed" ]; then
  set_count "$count"
  echo "check failed ($count of $fails_needed): $why"
  exit 0
fi
if [ "$dry" -eq 1 ]; then
  echo "dry run: would restart soloist.service ($why)"
  exit 0
fi
echo "restarting soloist.service after $count failed checks: $why"
set_count 0
systemctl --user restart soloist.service
