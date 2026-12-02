# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# Iris's runbook on the box is this checkout's docs/voice/ pages joined in the order
# docs/voice/index.md links them, never a hand copy that goes stale. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="Iris's runbook: the docs/voice/ pages joined into \$HERMES_HOME/docs/voice-loop.md"

# Links to another page become in-page links, since the pages are one file here. The engine writes
# the text beside the target and moves it into place, so a reader never sees half of it.
voice_docs_joined() {
  cat docs/voice/index.md
  grep -oE '\]\([a-z/-]+\.md\)' docs/voice/index.md | sed -E 's/^\]\(//; s/\)$//' | while read -r page; do
    echo
    cat "docs/voice/$page"
  done | sed -E 's/\]\(([a-z-]+\/)?[a-z-]+\.md#/](#/g'
}
gen=("0644 hermes/docs/voice-loop.md voice_docs_joined")

next_steps() {
  echo "  Runbook for Iris (the docs/voice/ pages joined): $hermes_dir/docs/voice-loop.md"
}
