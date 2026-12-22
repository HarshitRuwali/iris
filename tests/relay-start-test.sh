#!/usr/bin/env bash
# deploy/voice/iris-relay-start.sh with fake relays and a fake iris-matrix-send in a sandboxed HOME,
# and a loop that does what systemd does with the unit: start, ExecStopPost with $SERVICE_RESULT,
# start again after a failure. Checks that a crash loop of the Rust relay ends at the Python relay,
# with one journal line and one notice, that it never goes back by itself, that a stop by hand and
# old failures do not count, that --reset tries again, and that the commands are the units' own.
# Nothing real is started or posted.
set -euo pipefail
cd "$(dirname "$0")/.."
repo=$PWD
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work/home" XDG_STATE_HOME="$work/state" XDG_DATA_HOME="$work/data"
bin=$HOME/.local/bin
state=$XDG_STATE_HOME/iris
runs=$work/runs journal=$work/journal posts=$work/posts
fails=0

fail() {
  echo "FAIL $*"
  fails=$((fails + 1))
}

is() { # is <label> <expected> <actual>
  [ "$2" = "$3" ] || fail "$1: expected '$2', got '$3'"
}

# Fake relays that note which one ran and end as told; the script itself, with no wait in it.
fresh() {
  rm -rf "$HOME" "$XDG_STATE_HOME" "$XDG_DATA_HOME"
  mkdir -p "$bin" "$XDG_DATA_HOME/iris"
  echo '!room:example.org' >"$XDG_DATA_HOME/iris/voice-notes-room"
  : >"$runs"
  : >"$journal"
  : >"$posts"
  sed 's/^NOTICE_WAIT_S=.*/NOTICE_WAIT_S=0/' "$repo/deploy/voice/iris-relay-start.sh" >"$bin/iris-relay-start"
  # shellcheck disable=SC2016  # expanded by the fakes, not here
  printf '#!/bin/sh\necho "rust $*" >>"%s"\nexit "${RUST_EXIT:-0}"\n' "$runs" >"$bin/iris-relay-live"
  printf 'import os, sys\nopen("%s", "a").write("python\\n")\nsys.exit(int(os.environ.get("PYTHON_EXIT", "0")))\n' "$runs" >"$bin/iris-voice-relay"
  # shellcheck disable=SC2016
  printf '#!/bin/sh\n{ echo "$*"; cat; } >>"%s"\nexit "${SEND_EXIT:-0}"\n' "$posts" >"$bin/iris-matrix-send"
  chmod +x "$bin"/iris-relay-* "$bin/iris-matrix-send"
}

# unit <times>: what systemd does with Restart=on-failure, at most <times> starts.
unit() {
  local n code result
  for ((n = 0; n < $1; n++)); do
    code=0
    "$bin/iris-relay-start" >>"$journal" 2>&1 || code=$?
    result=success
    [ "$code" -eq 0 ] || result=exit-code
    SERVICE_RESULT=$result "$bin/iris-relay-start" --ended >>"$journal" 2>&1 || fail "--ended failed"
    [ "$code" -ne 0 ] || return 0
  done
}

ran() { tr '\n' ' ' <"$runs"; }

# The notice is posted beside the relay: wait for it.
posted() {
  local try
  for ((try = 0; try < 100; try++)); do
    [ -e "$state/relay-start-notice" ] || break
    sleep 0.05
  done
  grep -c 'Rust voice relay failed' "$posts" || true
}

# 1. A working relay is the Rust one, and an end without a failure counts for nothing.
fresh
for _ in 1 2 3 4 5; do unit 1; done
is "a stop by hand is no failure" "rust --serve rust --serve rust --serve rust --serve rust --serve " "$(ran)"
is "nothing is counted for a relay that works" "# when the Rust relay failed" "$(cat "$state"/*)"

# 2. A crash loop ends at the Python relay, which stays.
fresh
RUST_EXIT=1 unit 9
is "three failures, then Python" "rust --serve rust --serve rust --serve python " "$(ran)"
is "one line in the journal" 1 "$(wc -l <"$journal")"
is "one notice" 1 "$(posted)"
grep -q -- '^-q --to matrix:!room:example.org --text-only -$' "$posts" || fail "the notice goes to the voice notes room: $(cat "$posts")"
: >"$runs"
for _ in 1 2 3; do unit 1; done
is "it never goes back by itself" "python python python " "$(ran)"

