#!/usr/bin/env bash
# Install iris-app for the current user from this checkout: copies the program, its launcher
# and its unit, and reloads systemd. It enables, starts and publishes nothing unless --restart
# is given. See services/iris-app/README.md.
set -euo pipefail

usage() {
  cat <<'USAGE'
usage: deploy/app/install.sh [--dry-run] [--restart] [--help]

  --dry-run   print every command instead of running it
  --restart   restart iris-app after installing (it must be enabled or running)
  --help      show this text

Installs, for the current user:
  ~/.local/share/iris/app-lib/iris_app/    (services/iris-app/iris_app/)
  ~/.local/bin/iris-app                    (deploy/app/iris-app, the launcher)
  ~/.config/systemd/user/iris-app.service
USAGE
}

dry=0
restart=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=1 ;;
    --restart) restart=1 ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      echo "unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

root="$(cd "$(dirname "$0")/../.." && pwd)"
lib="$HOME/.local/share/iris/app-lib"

run() {
  if [ "$dry" -eq 1 ]; then
    echo "+ $*"
  else
    "$@"
  fi
}

for tool in systemctl python3 openssl; do
  if [ "$dry" -eq 0 ] && ! command -v "$tool" >/dev/null 2>&1; then
    echo "missing required command: $tool" >&2
    exit 1
  fi
done

run rm -rf "$lib"
run mkdir -p "$lib" "$HOME/.local/bin" "$HOME/.config/systemd/user"
run cp -r "$root/services/iris-app/iris_app" "$lib/iris_app"
run install -m 0755 "$root/deploy/app/iris-app" "$HOME/.local/bin/iris-app"
run install -m 0644 "$root/deploy/app/iris-app.service" "$HOME/.config/systemd/user/iris-app.service"
run systemctl --user daemon-reload
if [ "$restart" -eq 1 ]; then
  run systemctl --user restart iris-app
fi

[ "$restart" -eq 1 ] && exit 0

cat <<'NEXT'

Installed. If iris-app is running already, restart it now (systemctl --user restart iris-app):
until then the old program serves the new page. The first time:
  1. iris-app --check                              the agent (iris-claude-runs) must answer
  2. systemctl --user enable --now iris-app
  3. tailscale serve --bg --https=8443 http://127.0.0.1:8664
  4. On the phone: open https://<this machine>.<tailnet>.ts.net:8443, Share, Add to Home
     Screen, and open Iris from there.
  5. iris-app --pair                               type the code into the phone
NEXT
