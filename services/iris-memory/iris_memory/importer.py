"""Seeding: the owner-stated facts in seed.json and a one-time import of Hermes's notes.

Both build a plan first (`Planned`: create, or skip with a reason) and only `apply_plan` writes.
The Hermes source files are opened read-only and never changed. A `§` line separates entries in
USER.md and MEMORY.md; the topic files (MEMORY_*.md) are split at their `##` headings.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import guard
from .memory import Memory
from .store import MAX_BODY, MAX_DESCRIPTION, TYPES, ValidationError, one_line, slug

SEED_FILE = Path(__file__).with_name("seed.json")
HERMES_DIR = "~/.hermes/memories"
EXCLUDED = {
    "MEMORY_STACK.md": "how-to for a service, derivable from its repo",
    "DASHBOARD.md": "a weekly tracker, transient",
    "IRIS_BLINDSPOTS.md": "an audit report of one day, not a standing fact",
}
TYPE_BY_FILE = {
    "USER.md": "user",
    "MEMORY_CAREER.md": "project",
    "MEMORY_PROJECTS.md": "project",
    "MEMORY_AUTOMATION.md": "project",
}
SEPARATOR = re.compile(r"^§\s*$", re.MULTILINE)
HEADING = re.compile(r"^##+\s+(.*)$", re.MULTILINE)


@dataclass
class Planned:
    status: str  # "create" or "skip"
    type: str
    name: str
    description: str
    body: str
    source: str
    reason: str = ""

    def line(self) -> str:
        why = f" ({self.reason})" if self.reason else ""
        return f"{self.status:6} [{self.type}] {self.name}: {self.description}{why}"


def _plain(text: str) -> str:
    return one_line(re.sub(r"[*`#>]", "", text))


def _first_sentence(text: str, limit: int = MAX_DESCRIPTION - 40) -> str:
    flat = _plain(text)
    cut = re.split(r"(?<=[.!?])\s", flat, maxsplit=1)[0]
    if len(cut) <= limit:
        return cut
    return cut[:limit].rsplit(" ", 1)[0].rstrip(",;:-") + "..."


def _unique(name: str, taken: set[str]) -> str:
    base, number = name, 2
    while name in taken:
        name = f"{base}-{number}"[:80]
        number += 1
    taken.add(name)
    return name


def _plan_entry(
    memory: Memory,
    kind: str,
    name: str,
    description: str,
    body: str,
    source: str,
    taken: set[str],
) -> Planned:
    try:
        name = _unique(slug(name), taken)
    except ValidationError as err:
        return Planned("skip", kind, "?", description, body, source, str(err))
    body = body.strip()
    if len(body) > MAX_BODY:
        return Planned(
            "skip",
            kind,
            name,
            description,
            "",
            source,
            f"longer than {MAX_BODY} characters",
        )
    category = guard.check(f"{name} {description} {body}")
    if category:
        return Planned(
            "skip", kind, name, description, "", source, f"sensitive ({category})"
        )
    if memory.store.active_by_name(name):
        return Planned(
            "skip",
            kind,
            name,
            description,
            body,
            source,
            "a fact with this name exists",
        )
    return Planned("create", kind, name, description[:MAX_DESCRIPTION], body, source)


def plan_seed(memory: Memory, path: Path = SEED_FILE) -> list[Planned]:
    """The facts in the seed file; one that already exists by name is skipped."""
    entries = json.loads(path.read_text(encoding="utf-8"))
    taken: set[str] = set()
    plan = []
    for entry in entries:
        kind = entry.get("type", "")
        if kind not in TYPES:
            plan.append(
                Planned(
                    "skip", kind, entry.get("name", "?"), "", "", "seed", "bad type"
                )
            )
            continue
        plan.append(
            _plan_entry(
                memory,
                kind,
                entry["name"],
                entry["description"],
                entry["body"],
                entry.get("source", "seed"),
                taken,
            )
        )
    return plan


def _label_of(chunk: str) -> str:
    """The bold label that opens an entry, else its first five words."""
    label = re.match(r"\*\*(.+?):?\*\*", chunk)
    return label.group(1) if label else " ".join(_plain(chunk).split()[:5])


def _entries_of(path: Path) -> list[tuple[str, str]]:
    """(label, text) pairs: `§` entries, or the `##` sections of a topic file."""
    text = path.read_text(encoding="utf-8")
    if SEPARATOR.search(text):
        chunks = [c.strip() for c in SEPARATOR.split(text) if c.strip()]
        return [(_label_of(chunk), chunk) for chunk in chunks]
    parts = HEADING.split(text)
    return [
        (parts[i].strip(), parts[i + 1].strip())
        for i in range(1, len(parts) - 1, 2)
        if parts[i + 1].strip()
    ]


def _describe(label: str, chunk: str) -> str:
    """`label: first sentence of the text after the label`, one line."""
    rest = re.sub(r"^\*\*.+?\*\*:?", "", chunk).strip() or chunk
    sentence = _first_sentence(rest)
    head = _plain(label)
    return (
        f"{head}: {sentence}"
        if head and sentence and head not in sentence
        else sentence or head
    )


def _is_index_pointer(chunk: str) -> bool:
    return chunk.startswith(("Topics:", "Index, kept short"))


def _plan_file(memory: Memory, path: Path, taken: set[str]) -> list[Planned]:
    """The plan for one Hermes notes file."""
    source = f"import:hermes/{path.name}"
    if path.name in EXCLUDED:
        return [
            Planned("skip", "reference", path.name, "", "", source, EXCLUDED[path.name])
        ]
    kind = TYPE_BY_FILE.get(path.name, "reference")
    stem = path.stem.lower().replace("_", "-")
    plan = []
    for label, chunk in _entries_of(path):
        if _is_index_pointer(chunk):
            reason = "an index pointer, derivable"
            plan.append(Planned("skip", kind, label, "", "", source, reason))
            continue
        description = _describe(label, chunk)
        name = f"{stem}-{label}"
        plan.append(_plan_entry(memory, kind, name, description, chunk, source, taken))
    return plan


def plan_hermes(memory: Memory, directory: str = HERMES_DIR) -> list[Planned]:
    """What importing Hermes's `*.md` notes would do. Reads the files, never writes them."""
    plan: list[Planned] = []
    taken: set[str] = set()
    for path in sorted(Path(directory).expanduser().glob("*.md")):
        plan.extend(_plan_file(memory, path, taken))
    return plan


def apply_plan(memory: Memory, plan: list[Planned]) -> int:
    """Write the `create` entries; returns how many were written."""
    written = 0
    for item in plan:
        if item.status == "create":
            memory.remember(
                item.type, item.name, item.description, item.body, item.source
            )
            written += 1
    return written
