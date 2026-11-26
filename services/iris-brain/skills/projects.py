"""Project status from the T3 digest the t3-digest job keeps fresh: t3-digest.md (one
section per project and environment) and t3-aliases.json (every spoken or misheard name of a
project), both in <data dir>/context/. Reads two files; it never calls T3 or an agent. A
project the digest does not know, or a missing digest, goes to the agent, which has the live
thread tools. A project on a work environment returns work=True, and so does any answer that
holds one: the relay never posts or remembers it."""

import datetime
import json
import re

from ..core import Decline, Result
from ._text import clip

NAME = "project_status"
DESCRIPTION = (
    "Where a project stands: what is running, waiting on him, failed or last finished "
    "in its T3 threads, and its open pull requests. Takes the spoken project name."
)
ARGS = {
    "type": "object",
    "properties": {"project": {"type": "string", "minLength": 2, "maxLength": 60}},
    "required": ["project"],
}
STALE_S = 15 * 60  # the digest says to read the live thread when it is older than this
HEADING = re.compile(r"^## (.+?) @(\S+)( WORK)?\s*$")
GENERATED = re.compile(r"^generated (\S+?)Z?[,\s]", re.MULTILINE)
BULLET = re.compile(r"^- ([a-z A-Z]+): (.*)$")
SAID = {
    "running": "running",
    "waiting": "waiting on him",
    "failed": "failed",
    "last finished": "last finished",
}
MIN_LIKE = 4  # a name this short is matched whole only


def squash(name):
    """Letters and digits only, lower case: how the digest matches a spoken name."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def read_json(path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def entry_item(entry):
    """(env, project, work) of an alias table entry, or None when it names no place."""
    item = (entry.get("env"), entry.get("project"), bool(entry.get("work")))
    return item if item[0] and item[1] else None


def alias_pairs(table):
    """[(name, [entries])] from the table's "aliases" (a name to the places it means)."""
    aliases = table.get("aliases")
    if not isinstance(aliases, dict):
        return []
    return [
        (key, [e for e in entries if isinstance(e, dict)])
        for key, entries in aliases.items()
        if isinstance(entries, list)
    ]


def project_pairs(table):
    """[(name, [entry])] from the table's "projects": each entry under its project name and
    every one of its spoken names."""
    projects = table.get("projects")
    entries = (
        [e for e in projects if isinstance(e, dict)]
        if isinstance(projects, list)
        else []
    )
    return [
        (str(name), [entry])
        for entry in entries
        for name in [entry.get("project", ""), *(entry.get("names") or [])]
    ]


def closeness(have, want):
    """ "whole" when the two names are the same letters and digits, "loose" when one is
    inside the other (both at least MIN_LIKE long), else None."""
    if not have:
        return None
    if have == want:
        return "whole"
    inside = have in want or want in have
    return "loose" if inside and min(len(have), len(want)) >= MIN_LIKE else None


def add_items(into, entries):
    """Append each entry's (env, project, work) to `into` unless it has none or is there."""
    for item in map(entry_item, entries):
        if item is not None and item not in into:
            into.append(item)


def targets(spoken, table):
    """[(env, project, work)] the spoken name may mean, from the alias table, without
    repeats and in table order. Whole-name matches first; a looser match only when none is
    whole."""
    want = squash(spoken)
    found = {"whole": [], "loose": []}
    for key, entries in alias_pairs(table) + project_pairs(table):
        into = found.get(closeness(squash(key), want))
        if into is not None:
            add_items(into, entries)
    return found["whole"] or found["loose"]


def sections(text):
    """{(project, env): [(kind, rest), ...]} of the digest's Markdown."""
    found, current = {}, None
    for line in text.splitlines():
        head = HEADING.match(line)
        if head:
            current = (head.group(1), head.group(2))
            found[current] = []
        elif current and BULLET.match(line):
            kind, rest = BULLET.match(line).groups()
            found[current].append((kind, rest))
    return found


def title_of(rest):
    """The quoted thread title at the start of a bullet, or the clipped text."""
    quoted = re.match(r'"(.+?)"', rest)
    return clip(quoted.group(1) if quoted else rest, 70)


def phrase(kind, rest):
    """What one bullet of the digest says, or "" for a kind that says nothing."""
    if kind in SAID:
        return f"{SAID[kind]}: {title_of(rest)}"
    numbers = re.findall(r"#\d+", rest) if kind == "open PRs" else []
    return f"{len(numbers)} open pull requests" if numbers else ""


def say_section(project, bullets):
    parts = [p for p in (phrase(k, r) for k, r in bullets) if p]
    return (
        f"{project}: " + ("; ".join(parts[:4]) if parts else "no recent threads") + "."
    )


def age_note(digest, now):
    """A sentence when the digest is older than STALE_S, else ""."""
    found = GENERATED.search(digest)
    if not found:
        return ""
    try:
        made = datetime.datetime.fromisoformat(found.group(1)).replace(
            tzinfo=datetime.timezone.utc
        )
        age = (now.astimezone(datetime.timezone.utc) - made).total_seconds()
    except ValueError:
        return ""
    if age <= STALE_S:
        return ""
    return f" That is {round(age / 60)} minutes old."


def run(args, ctx):
    folder = ctx.data_dir / "context"
    table = read_json(folder / "t3-aliases.json")
    try:
        digest = (folder / "t3-digest.md").read_text()
    except OSError:
        digest = None
    if table is None or digest is None:
        raise Decline()
    found = targets(args["project"], table)[:2]
    if not found:
        raise Decline()
    have = sections(digest)
    said = [
        say_section(project, have.get((project, env), [])) for env, project, _ in found
    ]
    work = any(w for _, _, w in found)
    return Result(" ".join(said) + age_note(digest, ctx.now()), work=work)
