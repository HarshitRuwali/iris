# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The end-to-end check of the live voice loop, to run after a deploy. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="iris-deploy-check (the end-to-end check of the live voice loop, run after a deploy)"
# iris-deploy-check loads iris_speaker.py (the hardware volume reader) from beside itself.
files=(
  "0755 deploy/voice/deploy-check.py bin/iris-deploy-check"
  "0644 services/iris-voice-relay/iris_speaker.py bin/iris_speaker.py"
)

next_steps() {
  cat <<'NEXT'
  Deploy check (once the services are up; plays nothing, posts the result to Matrix unless --quiet;
  see docs/voice/deploy-check.md):
    iris-deploy-check --quiet
NEXT
}
