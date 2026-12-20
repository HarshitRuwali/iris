# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The desk lamp. Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="iris-lamp (the desk lamp's command and daemon) and iris-lamp.service (installed, never enabled)"
cargo=(iris-lamp)
files=(
  "0755 @target/release/iris-lamp bin/iris-lamp"
  "0644 deploy/voice/iris-lamp.service units/iris-lamp.service"
)
# The daemon holds the Bluetooth link, and a restart makes the next command wait for a reconnect
# (up to about 25 s), so it is restarted only when it is already running.
restart_if_active=(iris-lamp.service)

next_steps() {
  cat <<'NEXT'
  Lamp (once; see "Lamp" in docs/voice/lamp.md):
    systemctl --user enable --now iris-lamp       (holds the Bluetooth link; ready in about 25 s)
    iris-lamp status                              (the last commanded state; the lamp cannot report)
    iris-lamp preset warm                         (the lamp itself is the check)
NEXT
}
