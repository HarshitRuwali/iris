#!/usr/bin/env bash
# Self-test for tests/conventional-commits.sh: a table of good and bad titles, the
# usage errors, and --commits against a throwaway git repo (one good commit, one
# bad commit, one merge commit). Run it from anywhere in the repo.
set -u
cd "$(dirname "$0")/.." || exit 1
script="$PWD/tests/conventional-commits.sh"
fail=0

check() { # description, expected exit code, actual exit code
  if [ "$2" -ne "$3" ]; then
    echo "FAIL: $1 (expected exit $2, got $3)"
    fail=1
  fi
}

good=(
  'feat: x'
  'fix(fleet): y'
  'feat(hermes)!: z'
  'chore(master): release 0.1.0'
  'Revert "feat: x"'
)
bad=(
  'fleet: x'
  'Feat: x'
  'feat:x'
  'feat(Fleet): x'
  'feat x'
  'A4-S3: x'
  'update README.md'
  'feat: '
  'feat(): x'
  ''
)

for t in "${good[@]}"; do
  "$script" --title "$t" >/dev/null 2>&1
  check "title should pass: \"$t\"" 0 $?
done
for t in "${bad[@]}"; do
  out="$("$script" --title "$t" 2>&1 >/dev/null)"
  check "title should fail: \"$t\"" 1 $?
  case "$out" in
    *"Expected: type(scope): description"*) ;;
    *) echo "FAIL: no explanation for \"$t\""; fail=1 ;;
  esac
done

# Usage errors exit 2.
"$script" >/dev/null 2>&1; check "no arguments" 2 $?
"$script" --title >/dev/null 2>&1; check "--title without a value" 2 $?
"$script" --commits one >/dev/null 2>&1; check "--commits with one argument" 2 $?
"$script" --nope >/dev/null 2>&1; check "unknown flag" 2 $?

# --commits: warns about exactly the bad commit, ignores merges, exits 0.
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
git_t() { git -c user.name=t -c user.email=t@t -c commit.gpgsign=false "$@"; }
(
  cd "$tmp" || exit 1
  git init -q -b main
  git_t commit -q --allow-empty -m 'chore: base'
  git_t checkout -q -b topic
  git_t commit -q --allow-empty -m 'feat: good commit'
  git_t commit -q --allow-empty -m 'update the readme'
  git_t checkout -q main
  git_t commit -q --allow-empty -m 'fix: on main'
  git_t merge -q --no-ff topic -m "Merge branch 'topic' into main"
) || { echo "FAIL: could not build the temp repo"; exit 1; }

out="$(cd "$tmp" && "$script" --commits "$(git -C "$tmp" rev-list --max-parents=0 HEAD)" main)"
check "--commits exit status" 0 $?
warnings="$(grep -c '^::warning' <<<"$out")"
if [ "$warnings" -ne 1 ]; then
  echo "FAIL: expected exactly 1 warning, got $warnings"; fail=1
fi
case "$out" in
  *'"update the readme"'*) ;;
  *) echo "FAIL: the bad commit was not named in the warning"; fail=1 ;;
esac
case "$out" in
  *'feat: good commit'* | *'fix: on main'* | *"Merge branch"*)
    echo "FAIL: a good commit or the merge commit was flagged"; fail=1 ;;
esac

# An unresolvable range still exits 0 (advisory), with a warning.
out="$(cd "$tmp" && "$script" --commits 0000000000000000000000000000000000000000 main)"
check "--commits with a bad base exit status" 0 $?
case "$out" in
  ::warning::*) ;;
  *) echo "FAIL: no warning for an unresolvable range"; fail=1 ;;
esac

[ "$fail" -eq 0 ] && echo "conventional-commits-test: ok"
exit "$fail"
