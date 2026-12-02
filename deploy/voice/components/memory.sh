# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# Iris's own memory: the command, its package and the writer and summary units. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="iris-memory command and package, the writer and summary units and timers (installed, never enabled)"
# The store is private to this user; memory.db is created in it on first use.
dirs=("0700 data" "0700 data/memory")
files=("0755 services/iris-memory/iris_memory_cli.py bin/iris-memory")
for f in services/iris-memory/iris_memory/*.py services/iris-memory/iris_memory/seed.json; do
  files+=("0644 $f bin/iris_memory/$(basename "$f")")
done
unset f
files+=(
  "0644 deploy/voice/iris-memory.service units/iris-memory.service"
  "0644 deploy/voice/iris-memory.timer units/iris-memory.timer"
  "0644 deploy/voice/iris-memory-summarise.service units/iris-memory-summarise.service"
  "0644 deploy/voice/iris-memory-summarise.timer units/iris-memory-summarise.timer"
)

next_steps() {
  cat <<'NEXT'
  Iris memory (once; see "Iris memory" in docs/voice/memory.md and services/iris-memory/README.md):
    iris-memory seed             (the owner-stated facts, a dry run; add --apply to write them)
    iris-memory import-hermes    (Hermes's notes, a dry run; read it before adding --apply)
    iris-memory distill --dry-run   (what the writer would save from recent exchanges)
    systemctl --user enable --now iris-memory.timer iris-memory-summarise.timer
NEXT
}
