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
# restarts, reboots and installs, until --reset, so the two relays never take turns. While the count
# cannot be kept, on a full disk for one, a crash loop could not be told, so the Python relay runs.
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

# The failures that still count.
recent_failures() {
  local now at
  now=$(date +%s)
  if [ -f "$failures" ] && [ -r "$failures" ]; then
    while read -r at; do
      if [[ $at =~ ^[0-9]{1,12}$ ]] && ((at <= now && now - at < WINDOW_S)); then echo "$at"; fi
    done <"$failures"
  fi
}

# Write the count anew: the recent failures and those given. It holds a line of text in any case, so
# a full disk is found out with nothing to count too.
keep_count() {
  {
    mkdir -p "$state" &&
      { echo "# when the Rust relay failed" && recent_failures && printf '%s' "$@"; } >"$failures.new" &&
      mv -fT "$failures.new" "$failures"
  } 2>/dev/null
}

start() {
  if [ ! -e "$returned" ]; then
    if keep_count; then exec "$bin/iris-relay-live" --serve; fi
    echo "iris-relay-start: $state cannot be written, so failures cannot be counted: the Python relay runs"
  fi
  # beside the relay, never in its way
  [ ! -e "$notice" ] || post_notice &
  # the same command as in iris-voice-relay.service
  exec /usr/bin/python3 -u "$bin/iris-voice-relay"
}

ended() {
  # a failure of the Python relay changes nothing: there is nowhere else to go
  [ "${SERVICE_RESULT:-success}" != success ] && [ ! -e "$returned" ] || return 0
  if ! keep_count "$(date +%s)"$'\n'; then
    echo "iris-relay-start: a failure could not be counted in $state"
    return 0
  fi
  [ "$(recent_failures | wc -l)" -ge "$FAILURES" ] || return 0
  # without its record the return would not last: the next start finds out that it cannot be kept
  { mkdir -p "$state" && : >"$returned"; } 2>/dev/null || return 0
  { echo "The Rust voice relay failed $FAILURES times in a few minutes, so the Python relay runs again. It stays that way until: iris-relay-start --reset" >"$notice"; } 2>/dev/null || rm -f "$notice"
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
