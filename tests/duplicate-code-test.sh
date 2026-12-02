#!/usr/bin/env bash
# A4-T8: shared-code rule. Fails when jscpd finds duplicated Rust code under
# services/ and libs/. Thresholds live in .jscpd.json (any clone of 6+ lines and
# 40+ tokens fails; threshold 0 percent). Move shared code into a crate under libs/ instead.
# Without npx on PATH the check re-runs itself inside node:lts-slim, so the
# host needs only docker. CI runs it inside that image directly.
set -euo pipefail
cd "$(dirname "$0")/.."
if ! command -v npx >/dev/null 2>&1; then
  exec docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD":/w -w /w node:lts-slim tests/duplicate-code-test.sh
fi
npx --yes jscpd@5.4.1
