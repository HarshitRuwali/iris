# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-relay-live, the Rust version of the voice relay, the switch for it and what starts it. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
#
# It installs the binary and the switch turned off (a drop-in of iris-voice-relay.service under a
# name systemd does not read). The Python relay keeps running until the switch is turned on by hand.
summary="iris-relay-live (the voice relay in Rust) and the switch that makes iris-voice-relay run it (installed, never turned on)"
cargo=(iris-relay-live)
files=(
  "0755 @target/release/iris-relay-live bin/iris-relay-live"
  "0755 deploy/voice/iris-relay-start.sh bin/iris-relay-start"
  "0644 deploy/voice/iris-voice-relay-rust.conf units/iris-voice-relay.service.d/rust.conf.off"
)
# With the switch on, a new binary is a new relay: restarted as the relay component restarts it.
# With the switch off the Python relay runs, and nothing here concerns it.
if [ -e "${unit_dir:-/nonexistent}/iris-voice-relay.service.d/rust.conf" ]; then
  restart_if_active=(iris-voice-relay.service)
fi

next_steps() {
  cat <<'NEXT'
  The Rust relay is installed and off: iris-voice-relay still runs the Python relay. Read
  docs/voice/relay-switch.md (what is missing in it, what to check) before turning it on:
    ~/.local/bin/iris-relay-start --reset
    cd ~/.config/systemd/user/iris-voice-relay.service.d && cp rust.conf.off rust.conf
    systemctl --user daemon-reload && systemctl --user restart iris-voice-relay
  Back to the Python relay:
    rm ~/.config/systemd/user/iris-voice-relay.service.d/rust.conf
    systemctl --user daemon-reload && systemctl --user restart iris-voice-relay
NEXT
}
