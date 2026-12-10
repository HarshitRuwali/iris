# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The Hermes gateway plugins: every folder under hermes/plugins/ (the tests excluded) to
# $HERMES_HOME/plugins/<plugin>/, and the Matrix outbox client, built from the iris-matrix-send
# package, to ~/.local/bin. Installing a plugin only copies files; enabling it stays a manual
# step (see next_steps). Sourced by deploy/voice/install.sh; the format is in
# deploy/voice/components/README.md.
summary="the Hermes plugins under hermes/plugins/ in \$HERMES_HOME/plugins/ (copied, never enabled) and the iris-matrix-send binary"
# The client every Matrix post goes through is a Rust binary installed as a command, not a file
# inside the plugin folder.
cargo=(iris-matrix-send)
files=("0755 @target/release/iris-matrix-send bin/iris-matrix-send")
for plugin_dir in hermes/plugins/*/; do
  plugin="$(basename "$plugin_dir")"
  while IFS= read -r f; do
    files+=("0644 $f hermes/plugins/$plugin/${f#"$plugin_dir"}")
  done < <(find "$plugin_dir" -type f ! -name 'test_*.py' ! -path '*/__pycache__/*' | sort)
done
unset plugin_dir plugin f
# Plugins load when the gateway starts, and enabling one is the owner's step, so nothing is restarted or reloaded.

next_steps() {
  cat <<NEXT
  The plugins are copied, not enabled; enabling takes effect when the gateway reloads:
    hermes plugins enable matrix-outbox     (Matrix posts; see "Matrix sends" in docs/voice/matrix-sends.md)
    hermes plugins enable work-mark         (marks a run that used a work tool; see "Work room" in docs/voice/work-room.md)
    hermes plugins enable alerts-log        (records the Homelab Alerts room for iris-notify; see docs/voice/notifications.md)
    hermes plugins enable test-session-guard   (a relay test session ("test": true) may only read; see docs/voice/development.md)
    a2a-handoff (adds --deliver to a background start in a Matrix session, see
    docs/voice/background-jobs.md) and sudo-approval-gate (also needs its approvals block, see
    docs/approval-bridge.md): add them to plugins.enabled in $hermes_dir/config.yaml
    systemctl --user reload hermes-gateway   (waits for runs in flight; never restart it)
    iris-matrix-send -t matrix "test"       (needs the gateway running)
  Work room (optional, once; see "Work room" in docs/voice/work-room.md):
    deploy/hermes/make-work-room.py              (dry run; --apply makes the encrypted room, owner invited)
    deploy/hermes/make-work-room.py --adopt --apply   (or: use the room you made in Element)
NEXT
}
