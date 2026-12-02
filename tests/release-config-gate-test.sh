#!/usr/bin/env bash
# Self-test for the gates in release-config-test.sh. A copy of the repository is
# changed the way a pull request would change it, and the config test must
# reject every wrong version of the change and accept the right one:
#   - a new workspace crate that is not in the Cargo.lock jsonpath, that does not
#     inherit the workspace version, or that is only half registered
#   - a jsonpath name that is not a workspace crate
#   - Cargo.toml bumped without Cargo.lock (CI builds with --locked)
#   - skip-changelog turned back on
#   - a tests/*.sh that no workflow runs, also when a comment names it
#   - a file named like a test that the runner does not find, a not-in-ci line with
#     no reason or for a missing file, and a workflow that stops calling the runner
#   - a doc that shows a flag versioning-impact.sh does not accept
# It must also accept a new tests/*-test.sh or test_*.py with no workflow change.
#
# Without this, the gates have only ever been seen green on the real repository.
#
# Needs git, tar and python3 >= 3.11. Run from anywhere:
#   tests/release-config-gate-test.sh

set -u

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
failures=0

fail() {
  echo "FAIL: $*" >&2
  failures=$((failures + 1))
}

# A copy of every tracked and not-ignored file, so a local run tests the
# working tree and CI tests the checkout.
mkdir "$tmp/base"
(cd "$root" && git ls-files -z --cached --others --exclude-standard | tar --null -T - -cf -) |
  tar -xf - -C "$tmp/base" 2>/dev/null
if [[ ! -f "$tmp/base/tests/release-config-test.sh" ]]; then
  echo "release-config-gate-test: cannot copy the repository (is $root a git checkout?)" >&2
  exit 1
fi

# edit <dir> <step>...: small, exact edits to a copy. Each step fails loudly if
# the text it expects is not there, so a changed file never turns a case into a
# no-op that passes.
edit() {
  local case_name
  case_name=$(basename "$1")
  if ! python3 -I - "$@" <<'PY'
import json
import re
import sys
from pathlib import Path

case, *steps = sys.argv[1:]
root = Path(case)


def add_member(member):
    """List a crate in the workspace members of the copy's Cargo.toml."""
    path = root / "Cargo.toml"
    text = path.read_text(encoding="utf-8")
    assert text.count("members = [\n") == 1, "workspace members list not found"
    path.write_text(text.replace("members = [\n", f'members = [\n    "{member}",\n'), encoding="utf-8")


for step in steps:
    kind, _, arg = step.partition("=")
    if kind == "new-crate":  # libs/<arg>/Cargo.toml inheriting the workspace version
        crate = root / "libs" / arg
        crate.mkdir(parents=True)
        add_member(f"libs/{arg}")
        (crate / "Cargo.toml").write_text(
            f'[package]\nname = "{arg}"\nversion.workspace = true\nedition = "2021"\n', encoding="utf-8")
    elif kind == "new-crate-own-version":
        crate = root / "libs" / arg
        crate.mkdir(parents=True)
        add_member(f"libs/{arg}")
        (crate / "Cargo.toml").write_text(
            f'[package]\nname = "{arg}"\nversion = "0.0.0"\nedition = "2021"\n', encoding="utf-8")
    elif kind == "lock-entry":  # a Cargo.lock package for <arg> at the workspace version
        version = re.search(r'(?m)^version = "([^"]+)"', (root / "Cargo.toml").read_text()).group(1)
        lock = root / "Cargo.lock"
        lock.write_text(lock.read_text() + f'\n[[package]]\nname = "{arg}"\nversion = "{version}"\n', encoding="utf-8")
    elif kind == "jsonpath-name":  # name <arg> in the Cargo.lock jsonpath
        path = root / "release-please-config.json"
        text = path.read_text(encoding="utf-8")
        old = ")].version"  # the end of the Cargo.lock jsonpath, the only one in the file
        assert text.count(old) == 1, "jsonpath tail not found"
        path.write_text(text.replace(old, f" || @.name.value=='{arg}'" + old), encoding="utf-8")
    elif kind == "config-skip-changelog":
        path = root / "release-please-config.json"
        text = path.read_text(encoding="utf-8")
        assert text.count('"skip-changelog": false') == 1, "skip-changelog setting not found"
        path.write_text(text.replace('"skip-changelog": false', '"skip-changelog": true'), encoding="utf-8")
    elif kind == "bump-cargo-toml-only":
        path = root / "Cargo.toml"
        text = path.read_text(encoding="utf-8")
        found = re.search(r'(?m)^version = "(\d+)\.(\d+)\.(\d+)"', text)
        assert found, "workspace version not found"
        major, minor, patch = found.groups()
        path.write_text(
            text[: found.start()] + f'version = "{major}.{minor}.{int(patch) + 1}"' + text[found.end():],
            encoding="utf-8")
    elif kind == "orphan-script":
        script = root / "tests" / arg
        script.write_text("#!/usr/bin/env bash\ntrue\n", encoding="utf-8")
        script.chmod(0o755)
    elif kind == "doc-bogus-flag":
        path = root / "docs" / "releasing.md"
        path.write_text(path.read_text(encoding="utf-8") + "\nTry `tests/versioning-impact.sh --bogus x`.\n", encoding="utf-8")
    elif kind == "comment-names-script":
        path = root / ".github/workflows/ci.yml"
        path.write_text(path.read_text(encoding="utf-8") + f"\n# see tests/{arg}\n", encoding="utf-8")
    elif kind == "new-file":  # an empty file at a repo-relative path
        path = root / arg
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/usr/bin/env bash\ntrue\n", encoding="utf-8")
        path.chmod(0o755)
    elif kind == "not-in-ci":  # a line for tests/not-in-ci.txt
        path = root / "tests" / "not-in-ci.txt"
        path.write_text(path.read_text(encoding="utf-8") + arg + "\n", encoding="utf-8")
    elif kind == "drop-runner":  # the workflow no longer runs the runner for one kind
        path = root / ".github/workflows/ci.yml"
        text = path.read_text(encoding="utf-8")
        step = f"      - run: tests/run-tests.sh {arg}\n"
        assert step in text, f"runner step for {arg} not found"
        path.write_text(text.replace(step, "      - run: true\n"), encoding="utf-8")
    else:
        sys.exit(f"unknown edit {kind}")
PY
  then
    fail "$case_name: the fixture edit did not apply, so the case proves nothing"
  fi
}

