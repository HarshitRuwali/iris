#!/usr/bin/env bash
# The workflows are safe to run in a public repository (docs/publishing.md, "Workflows"):
# every workflow sets `permissions:`, none is triggered by `pull_request_target`, every
# `uses:` names a full commit SHA, every checkout drops its credentials, every job runs on the
# self-hosted runner labels and none on a GitHub-hosted label, and every job skips a pull
# request from a fork (the job-level `if:` names the head repository), because a self-hosted
# runner must never run code from a fork. WORKFLOW_DIR points the check at another directory
# (how it is tested).
set -u
cd "$(dirname "$0")/.." || exit 1
dir=${WORKFLOW_DIR:-.github/workflows}
fail=0
bad() { echo "FAIL: $*"; fail=1; }

shopt -s nullglob
files=("$dir"/*.yml "$dir"/*.yaml)
[ "${#files[@]}" -gt 0 ] || { echo "FAIL: no workflow under $dir"; exit 1; }
for f in "${files[@]}"; do
  grep -qE '^permissions:' "$f" || bad "$f: no top-level permissions"
  grep -qE 'pull_request_target' "$f" && bad "$f: uses pull_request_target"
  while IFS= read -r line; do
    case "$line" in ./*|docker://*) continue ;; esac
    grep -qE '@[0-9a-f]{40}( |$)' <<<"$line" || bad "$f: not pinned to a commit SHA: $line"
  done < <(grep -oE 'uses: *[^ #]+' "$f" | sed -E 's/^uses: *//')
  # A container image the workflow runs (container:, image:, or a registry path in a step) is
  # pinned by digest, like the actions are pinned by SHA.
  while IFS= read -r ref; do
    grep -qE '@sha256:[0-9a-f]{64}$' <<<"$ref" || bad "$f: image not pinned by digest: $ref"
  done < <({
    grep -oE '^ *(container|image): *[^ #]+' "$f" | sed -E 's/^ *(container|image): *//'
    grep -oE '(ghcr\.io|docker\.io|quay\.io|registry\.[a-z0-9.-]+)/[^ "#]+' "$f"
  } | sort -u)
  python3 -I - "$f" <<'PY' || fail=1
import re
import sys

lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
bad = 0
for i, line in enumerate(lines):
    if "uses: actions/checkout@" not in line:
        continue
    step_indent = len(line) - len(line.lstrip()) + 2
    block = []
    for nxt in lines[i + 1 :]:
        if nxt.strip() and len(nxt) - len(nxt.lstrip()) < step_indent:
            break
        block.append(nxt)
    if not any(re.search(r"persist-credentials:\s*false", b) for b in block):
        print(f"FAIL: {sys.argv[1]}:{i + 1}: checkout keeps its credentials")
        bad = 1
sys.exit(bad)
PY
  python3 -I - "$f" <<'PY' || fail=1
import re
import sys

RUNNER = "[self-hosted, linux, x64, iris-ci]"
GUARD = "github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository"
path = sys.argv[1]
lines = open(path, encoding="utf-8").read().splitlines()
jobs = {}
name = None
in_jobs = False
for line in lines:
    if re.match(r"^\S", line):
        in_jobs = line.rstrip() == "jobs:"
        name = None
    elif in_jobs:
        found = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if found:
            name = found.group(1)
            jobs[name] = []
        elif name:
            jobs[name].append(line)
bad = 0
if not jobs:
    print(f"FAIL: {path}: no jobs found")
    bad = 1
for job, body in jobs.items():
    runs_on = [m.group(1).strip() for m in map(re.compile(r"^    runs-on:\s*(.*?)\s*(#.*)?$").match, body) if m]
    if runs_on != [RUNNER]:
        print(f"FAIL: {path}: job {job}: runs-on must be exactly {RUNNER}, found {runs_on}")
        bad = 1
    guards = [b for b in body if re.match(r"^    if:", b) and GUARD in b]
    if not guards:
        print(f"FAIL: {path}: job {job}: no job-level `if:` that skips pull requests from forks")
        bad = 1
sys.exit(bad)
PY
done
[ "$fail" -eq 0 ] && echo "workflow-safety-test: ok"
exit "$fail"
