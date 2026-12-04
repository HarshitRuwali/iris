#!/usr/bin/env bash
# Checks the ledger of Rust bug fixes, tests/bug-properties/rust.tsv, against git and the
# sources: every row names a commit that exists with the subject the ledger gives, a status and
# a mutation result from the allowed words, and (unless the status is none, which has - for its
# test) a test that is written in the file the row names. With --complete it also requires a row for every
# non-merge commit whose subject starts with fix and that changes a Rust file.
set -u
cd "$(dirname "$0")/.." || exit 1
ledger=tests/bug-properties/rust.tsv
complete=0
[ "${1:-}" = "--complete" ] && complete=1
fail=0
bad() { echo "FAIL: $*"; fail=1; }

[ -f "$ledger" ] || { echo "FAIL: $ledger is missing"; exit 1; }
header=$'commit\tsubject\tstatus\ttest\tmutation\tnote'
[ "$(head -n 1 "$ledger")" = "$header" ] || bad "the first line of $ledger is not the header"

rows=0
seen=""
while IFS=$'\t' read -r hash subject status test mutation note extra; do
  rows=$((rows + 1))
  [ -n "${extra:-}" ] && bad "$hash: more than six columns"
  [ -n "$note" ] || bad "$hash: the note is empty"
  case "$seen" in *" $hash "*) bad "$hash: listed twice" ;; esac
  seen="$seen $hash "
  if [ "${#hash}" -ne 12 ] || ! git cat-file -e "$hash^{commit}" 2>/dev/null; then
    bad "$hash: not a commit of this repository, or not 12 characters"
    continue
  fi
  [ "$(git log -1 --format=%s "$hash")" = "$subject" ] || bad "$hash: the subject differs from git's"
  case "$status" in
    property | example | none) ;;
    *) bad "$hash: status '$status' is not property, example or none" ;;
  esac
  case "$mutation" in
    fails | "not run") ;;
    *) bad "$hash: mutation '$mutation' is not fails or not run" ;;
  esac
  if [ "$status" = none ]; then
    [ "$test" = "-" ] || bad "$hash: a row with status none has - in the test column"
    continue
  fi
  file="${test%%::*}"
  name="${test##*::}"
  [ -f "$file" ] || { bad "$hash: $file does not exist"; continue; }
  grep -qE "fn $name\b" "$file" || bad "$hash: $file has no fn $name"
done < <(tail -n +2 "$ledger")

if [ "$complete" -eq 1 ]; then
  while read -r short _; do
    full=$(git rev-parse --short=12 "$short")
    grep -q "^$full"$'\t' "$ledger" || bad "$full: a fix to Rust has no row in $ledger"
  done < <(git log --no-merges --format='%h %s' -- '*.rs' | grep -E '^[0-9a-f]+ fix(\(|:)')
fi

[ "$rows" -gt 0 ] || bad "$ledger has no rows"
[ "$fail" -eq 0 ] && echo "ok: $rows rows of $ledger agree with git and the sources"
exit "$fail"