# 3. The Python relay failing too does not start the Rust one, nor say anything again.
: >"$runs"
PYTHON_EXIT=1 unit 6
is "no flapping when both fail" "python python python python python python " "$(ran)"
is "still one line in the journal" 1 "$(wc -l <"$journal")"
is "still one notice" 1 "$(posted)"

# 4. --reset tries the Rust relay again, with a new count.
: >"$runs"
"$bin/iris-relay-start" --reset
RUST_EXIT=1 unit 2
is "after a reset the count starts again" "rust --serve rust --serve " "$(ran)"

# 5. Failures far apart do not add up; damaged and future times count for nothing.
fresh
mkdir -p "$state"
now=$(date +%s)
printf '%s\n' $((now - 301)) $((now - 400)) $((now + 5000)) 'x y' '' >"$state/relay-start-failures"
RUST_EXIT=1 unit 2
is "old failures are forgotten" "rust --serve rust --serve " "$(ran)"
RUST_EXIT=1 unit 2
is "recent ones add up" "rust --serve rust --serve rust --serve python " "$(ran)"

# 6. A binary that is missing is a failure like any other.
fresh
rm "$bin/iris-relay-live"
unit 5
is "a missing binary returns too" "python " "$(ran)"

# 7. A notice that cannot be posted is tried a few times, then left; the relay runs all the same.
fresh
SEND_EXIT=1 RUST_EXIT=1 unit 5
is "a relay with no gateway" "rust --serve rust --serve rust --serve python " "$(ran)"
is "a notice is tried five times" 5 "$(posted)"

# 8. A count that cannot be kept must not mean a Rust relay that crashes for ever: the Python one runs.
fresh
: >"$XDG_STATE_HOME" # no folder can be made there, whoever runs this test
RUST_EXIT=1 unit 5
is "a state folder that cannot be made" "python " "$(ran)"
is "one line says why" 1 "$(grep -c 'failures cannot be counted' "$journal")"
fresh
RUST_EXIT=1 unit 2
ln -s /dev/full "$state/relay-start-failures.new"
RUST_EXIT=1 unit 5
is "a disk that fills up after two failures" "rust --serve rust --serve python " "$(ran)"
fresh
RUST_EXIT=1 unit 4
rm -rf "$state"
: >"$XDG_STATE_HOME/iris"
: >"$runs"
unit 2
is "a return whose record cannot be read" "python " "$(ran)"
fresh
mkdir -p "$state"
mkdir "$state/relay-start-failures" # a count that cannot be read
RUST_EXIT=1 unit 9
is "a count that cannot be read" "python" "$(ran | tail -c 7 | tr -d ' ')"

# 9. The commands are the units' own, and the switch counts the ends.
script=deploy/voice/iris-relay-start.sh
# shellcheck disable=SC2016  # the script's own text
want=$(sed -n 's|^ExecStart=\(.*\)%h/.local/bin/\(.*\)$|exec \1"$bin/\2"|p' deploy/voice/iris-voice-relay.service)
{ [ -n "$want" ] && grep -qF -- "$want" "$script"; } || fail "the Python relay is not started as in its unit: $want"
grep -qx 'ExecStart=%h/.local/bin/iris-relay-start' deploy/voice/iris-voice-relay-rust.conf || fail "the switch runs iris-relay-start"
grep -qx 'ExecStopPost=%h/.local/bin/iris-relay-start --ended' deploy/voice/iris-voice-relay-rust.conf || fail "the switch counts the ends"

# 10. Usage.
grep -q -- '--reset' <<<"$("$bin/iris-relay-start" --help)" || fail "--help names --reset"
rc=0
"$bin/iris-relay-start" --nope 2>/dev/null || rc=$?
is "an unknown option" 2 "$rc"

[ "$fails" -eq 0 ] || exit 1
echo "relay-start-test: ok"
