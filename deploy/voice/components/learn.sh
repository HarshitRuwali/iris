# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# iris-learn, the weekly job that learns misheard commands, and its timer. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
#
# The job writes aliases.learned.json to the data directory, not beside the commands. It is
# data, not part of the install: nothing here copies or overwrites it, so an upgrade keeps
# what was learned.
summary="iris-learn (the weekly job that learns misheard commands), its service and timer (installed, never enabled)"
files=(
  "0755 tools/iris-learn/iris_learn.py bin/iris-learn"
  "0644 deploy/voice/iris-learn.service units/iris-learn.service"
  "0644 deploy/voice/iris-learn.timer units/iris-learn.timer"
)

next_steps() {
  cat <<'NEXT'
  Weekly learning (Fridays at 22:00 Asia/Kolkata; see "Learned aliases" in docs/voice/fast-path.md):
    systemctl --user enable --now iris-learn.timer
    (look first: iris-learn mine --out /tmp/rows.jsonl; iris-learn propose --rows /tmp/rows.jsonl;
     the weekly run applies what it finds, see tools/iris-learn/README.md)
NEXT
}
