# shellcheck shell=bash disable=SC2034,SC2154  # fields and variables are shared with install.sh, which sources this file
# The end-to-end check of the live voice loop, to run after a deploy. Sourced by
# deploy/voice/install.sh; the format is in deploy/voice/components/README.md.
summary="iris-deploy-check (the end-to-end check of the live voice loop, run after a deploy)"
files=("0755 deploy/voice/deploy-check.py bin/iris-deploy-check")

next_steps() {
  cat <<'NEXT'
  Deploy check (once the services are up; plays nothing, sends the result to the owner target unless --quiet;
  see docs/voice/deploy-check.md):
    iris-deploy-check --quiet
NEXT
}
