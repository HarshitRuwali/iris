# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The speech corpus collector and the voiceprint scorer: both run the iris-corpus binary from the
# iris-listen package. Sourced by deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="iris-corpus binary, iris-corpus.service and iris-voiceprint.service (installed, never enabled)"
cargo=(iris-listen)
files=(
  "0755 @target/release/iris-corpus bin/iris-corpus"
  "0644 deploy/voice/iris-corpus.service units/iris-corpus.service"
  "0644 deploy/voice/iris-voiceprint.service units/iris-voiceprint.service"
)
# Both units run the binary above. Neither is enabled here, and the corpus collector may be stopped
# on purpose, so a restart touches them only when they are running.
restart_if_active=(iris-corpus.service iris-voiceprint.service)

next_steps() {
  cat <<'NEXT'
  Both units are installed, never enabled here. See "Speech corpus" in docs/voice/corpus-and-eval.md
  (it also covers the voiceprint scorer) before enabling them.
NEXT
}
