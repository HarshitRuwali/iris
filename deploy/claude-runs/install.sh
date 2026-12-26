#!/usr/bin/env bash
# Install iris-claude-runs for the current user from this checkout.
#
# Creates the service's virtual environment, installs the pinned and hash-checked
# requirements into it, copies the service and its launcher and unit into place, creates the
# bearer token file when it is missing, and reloads systemd. It installs no system package,
# creates no Anthropic key, and never enables, starts or restarts a service unless --restart
# is given. See services/iris-claude-runs/README.md.
set -euo pipefail

usage() {
  cat <<'USAGE'
usage: deploy/claude-runs/install.sh [--dry-run] [--with-sdk] [--restart] [--help]

  --dry-run   print every command instead of running it
  --with-sdk  also install the Claude Agent SDK, for IRIS_RUNS_ENGINE=sdk
  --restart   restart iris-claude-runs after installing (it must be enabled or running)
  --help      show this text

Installs, for the current user:
  ~/.local/share/iris/claude-runs/venv/        (a virtual environment, the requirements with hashes)
  ~/.local/share/iris/claude-runs/lib/         (services/iris-claude-runs/iris_claude_runs/)
  ~/.local/bin/iris-claude-runs                (deploy/claude-runs/iris-claude-runs, the launcher)
  ~/.config/systemd/user/iris-claude-runs.service
  ~/.config/iris/claude-runs.env               (the bearer token, created only when missing, mode 0600)
USAGE
}

dry=0
restart=0
requirements="requirements-native.txt"
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=1 ;;
    --restart) restart=1 ;;
    --with-sdk) requirements="requirements.txt" ;;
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
base="${IRIS_CLAUDE_RUNS_DIR:-$HOME/.local/share/iris/claude-runs}"
bin_dir="$HOME/.local/bin"
unit_dir="$HOME/.config/systemd/user"
src="$root/services/iris-claude-runs"

run() {
  if [ "$dry" -eq 1 ]; then
    echo "+ $*"
  else
    "$@"
  fi
}

need() {
  if [ "$dry" -eq 0 ] && ! command -v "$1" >/dev/null 2>&1; then
    echo "missing required command: $1" >&2
    exit 1
  fi
}

need systemctl
need install
need python3

# The environment: uv when it is on PATH (a user tool, nothing system-wide), else venv + pip.
# Either way the install refuses a package whose hash is not in the requirements file.
run mkdir -p "$base"
if command -v uv >/dev/null 2>&1; then
  run uv venv --quiet --allow-existing --python python3 "$base/venv"
  run uv pip install --quiet --python "$base/venv/bin/python" --require-hashes --no-deps -r "$src/$requirements"
else
  run python3 -m venv "$base/venv"
  run "$base/venv/bin/python" -m pip install --quiet --require-hashes --no-deps -r "$src/$requirements"
fi

run rm -rf "$base/lib"
run mkdir -p "$base/lib"
run cp -r "$src/iris_claude_runs" "$base/lib/iris_claude_runs"
run find "$base/lib" -name __pycache__ -type d -prune -exec rm -rf {} +
run install -d -m 0700 "$base"
run install -d "$bin_dir" "$unit_dir"
run install -m 0755 "$root/deploy/claude-runs/iris-claude-runs" "$bin_dir/iris-claude-runs"
run install -m 0644 "$root/deploy/claude-runs/iris-claude-runs.service" "$unit_dir/iris-claude-runs.service"
run "$bin_dir/iris-claude-runs" --init-token
run systemctl --user daemon-reload
if [ "$restart" -eq 1 ]; then
  run systemctl --user restart iris-claude-runs
fi

cat <<'NEXT'

Installed. Not started, not enabled. Next:
  1. Put an Anthropic API key in ~/.config/iris/anthropic.key (mode 0600, one line).
     This install never creates or asks for one.
  2. iris-claude-runs --check                      validate the settings, key, plugins
  3. systemctl --user enable --now iris-claude-runs
  4. Set IRIS_AGENT=claude in ~/.config/iris/env and restart iris-voice-relay.
     To go back, remove that line and restart the relay.
NEXT
