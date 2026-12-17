#!/usr/bin/env bash
# deploy/hermes/hermes-session-tidy against a fake `hermes` on PATH that records its argv.
# Checks the default run (one archive call per machine source with --include-open --yes, then
# the push and cron sources, which hold deliveries he reads, after 2d), the env overrides, that --dry-run passes --dry-run and never --yes,
# that a protected source in the override exits 2 and calls nothing, and that an unknown
# argument exits 2. Nothing real is archived.
set -euo pipefail
cd "$(dirname "$0")/.."
script="$PWD/deploy/hermes/hermes-session-tidy"
fails=0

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
mkdir -p "$work/bin"
cat >"$work/bin/hermes" <<'STUB'
#!/usr/bin/env bash
echo "$*" >>"$STUB_LOG"
STUB
chmod +x "$work/bin/hermes"
export STUB_LOG="$work/argv.log"
tidy() { : >"$STUB_LOG"; env PATH="$work/bin:$PATH" "$script" "$@"; }

log_is() { [[ "$(cat "$STUB_LOG")" == "$1" ]]; }

tidy
expected="sessions archive --source api_server --older-than 30m --include-open --yes
sessions archive --source oneshot --older-than 30m --include-open --yes
sessions archive --source a2a --older-than 30m --include-open --yes
sessions archive --source tool --older-than 30m --include-open --yes
sessions archive --source push --older-than 2d --include-open --yes
sessions archive --source cron --older-than 2d --include-open --yes"
check "default calls" log_is "$expected"

tidy --dry-run
check "dry-run passes --dry-run" grep -q -- '--dry-run' "$STUB_LOG"
no_yes() { ! grep -q -- '--yes' "$STUB_LOG"; }
check "dry-run never passes --yes" no_yes
check "dry-run still one call per source" test "$(wc -l <"$STUB_LOG")" -eq 6

HERMES_SESSION_TIDY_IDLE=1h HERMES_SESSION_TIDY_SOURCES="api_server" HERMES_SESSION_TIDY_DELIVERY_IDLE=5d tidy
check "env overrides" log_is "sessions archive --source api_server --older-than 1h --include-open --yes
sessions archive --source push --older-than 5d --include-open --yes
sessions archive --source cron --older-than 5d --include-open --yes"

for bad in matrix ios android gui web desktop cli tui; do
  rc=0
  HERMES_SESSION_TIDY_SOURCES="tool $bad" tidy 2>/dev/null || rc=$?
  check "forbidden $bad exits 2" test "$rc" -eq 2
  check "forbidden $bad calls nothing" test ! -s "$STUB_LOG"
done

rc=0
tidy --nope 2>/dev/null || rc=$?
check "unknown argument exits 2" test "$rc" -eq 2
check "help exits 0" tidy --help >/dev/null

[[ $fails -eq 0 ]] || exit 1
echo "hermes-session-tidy ok"
