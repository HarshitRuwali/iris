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

# Control characters never reach the output: a carriage return could start a
# second workflow command (::error::...) on the same output line.
inj="$(printf 'feat: x\r::error::y')"
"$script" --title "$inj" >/dev/null 2>&1
check "title with a carriage return still passes (control characters are dropped)" 0 $?
inj="$(printf 'bad title\r::error::y')"
out="$("$script" --title "$inj" 2>&1)"
check "bad title with a carriage return" 1 $?
case "$out" in
  *$'\r'*) echo "FAIL: the title was printed with its carriage return"; fail=1 ;;
esac
case "$out" in
  "Not a Conventional Commit: \"bad title::error::y\""*) ;;
  *) echo "FAIL: the cleaned title was not printed as expected: $out"; fail=1 ;;
esac

# Usage errors exit 2.
"$script" >/dev/null 2>&1; check "no arguments" 2 $?
"$script" --title >/dev/null 2>&1; check "--title without a value" 2 $?
"$script" --commits one >/dev/null 2>&1; check "--commits with one argument" 2 $?
"$script" --nope >/dev/null 2>&1; check "unknown flag" 2 $?

# --commits: warns about exactly the bad commit, ignores merges, exits 0.
# The temp repo ignores the user's and the system's git config (hooks path,
# signing, templates), so the test behaves the same on every machine.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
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

# A commit subject with a carriage return is warned about without the \r, and
# nothing in the output starts a second workflow command.
before="$(git -C "$tmp" rev-parse main)"
git_t -C "$tmp" commit -q --allow-empty -m "$(printf 'junk\r::error::injected')"
out="$(cd "$tmp" && "$script" --commits "$before" main)"
check "--commits with a carriage return in a subject" 0 $?
case "$out" in
  *$'\r'*) echo "FAIL: a subject was printed with its carriage return"; fail=1 ;;
esac
if grep -q '^::error' <<<"$out"; then
  echo "FAIL: a subject started a workflow command"; fail=1
fi
case "$out" in
  *'"junk::error::injected"'*) ;;
  *) echo "FAIL: the cleaned subject was not named in the warning: $out"; fail=1 ;;
esac

# A range that cannot be read is an error, not a pass: exit 2 with a message.
err="$(cd "$tmp" && "$script" --commits 0000000000000000000000000000000000000000 main 2>&1 >/dev/null)"
check "--commits with an unreadable base" 2 $?
case "$err" in
  "cannot list commits in "*) ;;
  *) echo "FAIL: no explanation for an unreadable range: $err"; fail=1 ;;
esac
(cd "$tmp" && "$script" --commits main 0000000000000000000000000000000000000000 >/dev/null 2>&1)
check "--commits with an unreadable head" 2 $?

[ "$fail" -eq 0 ] && echo "conventional-commits-test: ok"
exit "$fail"
