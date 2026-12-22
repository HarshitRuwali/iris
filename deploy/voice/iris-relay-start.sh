#!/usr/bin/env bash
# Start the voice relay while the switch to the Rust one is on (docs/voice/relay-switch.md), and
# return to the Python relay when the Rust one keeps failing. Installed as
# ~/.local/bin/iris-relay-start; the drop-in deploy/voice/iris-voice-relay-rust.conf runs it.
#
# usage: iris-relay-start            become the relay: the Rust one, or the Python one after a return
#        iris-relay-start --ended    after the relay ended: count a failure (systemd's ExecStopPost)
#        iris-relay-start --reset    forget the failures and the return: try the Rust relay again
#        iris-relay-start -h|--help  this text
#
# A failure is an end systemd calls one: a crash, an exit status other than 0, a time limit. A stop
# or a restart by hand is none. After FAILURES of them within WINDOW_S seconds it returns to the
# Python relay: one line in the journal, one notice in the voice notes room. The return stays, over
# restarts, reboots and installs, until --reset, so the two relays never take turns.
set -euo pipefail

FAILURES=3
WINDOW_S=300
NOTICE_TRIES=5
NOTICE_WAIT_S=60

bin="$HOME/.local/bin"
state="${XDG_STATE_HOME:-$HOME/.local/state}/iris"
failures="$state/relay-start-failures"   # the time of each recent failure, one per line
returned="$state/relay-start-returned"   # there while the Python relay is the one to run
notice="$state/relay-start-notice"       # the notice, until it was posted

# Post the notice, a few times over some minutes: the gateway that posts it may be starting too.
post_notice() {
  local room target=matrix try
  room=$(tr -d '[:space:]' 2>/dev/null <"${XDG_DATA_HOME:-$HOME/.local/share}/iris/voice-notes-room" || true)
  [ -z "$room" ] || target="matrix:$room"
  for ((try = 1; try <= NOTICE_TRIES; try++)); do
    if timeout 130 "$bin/iris-matrix-send" -q --to "$target" --text-only - <"$notice" >/dev/null 2>&1; then
      rm -f "$notice"
      return
    fi
    sleep "$NOTICE_WAIT_S"
  done
  rm -f "$notice"
}

start() {
  [ -e "$returned" ] || exec "$bin/iris-relay-live" --serve
  # beside the relay, never in its way
  [ ! -e "$notice" ] || post_notice &
  # the same command as in iris-voice-relay.service
  exec /usr/bin/python3 -u "$bin/iris-voice-relay"
}

# The failures that still count, with the one of now.
recent_failures() {
  local now at
  now=$(date +%s)
  if [ -e "$failures" ]; then
    while read -r at; do
      [[ $at =~ ^[0-9]{1,12}$ ]] && ((at <= now && now - at < WINDOW_S)) && echo "$at"
    done <"$failures"
  fi
  echo "$now"
}

ended() {
  # a failure of the Python relay changes nothing: there is nowhere else to go
  [ "${SERVICE_RESULT:-success}" != success ] && [ ! -e "$returned" ] || return 0
  mkdir -p "$state"
  local recent
  recent=$(recent_failures)
  printf '%s\n' "$recent" >"$failures.new"
  mv -f "$failures.new" "$failures"
  [ "$(wc -l <"$failures")" -ge "$FAILURES" ] || return 0
  echo "The Rust voice relay failed $FAILURES times in a few minutes, so the Python relay runs again. It stays that way until: iris-relay-start --reset" >"$notice"
  : >"$returned"
  rm -f "$failures"
  echo "iris-relay-start: the Rust relay failed $FAILURES times within $WINDOW_S s: back to the Python relay until iris-relay-start --reset"
}

case "$#:${1:-}" in
  0:) start ;;
  1:--ended) ended ;;
  1:--reset) rm -f "$failures" "$returned" "$notice" ;;
  1:-h | 1:--help) sed -n '/^# usage:/,/^set /{/^set /d;s/^# \{0,1\}//;p}' "$0" ;;
  *)
    echo "usage: iris-relay-start [--ended | --reset | --help]" >&2
    exit 2
    ;;
esac
