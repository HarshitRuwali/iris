# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-relay, the Rust relay that only watches the voice relay, and its unit. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
#
# It installs the binary and the unit and nothing else: no data directory, no state directory (the
# program makes its own, outside the data directory), no restart of the voice relay. It never
# enables the unit.
summary="iris-relay (watches the voice relay's sessions in shadow mode and acts on nothing), its unit (installed, never enabled)"
cargo=(iris-relay)
files=(
  "0755 @target/release/iris-relay bin/iris-relay"
  "0644 deploy/voice/iris-relay-shadow.service units/iris-relay-shadow.service"
)
# A running shadow is restarted by --restart only; the voice relay is never touched.
restart_if_active=(iris-relay-shadow.service)

next_steps() {
  cat <<'NEXT'
  The relay shadow (see "Watching the relay" in docs/voice/development.md and services/iris-relay/README.md).
  It only reads: look first, then start it.
    iris-relay --shadow --once --from 0      (decide every session voice-notes/ holds, once; prints lines, changes nothing)
    systemctl --user daemon-reload
    systemctl --user enable --now iris-relay-shadow
    journalctl --user -u iris-relay-shadow -o cat -f
  Compare a day of it with what the voice relay did:
    journalctl --user -u iris-relay-shadow -u iris-voice-relay -o cat | iris-relay compare   (add journalctl's own time window to bound it)
  Stop and remove it:
    systemctl --user disable --now iris-relay-shadow
NEXT
}
