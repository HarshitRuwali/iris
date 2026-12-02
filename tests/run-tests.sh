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
#   tests/run-tests.sh shell             run the shell tests
#   tests/run-tests.sh python            run the Python tests
#   tests/run-tests.sh shell --list      print what would run, one per line
#
# Exits 1 when a test fails or when nothing is found, 2 on a usage error.

set -u

cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1

usage() {
  sed -n '2,/^$/s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"
}

kind=${1:-}
list_only=0
case "$kind" in
  shell | python) ;;
  -h | --help)
    usage
    exit 0
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac
case "${2:-}" in
  "") ;;
  --list) list_only=1 ;;
  *)
    usage >&2
    exit 2
    ;;
esac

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

out=$(mktemp)
trap 'rm -f "$out"' EXIT
failed=()

# run_one <label> <command...>: run a test, print one line, show the output of a failure.
run_one() {
  local label=$1 start=$SECONDS code
  shift
  if timeout 900 "$@" >"$out" 2>&1; then
    echo "ok   $label ($((SECONDS - start)) s)"
  else
    code=$?
    echo "FAIL $label (exit $code)"
    sed 's/^/     /' "$out"
    failed+=("$label")
  fi
}

for f in "${scripts[@]}"; do
  if [[ $kind == shell ]]; then
    run_one "$f" "$f"
  else
    run_one "$f" python3 -I "$f"
  fi
done
for p in "${packages[@]}"; do
  run_one "$p/tests" env -C "$p" python3 -m unittest discover -s tests -t .
done

if [[ ${#failed[@]} -ne 0 ]]; then
  echo "run-tests: ${#failed[@]} $kind test(s) failed:" >&2
  printf '  %s\n' "${failed[@]}" >&2
  exit 1
fi
echo "run-tests: $kind ok"
