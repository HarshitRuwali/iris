# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-presence (home or away from the phone and his voice), its service and timer (installed,
# never enabled). Its Hermes skill is installed by the hermes-skills component (a glob). Sourced by deploy/voice/install.sh; the
# format is in deploy/voice/components/README.md.
#
# iris-presence is one Rust binary: it writes its announce files itself (src/announce.rs; the
# iris-spool library only reads the spool), so nothing but the binary, the service and the timer
# is installed.
summary="iris-presence (home or away), its service and timer (installed, never enabled)"
cargo=(iris-presence)
files=(
  "0755 @target/release/iris-presence bin/iris-presence"
  "0644 deploy/voice/iris-presence.service units/iris-presence.service"
  "0644 deploy/voice/iris-presence.timer units/iris-presence.timer"
)

next_steps() {
  cat <<'NEXT'
  Presence (home or away by itself; see docs/voice/presence.md):
    systemctl --user enable --now iris-presence.timer
    iris-presence status         (the decision and why; "iris-presence tick --dry-run" decides without acting)
    deploy/voice/install.sh hermes-skills    (the iris-presence skill: "I'm away until Tuesday", "I'm back")
NEXT
}
