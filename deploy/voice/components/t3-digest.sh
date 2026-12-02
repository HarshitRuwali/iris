# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The T3 project digest (hermes/jobs/t3-digest/README.md): the collector, its shipped alias table,
# and its service and timer (installed, never enabled). The t3-status skill that reads the digest
# is a Hermes skill and is installed by the hermes-skills component. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="t3-digest (the T3 project digest collector), its alias table, service and timer (installed, never enabled)"
files=(
  "0755 hermes/jobs/t3-digest/t3_digest.py bin/t3-digest"
  "0644 hermes/jobs/t3-digest/aliases.json data/t3-digest/aliases.json"
  "0644 deploy/hermes/t3-digest.service units/t3-digest.service"
  "0644 deploy/hermes/t3-digest.timer units/t3-digest.timer"
)

next_steps() {
  cat <<'NEXT'
  T3 project digest (every five minutes; see hermes/jobs/t3-digest/README.md):
    t3-digest --dry-run                      (collects and prints counts, writes nothing)
    systemctl --user enable --now t3-digest.timer
    deploy/voice/install.sh hermes-skills    (the t3-status skill that reads the digest)
NEXT
}
