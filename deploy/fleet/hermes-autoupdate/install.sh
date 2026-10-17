#!/usr/bin/env bash
# Install hermes-autoupdate on THIS host: the script, its systemd user units and,
# on the box, deny_test.py. Run it from a copy of this directory as the user that
# owns the Hermes install. Details: README.md next to this file.
set -eu

usage() {
  cat <<'USAGE'
Usage: install.sh --role worker|box [--no-enable]

  --role worker|box   which host this is; picks the timer and the checks
  --no-enable         install the files and reload systemd, but leave the timer off
  -h, --help          show this help
USAGE
}

role=""
enable=1
while (($# > 0)); do
  case "$1" in
    --role)
      [[ $# -ge 2 ]] || { usage >&2; exit 2; }
      role=$2
      shift 2
      ;;
    --no-enable)
      enable=0
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
done
[[ $role == worker || $role == box ]] || { usage >&2; exit 2; }

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
units="$HOME/.config/systemd/user"
timer="hermes-autoupdate-$role.timer"

install -d -m 0755 "$HOME/.local/bin" "$units"
install -m 0755 "$here/hermes-autoupdate" "$HOME/.local/bin/hermes-autoupdate"
if [[ $role == box ]]; then
  install -d -m 0755 "$HOME/.local/share/hermes-autoupdate"
  install -m 0644 "$here/deny_test.py" "$HOME/.local/share/hermes-autoupdate/deny_test.py"
fi
install -m 0644 "$here/hermes-autoupdate@.service" "$units/hermes-autoupdate@.service"
install -m 0644 "$here/$timer" "$units/$timer"

# Refuse to enable units systemd cannot load (a bad OnCalendar included).
systemd-analyze --user verify "$units/hermes-autoupdate@$role.service" "$units/$timer"
systemctl --user daemon-reload
if ((enable)); then
  systemctl --user enable --now "$timer"
fi
if [[ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != yes ]]; then
  echo "warning: user linger is off, so the timer only runs while $(id -un) is logged in." >&2
  echo "         enable it with: loginctl enable-linger $(id -un)" >&2
fi
systemctl --user list-timers "$timer" --no-pager
