# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-probe, the end-to-end probe of Iris, its service and timer (installed, never enabled).
# Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
#
# The credentials file (~/.config/iris/probe-matrix.json) and the suite
# (~/.config/iris/probe-suite.toml) are the owner's and are never installed or overwritten here;
# the history (probe/history.jsonl in the data directory) is data and survives an upgrade.
summary="iris-probe (end-to-end probe of Iris with a nightly scorecard), its service and timer (installed, never enabled)"
cargo=(iris-probe)
files=(
  "0755 @target/release/iris-probe bin/iris-probe"
  "0644 deploy/voice/iris-probe.service units/iris-probe.service"
  "0644 deploy/voice/iris-probe.timer units/iris-probe.timer"
)

next_steps() {
  cat <<'NEXT'
  Probe (see docs/voice/probe.md; the timer is installed, not enabled):
    1. create the probe account and room, write ~/.config/iris/probe-matrix.json (mode 0600)
       and copy services/iris-probe/suites/example.toml to ~/.config/iris/probe-suite.toml
    2. iris-probe check                    (credentials, both accounts in the room, spool, journal)
    3. iris-probe run --dry-run            (lists the cases and sends nothing)
    4. systemctl --user enable --now iris-probe.timer     (daily at 04:30 local time)
NEXT
}
