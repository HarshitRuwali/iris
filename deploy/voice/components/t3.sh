# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# T3 access lasts 30 days: the sign-in helper and the daily renewal of links and sign-in
# (docs/hermes-t3code.md, "Linked machines" and "Renew"). Sourced by deploy/voice/install.sh;
# the format is in deploy/voice/components/README.md.
summary="t3-mcp-login, t3-links-renew and the renewal service and timer (installed, never enabled)"
files=(
  "0755 deploy/hermes/t3-mcp-login.sh bin/t3-mcp-login"
  "0755 deploy/hermes/t3-links-renew.py bin/t3-links-renew"
  "0644 deploy/hermes/t3-links-renew.service units/t3-links-renew.service"
  "0644 deploy/hermes/t3-links-renew.timer units/t3-links-renew.timer"
)

next_steps() {
  cat <<'NEXT'
  T3 links to other machines (see "Linked machines" in docs/hermes-t3code.md):
    one '<https-url> <ssh-host> [access]' line per machine in ~/.config/iris/t3-links
    t3-links-renew --dry-run --days 31     (shows what it would link or renew)
    t3-links-renew --days 31               (links them now)
    systemctl --user enable --now t3-links-renew.timer
NEXT
}
