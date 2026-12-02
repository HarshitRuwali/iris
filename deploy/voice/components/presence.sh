# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-presence (home or away from the phone and his voice), its service and timer (installed,
# never enabled). Its Hermes skill is installed by the hermes-skills component (a glob). Sourced by deploy/voice/install.sh; the
# format is in deploy/voice/components/README.md.
#
# iris-presence writes its announce files with iris_morning.write_announce, which loads
# iris_weather.py from beside itself, so both modules sit next to the command, as the relay
# component also installs them (the same content, so whichever runs first installs them).
summary="iris-presence (home or away), its service and timer (installed, never enabled)"
files=(
  "0755 services/iris-presence/iris_presence.py bin/iris-presence"
  "0644 services/iris-voice-relay/iris_morning.py bin/iris_morning.py"
  "0644 services/iris-voice-relay/iris_weather.py bin/iris_weather.py"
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
