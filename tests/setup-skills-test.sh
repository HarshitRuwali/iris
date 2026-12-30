#!/usr/bin/env bash
# The skills under skills/ (the setup skills and the listed development skills) stay whole and in
# step with the code:
#   a. every folder under skills/ has a SKILL.md whose front matter names the folder and
#      has a description
#   b. every skill has the sections an agent relies on and points at the ground rules
#   c. every skill named anywhere under skills/ or in AGENTS.md exists, and the entry skill
#      names every part
#   d. every component given to deploy/voice/install.sh is one the installer has
#   e. every unit a skill names is one this repo ships, or a known unit of another program
#   f. every IRIS_ setting a skill names is one the code or the docs outside skills/ know
#   g. .claude/skills is a link to skills/, so agents that look there find them
#   h. every repo path a skill or AGENTS.md names in backticks exists
# The development skills (DEV_SKILLS) work on the code instead of setting a machine up, so b and
# the entry skill's list in c do not apply to them (the em dash check does). Every other check
# applies to every skill, and each listed development skill must exist.
# SETUP_SKILLS_DIR points the test at another copy of the skills (used to see it fail).
set -u
cd "$(dirname "$0")/.." || exit 1
exec python3 -I - "${SETUP_SKILLS_DIR:-skills}" <<'PY'
import os
import re
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
fails = []


def fail(check, text):
    fails.append(f"FAIL {check}: {text}")


SECTIONS = (
    "## Ask the person",
    "## Needs root",
    "## Check first",
    "## Steps",
    "## Verify",
    "## Tell the person",
    "## When it goes wrong",
)
ENTRY = "iris-setup"
DEV_SKILLS = {"iris-dev", "iris-voice-debug"}
RULES = "skills/iris-setup/RULES.md"
# Units of other programs that a skill may name.
OTHER_UNITS = {
    "hermes-gateway.service",
    "bluetooth.service",
    "t3code.service",
    "soloist.service",
    "hermes-model-queue.service",
    "pipewire.service",
    "pipewire-pulse.service",
    "wireplumber.service",
    "default.target",
}
tracked = subprocess.run(
    ["git", "ls-files"], capture_output=True, text=True, check=True
).stdout.split("\n")
shipped_units = {Path(p).name for p in tracked if re.search(r"\.(service|timer)$", p)}
components = {Path(p).stem for p in tracked if re.fullmatch(r"deploy/voice/components/[^/]+\.sh", p)}
outside = "\n".join(
    Path(p).read_text(encoding="utf-8", errors="ignore")
    for p in tracked
    if p and not p.startswith("skills/") and not p.startswith("tests/setup-skills-test")
    and re.search(r"\.(py|rs|sh|md|service|timer|example|toml|yaml|json)$", p)
    and Path(p).is_file()
)

dirs = sorted(p for p in root.iterdir() if p.is_dir())
names = {p.name for p in dirs}
if not dirs:
    fail("a", f"no skill folder under {root}")
texts = {}
for folder in dirs:
    skill = folder / "SKILL.md"
    if not skill.is_file():
        fail("a", f"{folder} has no SKILL.md")
        continue
    text = skill.read_text(encoding="utf-8")
    texts[folder.name] = text
    front = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not front:
        fail("a", f"{skill} does not start with front matter")
        continue
    name = re.search(r"^name: (.+)$", front.group(1), re.M)
    description = re.search(r"^description: (.+)$", front.group(1), re.M)
    if not name or name.group(1).strip() != folder.name:
        fail("a", f"{skill}: name is not the folder name {folder.name}")
    if not description or not 40 <= len(description.group(1).strip()) <= 1024:
        fail("a", f"{skill}: the description is missing, under 40 or over 1024 characters")
    if folder.name not in DEV_SKILLS:
        for section in SECTIONS:
            if not re.search(rf"^{re.escape(section)}\s*$", text, re.M):
                fail("b", f"{skill} has no section '{section}'")
        if RULES not in text:
            fail("b", f"{skill} does not point at {RULES}")
    if chr(0x2014) in text:
        fail("b", f"{skill} holds an em dash")

rules = root / ENTRY / "RULES.md"
if not rules.is_file():
    fail("b", f"{rules} is missing")

# c. names of skills
mentions = dict(texts)
agents = Path("AGENTS.md")
if agents.is_file():
    mentions["AGENTS.md"] = agents.read_text(encoding="utf-8")
for where, text in mentions.items():
    for named in set(re.findall(r"\biris-setup(?:-[a-z0-9]+)+\b", text)):
        if named not in names:
            fail("c", f"{where} names the skill {named}, which does not exist")
entry = texts.get(ENTRY, "")
for name in sorted(DEV_SKILLS - names):
    fail("a", f"the development skill {name} is listed in DEV_SKILLS and is not under {root}")
for name in sorted(names - {ENTRY} - DEV_SKILLS):
    if f"`{name}`" not in entry:
        fail("c", f"the entry skill does not name `{name}`")

FLAG = re.compile(r"--[a-z-]+")
for name, text in texts.items():
    # d. installer components: the words after install.sh, in a backticked span or on a
    # command line of a code block (prose around a bare mention is not a command)
    spans = re.findall(r"`(deploy/voice/install\.sh[^`\n]*)`", text)
    spans += re.findall(r"^\s*(deploy/voice/install\.sh[^\n]*)$", text, re.M)
    for span in spans:
        command = re.split(r"\s(?:#|&&|\|\||[;|])", span)[0]
        for word in command.split()[1:]:
            if FLAG.fullmatch(word) or word.startswith("<") or word == "all":
                continue
            if not re.fullmatch(r"[a-z0-9-]+", word):
                break
            if word not in components:
                fail("d", f"{name}: install.sh has no component '{word}'")
    # e. units
    for unit in set(re.findall(r"\b[a-z0-9@-]+\.(?:service|timer)\b", text)):
        base = re.sub(r"@[a-z0-9-]*\.", "@.", unit)
        if unit not in shipped_units and base not in shipped_units and unit not in OTHER_UNITS:
            fail("e", f"{name} names the unit {unit}, which this repo does not ship")
    # f. settings
    for setting in set(re.findall(r"\bIRIS_[A-Z0-9_]{3,}\b", text)):
        if setting not in outside:
            fail("f", f"{name} names the setting {setting}, which nothing outside skills/ knows")

# h. repo paths in backticks: a first path part that is a tracked top-level folder
tops = {p.split("/")[0] for p in tracked if "/" in p and not p.startswith(".")}
for where, text in mentions.items():
    for path in set(re.findall(r"`((?:%s)/[A-Za-z0-9_./-]+)`" % "|".join(sorted(tops)), text)):
        if not Path(path.rstrip("/")).exists():
            fail("h", f"{where} names the path {path}, which does not exist")

# g. the link
if root == Path("skills"):
    link = Path(".claude/skills")
    if not link.is_symlink() or os.readlink(link) != "../skills":
        fail("g", ".claude/skills is not a link to ../skills")

if fails:
    print("\n".join(fails))
    sys.exit(1)
print(f"setup skills ok ({len(texts)} skills)")
PY
