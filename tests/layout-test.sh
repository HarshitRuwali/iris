#!/usr/bin/env bash
# Layout and dependency direction (README "Layout" and "Dependencies"). Standard library
# only; needs python >= 3.11 for tomllib. Prints one "FAIL <check>: <message>" line per
# problem and exits 1, or prints "layout ok". The tracked file set comes from git.
#   a. every tracked top-level folder is in the README Layout block, and every top-level
#      folder listed there exists; no folder is named for a language or for nothing
#   b. every folder under services/ and libs/ has a tracked README.md of its own
#   c. the Cargo workspace members are exactly the crates under services/ and libs/, and
#      no other Cargo.toml is tracked
#   d. path dependencies point into libs/ only (nothing depends on a service)
#   e. code under services/ and libs/ does not reach deploy/, .github/ or
#      tests/, and does not climb out of its folder with a literal ../.. or parents[N]
#      (N >= 2), except in a component's own tests/ folder, which may climb to read a
#      lib's fixtures and the build output; libs/ do not name services/; a service does
#      not name another; services/iris-autodeploy may name deploy/voice/install.sh, the
#      installer it runs, and .github/workflows/ci.yml, whose job names are the checks it
#      requires (its src/ci.rs test reads that file from the repo root)
#   f. files under deploy/ do not read tests/ or .github/
# Markdown is exempt from e and f: a prose pointer is not a dependency.
set -u
cd "$(dirname "$0")/.." || exit 1
exec python3 -I - <<'PY'
import os
import re
import subprocess
import sys
from pathlib import Path

if sys.version_info < (3, 11):
    print("FAIL layout: needs python >= 3.11 (tomllib)")
    sys.exit(1)
import tomllib

root = Path.cwd().resolve()
fails = []


def fail(check, message):
    fails.append(f"FAIL {check}: {message}")


out = subprocess.run(
    ["git", "ls-files", "-z"], capture_output=True, text=True, check=True
).stdout
tracked = sorted(p for p in out.split("\0") if p and os.path.isfile(p))
parents = ("services", "libs")


def children(parent):
    """Folders directly under `parent` that hold a tracked file."""
    prefix = parent + "/"
    return sorted(
        {p.split("/")[1] for p in tracked if p.startswith(prefix) and p.count("/") >= 2}
    )


# The first fenced block under the README "## Layout" heading.
readme = Path("README.md").read_text(encoding="utf-8")
found = re.search(r"^## Layout\b.*?^```[^\n]*\n(.*?)^```", readme, re.S | re.M)
block = found.group(1) if found else ""
if not found:
    fail("a", "README.md has no code block under the '## Layout' heading")


# a. top-level folders
top = sorted({p.split("/")[0] for p in tracked if "/" in p and not p.startswith(".")})
bad_names = {
    "python", "rust", "go", "js", "ts", "node", "src", "lib", "bin", "bins",
    "crates", "misc", "utils", "common", "stuff", "scripts",
}
at_line_start = set(re.findall(r"^([A-Za-z0-9_.-]+)/", block, re.M))
for name in top:
    if name not in at_line_start:
        fail("a", f"top-level folder {name}/ is not in the README Layout block")
    if name in bad_names:
        fail("a", f"{name}/ is named for a language or for nothing; name it for what it holds")
for name in sorted(at_line_start - set(top)):
    fail("a", f"README Layout lists {name}/ but no tracked top-level folder has that name")

# b. components
for parent in parents:
    for name in children(parent):
        if f"{parent}/{name}/README.md" not in tracked:
            fail("b", f"{parent}/{name}/ has no README.md")

# c. workspace members
cargo = tomllib.loads(Path("Cargo.toml").read_text(encoding="utf-8"))
members = set()
for entry in cargo.get("workspace", {}).get("members", []):
    for path in root.glob(entry):
        members.add(path.relative_to(root).as_posix())
crates = {
    f"{parent}/{name}"
    for parent in ("services", "libs")
    for name in children(parent)
    if f"{parent}/{name}/Cargo.toml" in tracked
}
for path in sorted(crates - members):
    fail("c", f"{path} has a Cargo.toml but is not a workspace member")
for path in sorted(members - crates):
    fail("c", f"workspace member {path} is not a crate under services/ or libs/")
for p in tracked:
    if os.path.basename(p) == "Cargo.toml" and p != "Cargo.toml":
        if not re.fullmatch(r"(services|libs)/[^/]+/Cargo\.toml", p):
            fail("c", f"{p}: a Cargo.toml outside services/<name>/ and libs/<name>/")

# d. path dependencies stay inside libs/
ws_deps = cargo.get("workspace", {}).get("dependencies", {})
dep_tables = ("dependencies", "dev-dependencies", "build-dependencies")


