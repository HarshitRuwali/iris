# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# hermes-session-tidy: archives idle machine Hermes sessions so the Hermes Mobile app lists only
# real conversations (deploy/README.md, "hermes/"). Script, service and timer are installed, never
# enabled. Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="hermes-session-tidy, its service and timer (installed, never enabled)"
files=(
  "0755 deploy/hermes/hermes-session-tidy bin/hermes-session-tidy"
  "0644 deploy/hermes/hermes-session-tidy.service units/hermes-session-tidy.service"
  "0644 deploy/hermes/hermes-session-tidy.timer units/hermes-session-tidy.timer"
)

next_steps() {
  cat <<'NEXT'
  Hermes session tidy (every 15 minutes; see deploy/README.md):
    hermes-session-tidy --dry-run            (lists what it would archive, changes nothing)
    systemctl --user enable --now hermes-session-tidy.timer
NEXT
}