# case_dir <name>: a fresh copy of the repository.
case_dir() {
  cp -a "$tmp/base" "$tmp/$1"
  echo "$tmp/$1"
}

# run_gate <dir>: leaves status and err behind (stdout and stderr together).
run_gate() {
  err=$(bash "$1/tests/release-config-test.sh" 2>&1)
  status=$?
}

expect_rejected() { # <label> <needle>
  [[ $status -eq 1 ]] || fail "$1: exit $status, want 1"
  [[ $err == *"$2"* ]] || fail "$1: expected '$2' in: $err"
}

dir=$(case_dir baseline)
run_gate "$dir"
[[ $status -eq 0 ]] || fail "baseline: the repository itself is rejected: $err"

dir=$(case_dir crate-unregistered)
edit "$dir" new-crate=iris-newcrate
run_gate "$dir"
expect_rejected crate-unregistered "workspace member 'iris-newcrate' is missing from the Cargo.lock jsonpath"

dir=$(case_dir crate-not-in-lock)
edit "$dir" new-crate=iris-newcrate jsonpath-name=iris-newcrate
run_gate "$dir"
expect_rejected crate-not-in-lock "workspace member 'iris-newcrate' is not in Cargo.lock"

dir=$(case_dir crate-own-version)
edit "$dir" new-crate-own-version=iris-newcrate jsonpath-name=iris-newcrate lock-entry=iris-newcrate
run_gate "$dir"
expect_rejected crate-own-version "must set version.workspace = true"

dir=$(case_dir jsonpath-extra-name)
edit "$dir" jsonpath-name=iris-ghost
run_gate "$dir"
expect_rejected jsonpath-extra-name "names 'iris-ghost', which is not a workspace member"

dir=$(case_dir crate-complete)
edit "$dir" new-crate=iris-newcrate jsonpath-name=iris-newcrate lock-entry=iris-newcrate
run_gate "$dir"
[[ $status -eq 0 ]] || fail "crate-complete: a fully registered crate is rejected: $err"

dir=$(case_dir bump-without-lock)
edit "$dir" bump-cargo-toml-only=1
run_gate "$dir"
expect_rejected bump-without-lock "a version bump must change both"

dir=$(case_dir changelog-off)
edit "$dir" config-skip-changelog=1
run_gate "$dir"
expect_rejected changelog-off "skip-changelog must be false"

dir=$(case_dir doc-bogus-flag)
edit "$dir" doc-bogus-flag=1
run_gate "$dir"
expect_rejected doc-bogus-flag "shows versioning-impact.sh --bogus, which the script does not accept"

dir=$(case_dir orphan-script)
edit "$dir" orphan-script=orphan.sh
run_gate "$dir"
expect_rejected orphan-script "tests/orphan.sh is not run by any workflow step"

dir=$(case_dir orphan-script-named-in-comment)
edit "$dir" orphan-script=orphan.sh comment-names-script=orphan.sh
run_gate "$dir"
expect_rejected orphan-script-named-in-comment "tests/orphan.sh is not run by any workflow step"

dir=$(case_dir new-shell-test)
edit "$dir" new-file=tests/brand-new-test.sh
run_gate "$dir"
[[ $status -eq 0 ]] || fail "new-shell-test: a new tests/*-test.sh needs no workflow change, but is rejected: $err"

dir=$(case_dir new-python-test)
edit "$dir" new-file=services/iris-lamp/tests/test_brand_new.py
run_gate "$dir"
[[ $status -eq 0 ]] || fail "new-python-test: a new test_*.py needs no workflow change, but is rejected: $err"

dir=$(case_dir unfound-test)
edit "$dir" new-file=tools/reading/check_test.py
run_gate "$dir"
expect_rejected unfound-test "tools/reading/check_test.py is named like a test but tests/run-tests.sh does not find it"

dir=$(case_dir unfound-test-listed)
edit "$dir" new-file=tools/reading/check_test.py "not-in-ci=tools/reading/check_test.py   run by hand"
run_gate "$dir"
[[ $status -eq 0 ]] || fail "unfound-test-listed: a test listed in tests/not-in-ci.txt is rejected: $err"

dir=$(case_dir listed-without-reason)
edit "$dir" new-file=tools/reading/check_test.py not-in-ci=tools/reading/check_test.py
run_gate "$dir"
expect_rejected listed-without-reason "lists tools/reading/check_test.py without a reason"

dir=$(case_dir listed-but-missing)
edit "$dir" "not-in-ci=tools/reading/gone_test.py   removed"
run_gate "$dir"
expect_rejected listed-but-missing "lists tools/reading/gone_test.py, which does not exist"

for kind in shell python; do
  dir=$(case_dir "runner-dropped-$kind")
  edit "$dir" "drop-runner=$kind"
  run_gate "$dir"
  expect_rejected "runner-dropped-$kind" "no workflow step runs \`tests/run-tests.sh $kind\`"
done

if [[ $failures -ne 0 ]]; then
  echo "release-config-gate-test: $failures failure(s)" >&2
  exit 1
fi
echo "release-config-gate-test: ok"
