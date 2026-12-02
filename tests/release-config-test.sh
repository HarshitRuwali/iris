#!/usr/bin/env bash
# The release-please setup must stay consistent with the Cargo workspace. CI
# runs this on every PR and on master, because the release PR itself shows no CI
# (GITHUB_TOKEN PRs do not trigger workflows). Checks:
#   a. release-please-config.json and .release-please-manifest.json parse; the
#      config has exactly one package "."; every manifest key is a config package
#   b. every workspace member inherits its version (version.workspace = true)
#   c. the package names in the Cargo.lock extra-file jsonpath are exactly the
#      workspace members, so a new crate cannot be missed
#   d. the Cargo.toml workspace version equals every member's version in Cargo.lock
#      and the manifest version (0.0.0 until the first release)
#   e. extra-files carries the Cargo.toml and Cargo.lock entries with the
#      jsonpaths release-please can evaluate
#   f. release-type is simple, skip-changelog is false (the release PR edits
#      CHANGELOG.md), tags are vX.Y.Z (no component, with
#      the v), initial-version is 0.1.0 until the manifest has a "." entry, and
#      bump-minor-pre-major is true (1.0.0 is the public release, so a breaking
#      change below it bumps the minor and only Release-As reaches 1.0.0)
#   g. every tests/*.sh is run by a workflow step, and the flags the
#      docs show for versioning-impact.sh exist
# Needs python3 >= 3.11 (tomllib); nothing else.
set -u
cd "$(dirname "$0")/.." || exit 1
exec python3 -I - <<'PY'
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

if sys.version_info < (3, 11):
    print("FAIL: python3 >= 3.11 is required (tomllib)")
    sys.exit(1)

failures = []


def fail(check, message):
    failures.append(f"FAIL {check}: {message}")


CONFIG = "release-please-config.json"
MANIFEST = ".release-please-manifest.json"

# a. both JSON files parse; one package "."; manifest keys are config packages.
config = manifest = None
for name in (CONFIG, MANIFEST):
    try:
        data = json.loads(Path(name).read_text())
    except (OSError, ValueError) as err:
        fail("a", f"{name} does not parse: {err}")
        continue
    if name == CONFIG:
        config = data
    else:
        manifest = data
packages = config.get("packages", {}) if isinstance(config, dict) else {}
if config is not None and set(packages) != {"."}:
    fail("a", f'{CONFIG} packages must be exactly {{"."}} (one version for the whole repo), got {sorted(packages)}')
if isinstance(manifest, dict):
    for key in manifest:
        if key not in packages:
            fail("a", f"{MANIFEST} key {key!r} is not a package in {CONFIG}")
elif manifest is not None:
    fail("a", f"{MANIFEST} must be a JSON object")
pkg = packages.get(".", {})

# b. every workspace member inherits the workspace version.
root = tomllib.loads(Path("Cargo.toml").read_text())
workspace = root.get("workspace", {})
workspace_version = workspace.get("package", {}).get("version")
if workspace_version is None:
    fail("b", "Cargo.toml has no [workspace.package] version")
members = {}  # package name -> Cargo.toml path
for pattern in workspace.get("members", []):
    for directory in sorted(Path(".").glob(pattern)):
        manifest_path = directory / "Cargo.toml"
        if not manifest_path.is_file():
            fail("b", f"workspace member {directory} has no Cargo.toml")
            continue
        member = tomllib.loads(manifest_path.read_text())["package"]
        members[member["name"]] = manifest_path
        if member.get("version") != {"workspace": True}:
            fail("b", f"{manifest_path} must set version.workspace = true, otherwise the workspace version bump does not reach {member['name']}")
if not members:
    fail("b", "no workspace members found")

# c. the Cargo.lock jsonpath names exactly the workspace members.
# (Skipped when the config did not parse: check a already reported that.)
extra = pkg.get("extra-files", [])
entries = {e.get("path"): e for e in extra if isinstance(e, dict)}
lock_path = entries.get("Cargo.lock", {}).get("jsonpath", "")
lock_names = re.findall(r"@\.name\.value=='([^']+)'", lock_path)
if config is not None:
    for name in sorted(set(members) - set(lock_names)):
        fail("c", f"workspace member {name!r} is missing from the Cargo.lock jsonpath in {CONFIG}; its Cargo.lock version would not be bumped and `cargo build --locked` would fail after a release")
    for name in sorted(set(lock_names) - set(members)):
        fail("c", f"the Cargo.lock jsonpath in {CONFIG} names {name!r}, which is not a workspace member")
    if len(lock_names) != len(set(lock_names)):
        fail("c", "the Cargo.lock jsonpath names a package more than once")

# d. one version everywhere.
lock = tomllib.loads(Path("Cargo.lock").read_text())
lock_versions = {p["name"]: p.get("version") for p in lock.get("package", [])}
for name in sorted(members):
    if name not in lock_versions:
        fail("d", f"workspace member {name!r} is not in Cargo.lock (run cargo update --workspace)")
    elif lock_versions[name] != workspace_version:
        fail("d", f"Cargo.lock has {name} {lock_versions[name]} but Cargo.toml workspace version is {workspace_version}; a version bump must change both")
expected = manifest.get(".", "0.0.0") if isinstance(manifest, dict) else "0.0.0"
if workspace_version != expected:
    fail("d", f"Cargo.toml workspace version is {workspace_version} but {MANIFEST} says {expected} (0.0.0 when the manifest has no \".\" entry)")

