#!/usr/bin/env bash
# Runs the repository's tests. Tests are found by name, so adding a test file needs no
# workflow change:
#
#   shell    every tests/*-test.sh, run as itself.
#   python   every test_*.py, and tests/*-test.py, that is not inside a package test
#            directory, run as `python3 -I <file>`; and every directory D that has
#            D/tests/__init__.py, run as `python3 -m unittest discover -s tests -t .`
#            inside D.
#
# A path listed in tests/not-in-ci.txt is skipped. Exit 0 is a pass. Every test runs
# even after a failure, so one run shows all of them, and a test's output is printed
# only when it fails. In a git checkout only tracked files count.
#
# Tests run N at a time with -j N (or --jobs N, or IRIS_TEST_JOBS=N; the option wins). The
# default is the number of cores, at most 6. Each test's output is captured and printed
# whole when the test ends, and the result lines come in the order of --list whatever the
# order the tests finish in, so a run reads the same at any N. -j 1 runs one after the
# other. N above 1 needs bash 4.3 or later (older bash runs one at a time). The tests share
# the checkout and must not share anything else: every test uses its own temporary
# directory and no fixed port.
#
#   tests/run-tests.sh shell             run the shell tests
#   tests/run-tests.sh python            run the Python tests
#   tests/run-tests.sh python -j 8       run the Python tests, 8 at a time
#   tests/run-tests.sh shell --list      print what would run, one per line
#
# Exits 1 when a test fails or when nothing is found, 2 on a usage error.

set -u

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1

usage() {
  sed -n '2,/^$/s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"
}

kind=""
list_only=0
jobs=${IRIS_TEST_JOBS:-}
while [[ $# -gt 0 ]]; do
  case "$1" in
    shell | python)
      [[ -z $kind ]] || {
        usage >&2
        exit 2
      }
      kind=$1
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    --list) list_only=1 ;;
    -j | --jobs)
      [[ $# -ge 2 ]] || {
        usage >&2
        exit 2
      }
      jobs=$2
      shift
      ;;
    -j[0-9]*) jobs=${1#-j} ;;
    --jobs=*) jobs=${1#--jobs=} ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
  shift
done
if [[ -z $kind ]]; then
  usage >&2
  exit 2
fi
if [[ -z $jobs ]]; then
  jobs=$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 1)
  [[ $jobs =~ ^[0-9]+$ && $jobs -ge 1 ]] || jobs=1
  [[ $jobs -le 6 ]] || jobs=6
fi
if [[ ! $jobs =~ ^[1-9][0-9]*$ ]]; then
  echo "run-tests: the number of jobs must be a positive whole number, not '$jobs'" >&2
  exit 2
fi

# files <name pattern>...: repo-relative files with one of these names. Tracked files in
# a git checkout; otherwise (a plain copy of the tree) every file outside hidden and
# build directories.
files() {
  local pattern specs=() tests=()
  if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    for pattern in "$@"; do
      specs+=(":(glob)**/$pattern")
    done
    git ls-files "${specs[@]}"
  else
    for pattern in "$@"; do
      tests+=(-o -name "$pattern")
    done
    find . \( -name '.?*' -o -name target -o -name node_modules -o -name __pycache__ \) -prune \
      -o -type f \( "${tests[@]:1}" \) -print | sed 's|^\./||'
  fi | sort
}

skipped() {
  [[ -f tests/not-in-ci.txt ]] && grep -v '^#' tests/not-in-ci.txt | awk '{print $1}' | grep -qxF "$1"
}

scripts=()
packages=()
if [[ $kind == shell ]]; then
  while IFS= read -r f; do
    [[ $f == tests/*-test.sh && $f != tests/*/* ]] || continue
    skipped "$f" || scripts+=("$f")
  done < <(files '*-test.sh')
else
  while IFS= read -r f; do
    p=${f%/tests/__init__.py}
    skipped "$p" || packages+=("$p")
  done < <(files '__init__.py' | grep '/tests/__init__\.py$')
  in_package() {
    local p
    for p in "${packages[@]}"; do
      [[ $1 == "$p"/* ]] && return 0
    done
    return 1
  }
  while IFS= read -r f; do
    [[ $f == *-test.py && ($f != tests/* || $f == tests/*/*) ]] && continue
    in_package "$f" || skipped "$f" || scripts+=("$f")
  done < <(files 'test_*.py' '*-test.py')