def dep_tables_of(manifest):
    for table in dep_tables:
        yield table, manifest.get(table, {})
    for cfg, spec in manifest.get("target", {}).items():
        for table in dep_tables:
            yield f"target.{cfg}.{table}", spec.get(table, {})


for member in sorted(members):
    manifest_path = Path(member) / "Cargo.toml"
    if not manifest_path.is_file():
        continue
    manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    for table, deps in dep_tables_of(manifest):
        for name, spec in deps.items():
            if not isinstance(spec, dict):
                continue
            if "path" in spec:
                target = (root / member / spec["path"]).resolve()
            elif spec.get("workspace") is True and isinstance(ws_deps.get(name), dict) and "path" in ws_deps[name]:
                target = (root / ws_deps[name]["path"]).resolve()
            else:
                continue
            try:
                rel = target.relative_to(root)
            except ValueError:
                fail("d", f"{manifest_path} [{table}] {name}: path leaves the repo")
                continue
            if rel.parts[:1] != ("libs",) or len(rel.parts) != 2 or not target.is_dir():
                fail("d", f"{manifest_path} [{table}] {name}: depends on {rel.as_posix()}, which is not a folder directly under libs/")


def text_lines(path):
    """The lines of a tracked text file; a binary file has none."""
    data = Path(path).read_bytes()
    if b"\0" in data:
        return []
    return data.decode("utf-8", "replace").splitlines()


def code_files(prefixes):
    for p in tracked:
        if p.split("/")[0] in prefixes and not p.lower().endswith(".md"):
            yield p


# e. code reads nothing from deploy/ or .github/ and does not reach the repo root
deploy_ref = re.compile(r"(^|[^A-Za-z0-9_-])(\.\./)*(deploy|\.github)/")
up_ref = re.compile(r"\.\./\.\.")
# A component's own tests/ folder: it may climb to the repo root (a lib's fixtures, target/).
own_tests = re.compile(r"(services|libs)/[^/]+/tests/")
parents_ref = re.compile(r"parents\[\s*(\d+)\s*\]")
lib_up_ref = re.compile(r"(^|[^A-Za-z0-9_-])(\.\./)*(services)/")
# A repo-root tests/ path; a component's own tests/ (./tests, x/tests, parent / "tests") is fine.
tests_ref = re.compile(r"(^|[^/A-Za-z0-9_.-])(tests)/")
service_ref = re.compile(r"(^|[^A-Za-z0-9_-])services/([A-Za-z0-9_-]+)/")
for p in code_files(parents):
    top_dir, name = p.split("/")[:2]
    for number, line in enumerate(text_lines(p), 1):
        where = f"{p}:{number}"
        # The one program that runs the installer names it; nothing else in deploy/ is read.
        deploy_scan = line
        if p.startswith("services/iris-autodeploy/"):
            deploy_scan = deploy_scan.replace("deploy/voice/install.sh", "install.sh")
            deploy_scan = deploy_scan.replace(".github/workflows/ci.yml", "ci.yml")
        hit = deploy_ref.search(deploy_scan)
        if hit:
            fail("e", f"{where}: reference to {hit.group(3)}/")
        # A crate may reach a lib with path = "../../libs/<name>"; check d verifies those.
        scan = line
        if os.path.basename(p) == "Cargo.toml":
            scan = scan.replace('"../../libs/', '"libs/')
        if up_ref.search(scan) and not own_tests.match(p) and p != "services/iris-autodeploy/src/ci.rs":
            fail("e", f"{where}: '../..' reaches the repo root")
        for n in parents_ref.findall(line):
            if int(n) >= 2 and not own_tests.match(p):
                fail("e", f"{where}: parents[{n}] reaches the repo root")
        hit = tests_ref.search(line)
        if hit:
            fail("e", f"{where}: reference to {hit.group(2)}/")
        if top_dir == "libs":
            hit = lib_up_ref.search(line)
            if hit:
                fail("e", f"{where}: a lib names {hit.group(3)}/")
        if top_dir == "services":
            for hit in service_ref.finditer(line):
                if hit.group(2) != name:
                    fail("e", f"{where}: service {name} names services/{hit.group(2)}/")

# f. deploy/ reads nothing from tests/ or .github/
test_ref = re.compile(r"(^|[^A-Za-z0-9_-])(\.\./)*(tests|\.github)/")
for p in code_files(("deploy",)):
    for number, line in enumerate(text_lines(p), 1):
        hit = test_ref.search(line)
        if hit:
            fail("f", f"{p}:{number}: reference to {hit.group(3)}/")

if fails:
    print("\n".join(fails))
    sys.exit(1)
print("layout ok")
PY