# e. extra-files entries and their exact jsonpaths (skipped when the config did not parse).
if config is not None:
    want_toml = "$.workspace.package.version"
    if len([e for e in extra if isinstance(e, dict) and e.get("path") == "Cargo.toml"]) != 1:
        fail("e", "extra-files must have exactly one Cargo.toml entry")
    elif entries["Cargo.toml"] != {"type": "toml", "path": "Cargo.toml", "jsonpath": want_toml}:
        fail("e", f"the Cargo.toml extra-file must be type toml with jsonpath {want_toml!r}, got {entries['Cargo.toml']}")
    if len([e for e in extra if isinstance(e, dict) and e.get("path") == "Cargo.lock"]) != 1:
        fail("e", "extra-files must have exactly one Cargo.lock entry (without it Cargo.lock keeps the old version and `cargo build --locked` fails)")
    else:
        names = lock_names if set(lock_names) == set(members) else sorted(members)
        want_lock = "$.package[?(" + " || ".join(f"@.name.value=='{n}'" for n in names) + ")].version"
        got = entries["Cargo.lock"]
        if got.get("type") != "toml" or lock_path != want_lock:
            fail("e", f"the Cargo.lock extra-file must be type toml with jsonpath {want_lock!r} (release-please parses TOML into objects, so the name is matched as @.name.value; @.name==... matches nothing), got {got}")

# f. release type and tag shape. A package value overrides a top-level one.
def option(key):
    return pkg.get(key, config.get(key) if isinstance(config, dict) else None)


if config is not None:
    if option("release-type") != "simple":
        fail("f", f"release-type must be \"simple\" (it only maintains the files in extra-files), got {option('release-type')!r}")
    if option("skip-changelog") is not False:
        fail("f", f"skip-changelog must be false: the release PR edits CHANGELOG.md, got {option('skip-changelog')!r}")
    if option("include-component-in-tag") is not False:
        fail("f", f"include-component-in-tag must be false so tags are vX.Y.Z, got {option('include-component-in-tag')!r}")
    if option("include-v-in-tag") is not True:
        fail("f", f"include-v-in-tag must be true so tags are vX.Y.Z, got {option('include-v-in-tag')!r}")
    if not (isinstance(manifest, dict) and "." in manifest) and option("initial-version") != "0.1.0":
        fail("f", f"initial-version must be \"0.1.0\" until {MANIFEST} has a \".\" entry (the first release), got {option('initial-version')!r}")
    if option("bump-minor-pre-major") is not True:
        fail("f", f"bump-minor-pre-major must be true so a breaking change below 1.0.0 bumps the minor (1.0.0 is the public release, reached only with Release-As), got {option('bump-minor-pre-major')!r}")

# g. every test file is run. tests/run-tests.sh finds tests by name and a workflow step
# must run it for both kinds; a script under tests/ that it does not find needs its own
# workflow step; a file named like a test anywhere else must be found by it or be listed
# in tests/not-in-ci.txt with the reason. Only the first words of a single-line `run:`
# count, so a comment that names a script does not.
runs = set()
for workflow in sorted(Path(".github/workflows").glob("*.yml")):
    for line in re.findall(r"^\s*(?:-\s*)?run:\s*(.+)$", workflow.read_text(), re.M):
        runs.add(line.split()[0])
        runs.add(" ".join(line.split()[:2]))
found = set()
for kind in ("shell", "python"):
    if f"tests/run-tests.sh {kind}" not in runs:
        fail("g", f"no workflow step runs `tests/run-tests.sh {kind}`")
    listed = subprocess.run(["tests/run-tests.sh", kind, "--list"], capture_output=True, text=True)
    if listed.returncode != 0:
        fail("g", f"tests/run-tests.sh {kind} --list failed: {listed.stderr.strip()}")
    found |= set(listed.stdout.split())
not_in_ci = set()
if Path("tests/not-in-ci.txt").is_file():
    for line in Path("tests/not-in-ci.txt").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            name, _, reason = line.strip().partition(" ")
            if not reason.strip():
                fail("g", f"tests/not-in-ci.txt lists {name} without a reason")
            if not Path(name).exists():
                fail("g", f"tests/not-in-ci.txt lists {name}, which does not exist")
            not_in_ci.add(name)
SKIP_DIRS = {"target", "node_modules", "__pycache__", "fixtures"}
TEST_NAME = re.compile(r"^(test_.*\.py|.*[-_]test\.(py|sh))$")
for path in sorted(Path(".").rglob("*")):
    parts = path.parts
    if any(part.startswith(".") or part in SKIP_DIRS for part in parts[:-1]) or not path.is_file():
        continue
    name = path.as_posix()
    in_tests = len(parts) == 2 and parts[0] == "tests" and path.suffix == ".sh"
    if not (in_tests or TEST_NAME.match(path.name)):
        continue
    in_package = any(f"{parent.as_posix()}/tests" in found for parent in path.parents)
    if name in found or name in runs or name in not_in_ci or in_package:
        continue
    if in_tests:
        fail("g", f"{name} is not run by any workflow step in .github/workflows/")
    else:
        fail("g", f"{name} is named like a test but tests/run-tests.sh does not find it; "
                  "rename it, give it a workflow step, or list it in tests/not-in-ci.txt with the reason")
impact = Path("tests/versioning-impact.sh").read_text() if Path("tests/versioning-impact.sh").is_file() else ""
for doc in ("README.md", "docs/releasing.md"):
    text = Path(doc).read_text()
    for flag in sorted(set(re.findall(r"versioning-impact\.sh (--[a-z-]+)", text))):
        if f'"{flag}"' not in impact:
            fail("g", f"{doc} shows versioning-impact.sh {flag}, which the script does not accept")

if failures:
    print("\n".join(failures))
    sys.exit(1)
print("release-config-test: ok")
PY
