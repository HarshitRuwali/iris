#!/usr/bin/env bash
# Install the T3 digest: the collector, its alias table, the systemd unit and timer, and the
# Hermes skill that reads the result. Copies only; it enables nothing unless asked.
#
#   ~/.local/bin/t3-digest                      hermes/jobs/t3-digest/t3_digest.py
#   ~/.local/share/iris/t3-digest/aliases.json  hermes/jobs/t3-digest/aliases.json (shipped table)
#   ~/.config/systemd/user/t3-digest.{service,timer}
#   ~/.hermes/skills/t3-status/SKILL.md         hermes/skills/t3-status/SKILL.md
#
# Safe to run again (a file is replaced only when it differs). Walkthrough:
# hermes/jobs/t3-digest/README.md. deploy/voice/install.sh runs this script too.
set -eu

usage() {
  cat <<'USAGE'
Usage: install-t3-digest.sh [--dry-run] [--enable]

  --dry-run  change nothing, say what would change
  --enable   also enable and start t3-digest.timer (it does not restart the gateway or any
             voice service; Hermes may need a gateway restart to see the new skill)
  -h, --help show this help
USAGE
}

dry=0
enable=0
while (($# > 0)); do
  case "$1" in
    --dry-run) dry=1 ;;
    --enable) enable=1 ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
  shift
done

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
bin_dir="$HOME/.local/bin"
share_dir="$HOME/.local/share/iris/t3-digest"
unit_dir="$HOME/.config/systemd/user"
skill_dir="${HERMES_HOME:-$HOME/.hermes}/skills/t3-status"
changed=0
same=0

# put MODE SRC DST: copy SRC to DST unless DST already has the same content and mode.
put() {
  local mode=$1 src=$2 dst=$3
  if [[ -f $dst && ! -L $dst ]] && cmp -s "$src" "$dst" && [[ "$(stat -c %a "$dst")" == "${mode#0}" ]]; then
    same=$((same + 1))
    return 0
  fi
  changed=$((changed + 1))
  if ((dry)); then
    echo "  would copy  $dst"
    return 0
  fi
  install -d -m 0755 "$(dirname "$dst")"
  install -m "$mode" "$src" "$dst"
  echo "  copied      $dst"
}

((dry)) && echo "dry run: nothing will be changed"

put 0755 "$root/hermes/jobs/t3-digest/t3_digest.py" "$bin_dir/t3-digest"
put 0644 "$root/hermes/jobs/t3-digest/aliases.json" "$share_dir/aliases.json"
put 0644 "$root/deploy/hermes/t3-digest.service" "$unit_dir/t3-digest.service"
put 0644 "$root/deploy/hermes/t3-digest.timer" "$unit_dir/t3-digest.timer"
put 0644 "$root/hermes/skills/t3-status/SKILL.md" "$skill_dir/SKILL.md"

if ((dry)); then
  echo "dry run: $changed would change, $same already current"
  exit 0
fi

# Refuse to enable units systemd cannot load.
systemd-analyze --user verify "$unit_dir/t3-digest.service" "$unit_dir/t3-digest.timer"
systemctl --user daemon-reload
if ((enable)); then
  systemctl --user enable --now t3-digest.timer
fi
echo "done: $changed changed, $same already current"