fi

if [[ $list_only -eq 1 ]]; then
  [[ ${#scripts[@]} -eq 0 ]] || printf '%s\n' "${scripts[@]}"
  for p in "${packages[@]}"; do
    printf '%s/tests\n' "$p"
  done
  exit 0
fi

if [[ ${#scripts[@]} -eq 0 && ${#packages[@]} -eq 0 ]]; then
  echo "run-tests: no $kind tests found" >&2
  exit 1
fi

# Every test as a label, a kind and a target, in the order they are listed: the scripts
# first, then the package directories.
labels=()
kinds=()
targets=()
for f in "${scripts[@]}"; do
  labels+=("$f")
  kinds+=("$kind")
  targets+=("$f")
done
for p in "${packages[@]}"; do
  labels+=("$p/tests")
  kinds+=(package)
  targets+=("$p")
done

# run_test <index>: run test <index> with its output on stdout and stderr; the status is the
# test's.
run_test() {
  case "${kinds[$1]}" in
    shell) timeout 900 "${targets[$1]}" ;;
    python) timeout 900 python3 -I "${targets[$1]}" ;;
    package) timeout 900 env -C "${targets[$1]}" python3 -m unittest discover -s tests -t . ;;
  esac
}

dir=$(mktemp -d)
trap 'kill $(jobs -p) 2>/dev/null; rm -rf "$dir"' EXIT
failed=()

# report <label> <code> <seconds> <output file>: print one line, show the output of a failure.
report() {
  if [[ $2 -eq 0 ]]; then
    echo "ok   $1 ($3 s)"
  else
    echo "FAIL $1 (exit $2)"
    sed 's/^/     /' "$4"
    failed+=("$1")
  fi
}

# One after the other: also what runs when bash is too old for `wait -n`.
run_serial() {
  local i start code
  for i in "${!labels[@]}"; do
    start=$SECONDS
    run_test "$i" >"$dir/out" 2>&1
    code=$?
    report "${labels[$i]}" "$code" "$((SECONDS - start))" "$dir/out"
  done
}

# Print the results of the tests from $next on that have ended, up to the first that has
# not, and move $next past them. A test writes its output to $dir/<i>.out and, when it has
# ended, "<code> <seconds>" to $dir/<i>.code (written whole, then renamed), so the results
# come in the order of the tests whatever order they end in.
next=0
flush() {
  local code seconds
  while [[ $next -lt ${#labels[@]} && -f "$dir/$next.code" ]]; do
    read -r code seconds <"$dir/$next.code"
    report "${labels[$next]}" "$code" "$seconds" "$dir/$next.out"
    next=$((next + 1))
  done
}

# $jobs at a time: a test starts when fewer than $jobs are running.
run_parallel() {
  local i running=0 start code
  for i in "${!labels[@]}"; do
    while [[ $running -ge $jobs ]]; do
      wait -n
      running=$((running - 1))
      flush
    done
    (
      start=$SECONDS
      run_test "$i" >"$dir/$i.out" 2>&1
      code=$?
      echo "$code $((SECONDS - start))" >"$dir/$i.tmp"
      mv "$dir/$i.tmp" "$dir/$i.code"
    ) &
    running=$((running + 1))
  done
  while [[ $running -gt 0 ]]; do
    wait -n
    running=$((running - 1))
    flush
  done
}

if [[ $jobs -gt 1 && (${BASH_VERSINFO[0]} -gt 4 || (${BASH_VERSINFO[0]} -eq 4 && ${BASH_VERSINFO[1]} -ge 3)) ]]; then
  run_parallel
else
  run_serial
fi

if [[ ${#failed[@]} -ne 0 ]]; then
  echo "run-tests: ${#failed[@]} $kind test(s) failed:" >&2
  printf '  %s\n' "${failed[@]}" >&2
  exit 1
fi
echo "run-tests: $kind ok"
