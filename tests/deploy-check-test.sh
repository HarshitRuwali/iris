#!/usr/bin/env bash
# deploy/voice/deploy-check.py against fakes: the parsing and decision functions, the
# --transcribe conversation with a stub iris-listen, and whole runs with stub systemctl,
# journalctl, ffmpeg and iris-matrix-send, a fake iris-tts socket and a fake relay (pass, each
# kind of failure, --quiet, --dry-run, --units). Nothing real is started, spoken, spooled or
# posted. The cases are in tests/deploy_check_test.py. Prints the unittest result and exits
# non-zero on a failure.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -I tests/deploy_check_test.py "$@"
