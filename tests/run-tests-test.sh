#!/usr/bin/env bash
# tests/run-tests.sh against a throwaway tree of tests that behave as asked: the order of its
# result lines, its exit codes, its output for a failure, --list, the job count (option, then
# IRIS_TEST_JOBS, then the default), and that tests really run at the same time with -j N.
#
# The rendezvous tests below can only pass when the runner runs them together: each creates its
# own marker file and waits for the other's, so a runner that ran them one at a time would
# time out. Nothing here waits a fixed time for a result.
set -u
cd "$(dirname "$0")/.." || exit 1
orig=$PWD
fails=0

fail() {
  echo "FAIL $1"
  fails=$((fails + 1))
}
contains() { printf '%s\n' "$1" | grep -qF -- "$2"; }
lacks() { ! contains "$1" "$2"; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# fresh <name>: an empty tree with a copy of the runner, in $tree (not a git checkout, so the
# runner finds tests by name).
fresh() {
  tree=$work/$1
  mkdir -p "$tree/tests"
  cp "$orig/tests/run-tests.sh" "$tree/tests/run-tests.sh"
  chmod +x "$tree/tests/run-tests.sh"
}
# add_shell <file> <body>: tests/<file>-test.sh with the body.
add_shell() {
  printf '#!/usr/bin/env bash\n%s\n' "$2" >"$tree/tests/$1-test.sh"
  chmod +x "$tree/tests/$1-test.sh"
}
# rendezvous <name> <mine> <theirs>: a test that waits (at most 20 s, polling) for the other's file.
rendezvous() {
  add_shell "$1" "touch '$tree/mark-$2'
for _ in \$(seq 1 2000); do [ -e '$tree/mark-$3' ] && exit 0; sleep 0.01; done
echo 'never met the other test'; exit 1"
}
# run <args...>: the runner in $tree; stdout and stderr in $out, status in $rc.
run() {
  out=$(cd "$tree" && bash tests/run-tests.sh "$@" 2>&1)
  rc=$?
}
# run_env <jobs> <args...>: like run, with IRIS_TEST_JOBS=<jobs>.
run_env() {
  out=$(cd "$tree" && IRIS_TEST_JOBS=$1 bash tests/run-tests.sh "${@:2}" 2>&1)
  rc=$?
}
# lines <text>: the result lines, with the seconds taken left out.
lines() { printf '%s\n' "$1" | sed -E 's/ \([0-9]+ s\)$//'; }

# 1. Results come in the order of the tests, whatever order they end in: the first test is the
# slowest, and fails.
fresh order
add_shell a-slow 'sleep 0.5; echo "a says no"; exit 3'
add_shell b-fast 'exit 0'
add_shell c-fast 'echo "c is fine"; exit 0'
add_shell d-fail 'echo "d line one"; echo "d line two" >&2; exit 1'
for j in 1 4; do
  run --jobs "$j" shell
  [ "$rc" -eq 1 ] || fail "j$j: a failing test exits 1 (got $rc)"
  want=$(printf '%s\n' \
    'FAIL tests/a-slow-test.sh (exit 3)' \
    '     a says no' \
    'ok   tests/b-fast-test.sh' \
    'ok   tests/c-fast-test.sh' \
    'FAIL tests/d-fail-test.sh (exit 1)' \
    '     d line one' \
    '     d line two' \
    'run-tests: 2 shell test(s) failed:' \
    '  tests/a-slow-test.sh' \
    '  tests/d-fail-test.sh')
  got=$(lines "$out")
  [ "$got" = "$want" ] || fail "j$j: the report is not in the order of the tests:
$got"
  lacks "$out" "c is fine" || fail "j$j: the output of a passing test is shown"
done
# the same text at any job count
run -j 1 shell
one=$(lines "$out")
run -j 5 shell
[ "$(lines "$out")" = "$one" ] || fail "the report differs between -j 1 and -j 5"

# 2. A pass: exit 0 and the closing line.
fresh pass
add_shell a 'exit 0'
add_shell b 'exit 0'
run -j 3 shell
[ "$rc" -eq 0 ] || fail "all passing exits 0 (got $rc)"
contains "$out" "run-tests: shell ok" || fail "no closing line for a pass: $out"

# 3. Tests run at the same time: two that wait for each other pass at -j 2, and so do three.
fresh meet2
rendezvous a a b
rendezvous b b a
run -j 2 shell
[ "$rc" -eq 0 ] || fail "-j 2 did not run two tests together: $out"
fresh meet3
rendezvous a a b
rendezvous b b c
rendezvous c c a
run --jobs=3 shell
[ "$rc" -eq 0 ] || fail "--jobs=3 did not run three tests together: $out"
run -j3 shell
[ "$rc" -eq 0 ] || fail "-j3 did not run three tests together: $out"
# at most N at a time: with -j 1 the same pair cannot meet, so the runner is serial there
fresh meet1
rendezvous a a b
rendezvous b b a
sed -i 's/seq 1 2000/seq 1 20/' "$tree"/tests/*-test.sh # a short wait: the point is that it fails
run -j 1 shell
[ "$rc" -eq 1 ] || fail "-j 1 ran two tests together (got $rc)"

# 4. The job count: option over IRIS_TEST_JOBS over the default.
fresh jobs
rendezvous a a b
rendezvous b b a
run_env 2 shell
[ "$rc" -eq 0 ] || fail "IRIS_TEST_JOBS=2 did not run two tests together: $out"
sed -i 's/seq 1 2000/seq 1 20/' "$tree"/tests/*-test.sh
rm -f "$tree"/mark-*
run_env 2 shell -j 1
[ "$rc" -eq 1 ] || fail "-j 1 did not win over IRIS_TEST_JOBS=2"
# the default has more than one job when the machine has more than one core
if [ "$(nproc 2>/dev/null || echo 1)" -ge 2 ]; then
  fresh default
  rendezvous a a b
  rendezvous b b a
  run shell
  [ "$rc" -eq 0 ] || fail "the default job count runs tests one at a time: $out"
fi

# 5. Usage errors exit 2 and run nothing; --list is the list, with no job count in play.
fresh usage
# shellcheck disable=SC2016  # the test's own $0, not this script's
add_shell a 'touch "$(dirname "$0")/ran"'
for bad in "shell -j" "shell -j 0" "shell -j x" "shell --jobs=0" "shell --jobs" "shell -j -1" "shell --bogus" "bogus" ""; do
  # shellcheck disable=SC2086  # the words are the point
  run $bad
  [ "$rc" -eq 2 ] || fail "'$bad' is a usage error (got $rc)"
done
run_env abc shell
[ "$rc" -eq 2 ] || fail "IRIS_TEST_JOBS=abc is a usage error"
[ ! -e "$tree/tests/ran" ] || fail "a usage error ran a test"
run shell --list
[ "$rc" -eq 0 ] || fail "--list failed: $out"
[ "$out" = "tests/a-test.sh" ] || fail "--list is not the list: $out"
run shell --list -j 3
[ "$rc" -eq 0 ] || fail "--list with -j failed: $out"
[ "$out" = "tests/a-test.sh" ] || fail "--list with -j is not the list: $out"
[ ! -e "$tree/tests/ran" ] || fail "--list ran a test"
run --help
[ "$rc" -eq 0 ] || fail "--help exits 0 (got $rc)"
contains "$out" "--jobs N" || fail "--help does not describe --jobs"

# 6. No tests: exit 1 with the reason.
fresh none
run shell
[ "$rc" -eq 1 ] || fail "no tests is exit 1 (got $rc)"
contains "$out" "no shell tests found" || fail "no tests says so: $out"

# 7. A test that is listed in tests/not-in-ci.txt is skipped, in parallel too.
fresh skip
add_shell a 'exit 0'
add_shell b 'exit 1'
printf 'tests/b-test.sh  needs hardware\n' >"$tree/tests/not-in-ci.txt"
run -j 2 shell
[ "$rc" -eq 0 ] || fail "a listed test was run: $out"

# 8. The real repository: both kinds list the same tests at any job count.
for kind in shell python; do
  a=$(bash "$orig/tests/run-tests.sh" "$kind" --list)
  b=$(bash "$orig/tests/run-tests.sh" "$kind" --list -j 4)
  [ -n "$a" ] || fail "$kind --list is empty"
  [ "$a" = "$b" ] || fail "$kind --list changes with -j"
done

if [ "$fails" -ne 0 ]; then
  echo "run-tests-test: $fails failure(s)" >&2
  exit 1
fi
echo "run-tests-test: ok"
