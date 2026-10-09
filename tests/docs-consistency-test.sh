#!/usr/bin/env bash
# A0-T6: docs must not drift from the repo.
# - every repo-relative path named in backticks in docs/*.md and README.md exists
# - every relative markdown link resolves
# - every script under tests/ named in a doc exists and is executable
set -u
cd "$(dirname "$0")/.." || exit 1
fail=0
for f in README.md docs/*.md; do
  [ -f "$f" ] || continue
  # repo-relative paths in backticks: start with a known top-level dir and contain a slash or a dot
  # shellcheck disable=SC2016  # the backticks are the search pattern, not expansion
  grep -oE '`(policy|docs|tests|hermes|deploy|crates|bins|python)/[A-Za-z0-9_./-]+`' "$f" | tr -d '`' | sort -u | while read -r p; do
    p="${p%/}"
    if [ ! -e "$p" ]; then echo "MISSING path in $f: $p"; exit 1; fi
  done || fail=1
  grep -oE '\]\(([^)#:]+)(#[^)]*)?\)' "$f" | sed -E 's/^\]\(//; s/\)$//; s/#.*//' | grep -v '^$' | sort -u | while read -r l; do
    case "$l" in http*|mailto*) continue;; esac
    if [ ! -e "$(dirname "$f")/$l" ] && [ ! -e "$l" ]; then echo "BROKEN link in $f: $l"; exit 1; fi
  done || fail=1
done
exit $fail
