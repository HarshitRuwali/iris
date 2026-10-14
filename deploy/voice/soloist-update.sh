#!/usr/bin/env bash
# Keep Spotify Soloist current: Soloist builds stop working 90 days after their build
# date (exit code 10). Downloads the latest x86_64 build from Spotify's CDN, installs it
# to ~/.local/bin/soloist when its version differs from the installed one, and restarts
# soloist.service if it is running. Run weekly by soloist-update.timer.
set -euo pipefail

url=https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz
bin="$HOME/.local/bin/soloist"

usage() {
  cat <<'USAGE'
usage: soloist-update [--dry-run] [--help]

  --dry-run   download and compare versions, change nothing
  --help      show this text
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

work=$(mktemp -d -p "${XDG_CACHE_HOME:-$HOME/.cache}")
trap 'rm -rf "$work"' EXIT
curl --fail --location --silent --show-error -o "$work/soloist.tar.gz" "$url"
tar -xzf "$work/soloist.tar.gz" -C "$work" soloist
new=$("$work/soloist" --version)
old=$("$bin" --version 2>/dev/null || echo "none")
echo "installed: $old"
echo "latest:    $new"
if [ "$new" = "$old" ]; then
  echo "up to date"
  exit 0
fi
if [ "$dry" -eq 1 ]; then
  echo "dry run: would install the latest build and restart soloist if it runs"
  exit 0
fi
install -m 0755 "$work/soloist" "$bin"
if systemctl --user is-active --quiet soloist.service; then
  systemctl --user restart soloist.service
  echo "installed and restarted soloist"
else
  echo "installed (soloist.service is not running)"
fi
