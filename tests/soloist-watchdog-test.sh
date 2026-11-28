#!/usr/bin/env bash
# deploy/voice/soloist/soloist-watchdog.sh against stub commands: a fake soloist whose
# `ctl status` answers, fails, hangs or reports a logout ($SOLOIST_STATE), and a fake
# systemctl that records what it was asked and reports the service as active since
# $SOLOIST_SINCE. Checks that one failed check does not restart, that two in a row do,
# that a hang counts, that a healthy check clears the count, that nothing is checked while
# the service is inactive or just started, and that --dry-run restarts nothing. Nothing
# real is checked or restarted.
set -euo pipefail
cd "$(dirname "$0")/.."
script="$PWD/deploy/voice/soloist/soloist-watchdog.sh"
fails=0

# check <label> <command...>: the command is run as given; a non-zero exit is a failure.
check() {
  local label="$1"
  shift
  if ! "$@"; then
    echo "FAIL $label"
    fails=$((fails + 1))
  fi
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work/home"
export XDG_STATE_HOME="$work/state"
export SOLOIST_BIN="$work/stubs/soloist"
export SOLOIST_WATCHDOG_TIMEOUT_S=1
mkdir -p "$HOME" "$work/stubs"
count_file="$XDG_STATE_HOME/iris/soloist-watchdog-fails"
calls="$work/systemctl.calls"

cat >"$work/stubs/soloist" <<'EOF'
#!/usr/bin/env bash
[ "$1 $2" = "ctl status" ] || exit 2
case "${SOLOIST_STATE:-ok}" in
  ok) printf 'soloist: running (pid 1)\n  logged in: yes\n  active device: no\n' ;;
  loggedout) printf 'soloist: running (pid 1)\n  logged in: no\n  active device: no\n' ;;
  error) echo "soloist: not running" >&2; exit 1 ;;
  hang) exec sleep 30 ;;
esac
EOF
cat >"$work/stubs/systemctl" <<EOF
#!/usr/bin/env bash
echo "\$*" >>"$calls"
case "\$*" in
  *is-active*) [ "\${SOLOIST_ACTIVE:-1}" = 1 ] ;;
  *ActiveEnterTimestamp*) echo "@\${SOLOIST_SINCE:-0}" ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$work/stubs/soloist" "$work/stubs/systemctl"
export PATH="$work/stubs:$PATH"
long_ago=$(($(date +%s) - 3600))
export SOLOIST_SINCE="$long_ago"

run() { : >"$calls"; out=$("$script" "$@" 2>&1); }
restarts() { grep -c "restart soloist.service" "$calls" || true; }
count() { cat "$count_file" 2>/dev/null || echo 0; }

# 1. Healthy: no restart, no count.
SOLOIST_STATE=ok run
check "healthy is reported" grep -q "soloist ok" <<<"$out"
check "no restart when healthy" [ "$(restarts)" = 0 ]
check "no count when healthy" [ "$(count)" = 0 ]

# 2. One hang: counted, not restarted.
SOLOIST_STATE=hang run
check "a hang is a failed check" [ "$(count)" = 1 ]
check "a hang is named" grep -q "no answer" <<<"$out"
check "no restart after one failed check" [ "$(restarts)" = 0 ]

# 3. A healthy check clears the count.
SOLOIST_STATE=ok run
check "healthy clears the count" [ "$(count)" = 0 ]

# 4. Two hangs in a row: restarted, count cleared.
SOLOIST_STATE=hang run
SOLOIST_STATE=hang run
check "restart after two failed checks" [ "$(restarts)" = 1 ]
check "count cleared after the restart" [ "$(count)" = 0 ]

# 5. Logged out twice: restarted.
SOLOIST_STATE=loggedout run
SOLOIST_STATE=loggedout run
check "restart when logged out twice" [ "$(restarts)" = 1 ]
check "a logout is named" grep -q "not logged in" <<<"$out"

# 6. An error exit counts too.
SOLOIST_STATE=error run
check "an error exit is a failed check" [ "$(count)" = 1 ]
SOLOIST_STATE=ok run

# 7. Service inactive: nothing checked, a stale count cleared.
mkdir -p "$(dirname "$count_file")"
echo 1 >"$count_file"
SOLOIST_ACTIVE=0 SOLOIST_STATE=hang run
check "no restart while inactive" [ "$(restarts)" = 0 ]
check "count cleared while inactive" [ "$(count)" = 0 ]

# 8. Just started: nothing checked, even after many hangs.
for _ in 1 2 3; do SOLOIST_SINCE=$(date +%s) SOLOIST_STATE=hang run; done
check "no restart during the grace period" [ "$(restarts)" = 0 ]
check "no count during the grace period" [ "$(count)" = 0 ]

# 9. --dry-run: from no count, two hangs change nothing; one failed check short of a
#    restart, a hang says it would restart but does not, and the count stays.
SOLOIST_STATE=hang run --dry-run
SOLOIST_STATE=hang run --dry-run
check "dry run leaves the count alone" [ "$(count)" = 0 ]
echo 1 >"$count_file"
SOLOIST_STATE=hang run --dry-run
check "dry run restarts nothing" [ "$(restarts)" = 0 ]
check "dry run says what it would do" grep -q "dry run: would restart" <<<"$out"
check "dry run keeps the count" [ "$(count)" = 1 ]

# 10. An unknown flag is refused.
if "$script" --bogus >/dev/null 2>&1; then
  echo "FAIL unknown flag accepted"
  fails=$((fails + 1))
fi

if [ "$fails" -ne 0 ]; then
  echo "$fails check(s) failed"
  exit 1
fi
echo "soloist-watchdog ok"
