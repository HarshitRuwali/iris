#!/usr/bin/env bash
# Keep Spotify Soloist current: Soloist builds stop working 90 days after their build
# date (exit code 10). Downloads the latest x86_64 build from Spotify's CDN, installs it
# to ~/.local/bin/soloist when its version differs from the installed one, and restarts
# soloist.service so it runs the new build, but never while a track is playing: the
# restart is noted as pending and done by a later run (soloist-update.timer runs daily)
# once nothing plays. An unconditional restart cut a song at midnight on 2026-10-19.
set -euo pipefail

url=https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz
bin="$HOME/.local/bin/soloist"
# Exists while a restart waits for playback to stop.
pending="${XDG_STATE_HOME:-$HOME/.local/state}/iris/soloist-restart-pending"

usage() {
  cat <<'USAGE'
usage: soloist-update [--dry-run] [--help]

  --dry-run   download and compare versions, change nothing
  --help      show this text

Installs the latest build when its version differs from the installed one, then restarts
soloist.service unless a track is playing; then the restart is left pending and a later
run does it once nothing plays.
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

# True when Soloist reports a playing track: the second line of `soloist ctl now` starts
# with the state ("playing | 0:12 / 3:40 | vol 50%"); no second line means nothing loaded.
# Bounded to 5 s: a hung client must not hang this oneshot unit, which has no start timeout.
# Asked before any install, so the installed client still matches the running daemon.
playing() {
  local state
  state=$(timeout 5 "$bin" ctl now 2>/dev/null | sed -n '2p' | cut -d'|' -f1 | tr -d ' ')
  [ "$state" = "playing" ]
}

# Restart soloist.service now, or leave it pending while a track plays. `$1` is "playing"
# or "idle", decided before the install.
restart_when_idle() {
  if ! systemctl --user is-active --quiet soloist.service; then
    rm -f "$pending"
    echo "soloist.service is not running; nothing to restart"
    return 0
  fi
  if [ "$1" = playing ]; then
    mkdir -p "$(dirname "$pending")"
    touch "$pending"
    echo "restart deferred: a track is playing; the next run restarts soloist"
    return 0
  fi
  systemctl --user restart soloist.service
  rm -f "$pending"
  echo "restarted soloist"
}

work=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}")
trap 'rm -rf "$work"' EXIT
curl --fail --location --silent --show-error -o "$work/soloist.tar.gz" "$url"
tar -xzf "$work/soloist.tar.gz" -C "$work" soloist
new=$("$work/soloist" --version)
old=$("$bin" --version 2>/dev/null || echo "none")
echo "installed: $old"
echo "latest:    $new"
state=idle
if playing; then
  state=playing
fi
if [ "$new" = "$old" ]; then
  echo "up to date"
  if [ "$dry" -eq 0 ] && [ -e "$pending" ]; then
    restart_when_idle "$state"
  fi
  exit 0
fi
if [ "$dry" -eq 1 ]; then
  echo "dry run: would install the latest build and restart soloist once nothing is playing"
  exit 0
fi
install -m 0755 "$work/soloist" "$bin"
echo "installed"
restart_when_idle "$state"
