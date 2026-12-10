#!/usr/bin/env bash
# Checks the ledgers of fixed bugs, tests/bug-properties/*.tsv, against git and the sources.
# Every row names a commit that exists with the subject the ledger gives, a status (property,
# example or none), a mutation result (fails or "not run"), a note, and, unless the status is
# none, a test that is written in the file the row names. Every non-merge commit whose subject
# starts with "fix" and that is reachable from the commit in tests/bug-properties/covered-through
# has a row in one of the ledgers. A fix made after that commit needs no row for this check to
# pass; adding one, and moving covered-through forward, keeps the ledgers complete.
#
# A subject written as (withheld) is not compared with git's: the commit must still exist.
# A copy of this repository that starts from a snapshot does not hold the commits the ledgers
# name. Such a copy carries the file tests/bug-properties/history-elsewhere, and then, while
# the commit in covered-through is absent, the rows are checked against the sources only.
set -u
cd "$(dirname "$0")/.." || exit 1
dir=${BUG_LEDGER_DIR:-tests/bug-properties}
fail=0
rows=0
bad() { echo "FAIL: $*"; fail=1; }

if [ "$(git rev-parse --is-shallow-repository 2>/dev/null)" = true ]; then
  echo "FAIL: this is a shallow clone; the ledgers are checked against the full history"
  exit 1
fi

# false when the commits the ledgers name live in another repository (see the header).
through=$(cat "$dir/covered-through" 2>/dev/null)
history=true
if [ -f "$dir/history-elsewhere" ] && [ -n "$through" ] && ! git cat-file -e "$through^{commit}" 2>/dev/null; then
  history=false
fi

# Prints nothing and returns 0 when $1 (file::name) names a test written in that file.
test_exists() {
  local file=${1%%::*} name=${1##*::}
  [ "$file" != "$1" ] || return 1
  [ -f "$file" ] || return 1
  case "$file" in
    *.rs) grep -qE "fn $name\b" "$file" ;;
    *.py) grep -qE "def ${name##*.}\b" "$file" ;;  # Class.method names the method
    *) grep -qF -- "$name" "$file" ;;
  esac
}

check_row() {
  local ledger=$1 hash=$2 subject=$3 status=$4 test=$5 mutation=$6 note=$7
  if ! [[ $hash =~ ^[0-9a-f]{12}$ ]]; then
    bad "$ledger: $hash is not 12 hexadecimal characters"
    return
  fi
  if [ "$history" = true ]; then
    if ! git cat-file -e "$hash^{commit}" 2>/dev/null; then
      bad "$ledger: $hash is not a commit of this repository"
      return
    fi
    [ "$subject" = "(withheld)" ] || [ "$(git log -1 --format=%s "$hash")" = "$subject" ] ||
      bad "$ledger: $hash: the subject differs from git's"
  fi
  [ -n "$subject" ] || bad "$ledger: $hash: the subject is empty"
  [ -n "$note" ] || bad "$ledger: $hash: the note is empty"
  case "$mutation" in
    fails | "not run") ;;
    *) bad "$ledger: $hash: mutation '$mutation' is not fails or not run" ;;
  esac
  case "$status" in
    none)
      [ -z "$test" ] || [ "$test" = "-" ] || bad "$ledger: $hash: a row with status none names no test"
      [ "$mutation" = "not run" ] || bad "$ledger: $hash: a row with no test cannot have a mutation result"
      ;;
    property | example)
      test_exists "$test" || bad "$ledger: $hash: no test '$test'"
      ;;
    *) bad "$ledger: $hash: status '$status' is not property, example or none" ;;
  esac
}

header=$'commit\tsubject\tstatus\ttest\tmutation\tnote'
covered=""
for ledger in "$dir"/*.tsv; do
  [ -f "$ledger" ] || { bad "no ledger in $dir"; break; }
  [ "$(head -n 1 "$ledger")" = "$header" ] || bad "the first line of $ledger is not the header"
  # A tab is whitespace to read, which would swallow an empty column: split on a unit separator.
  while IFS=$'\x1f' read -r hash subject status test mutation note extra; do
    rows=$((rows + 1))
    [ -z "${extra:-}" ] || bad "$ledger: $hash: more than six columns"
    check_row "$ledger" "$hash" "$subject" "$status" "$test" "$mutation" "$note"
    covered="$covered $hash "
  done < <(tail -n +2 "$ledger" | tr '\t' '\037')
done

if [ "$history" = false ]; then
  :
elif [ -z "$through" ] || ! git cat-file -e "$through^{commit}" 2>/dev/null; then
  bad "$dir/covered-through does not name a commit of this repository"
else
  while read -r full subject; do
    case "$covered" in
      *" ${full:0:12} "*) ;;
      *) bad "${full:0:12} ($subject) is a fix with no row in any ledger" ;;
    esac
  done < <(git log --no-merges --format='%H %s' "$through" | grep -E '^[0-9a-f]+ fix(\(|:)')
fi

[ "$rows" -gt 0 ] || bad "the ledgers have no rows"
if [ "$fail" -eq 0 ] && [ "$history" = true ]; then
  echo "ok: $rows rows in $dir agree with git and the sources, and every fix up to ${through:0:12} has a row"
elif [ "$fail" -eq 0 ]; then
  echo "ok: $rows rows in $dir agree with the sources (their commits are in another repository)"
fi
exit "$fail"
