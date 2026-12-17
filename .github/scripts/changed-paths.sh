#!/usr/bin/env bash
# Says which CI jobs a change can affect, as `rust=true|false` and `python=true|false` lines
# (appended to $GITHUB_OUTPUT when it is set, printed otherwise).
#
#   changed-paths.sh <event> [<base-sha> <head-sha>]
#
# Only a pull_request with a readable base and head can skip a job. Any other event (push to
# master, manual run) and any failure to read the diff run everything.
#
# rust: the Rust workspace and everything its tests read: Cargo files, the toolchain file,
#   libs/ and services/ (the Python relay the scenario tests start lives there), deploy/ (the
#   autodeploy tests read the installer), hermes/background, docs/invariants.md and
#   docs/voice/development.md (doc tests), tests/fixtures/, the CI workflow and these scripts.
# python: everything except Cargo.lock. The Python suite includes tree-wide scans (the site
#   details check reads every tracked text file, Rust sources included), so no other path set
#   is safe to skip; extend PY_SKIP only for files no test reads.
set -euo pipefail

event=${1:-}
base=${2:-}
head=${3:-}

RUST_RELEVANT='^(Cargo\.(toml|lock)|rust-toolchain\.toml|\.cargo/|libs/|services/|deploy/|hermes/background/|docs/invariants\.md$|docs/voice/development\.md$|tests/fixtures/|\.github/workflows/ci\.yml$|\.github/scripts/)'
PY_SKIP='^Cargo\.lock$'

rust=true
python=true
if [[ $event == pull_request && -n $base && -n $head ]]; then
  if files=$(git diff --name-only "$base...$head" 2>/dev/null); then
    rust=false
    python=false
    while IFS= read -r f; do
      [[ -n $f ]] || continue
      if [[ $f =~ $RUST_RELEVANT ]]; then rust=true; fi
      if [[ ! $f =~ $PY_SKIP ]]; then python=true; fi
    done <<<"$files"
  else
    echo "changed-paths: cannot diff $base...$head, running everything" >&2
  fi
fi

if [[ -n ${GITHUB_OUTPUT:-} ]]; then
  printf 'rust=%s\npython=%s\n' "$rust" "$python" >>"$GITHUB_OUTPUT"
else
  printf 'rust=%s\npython=%s\n' "$rust" "$python"
fi
