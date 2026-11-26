"""Export the memory as one Markdown document (facts by type, then the daily summaries)."""

from __future__ import annotations

from .memory import PROFILE_ORDER, Memory
from .scope import PERSONAL, WORK, scopes_for


def export_markdown(
    memory: Memory, include_inactive: bool = False, scope: str = PERSONAL
) -> str:
    """The facts and summaries of one scope (personal unless `scope` is `work`)."""
    scopes = scopes_for(scope)
    facts = memory.store.list_facts(include_inactive, scopes)
    out = ["# Iris work memory" if scope == WORK else "# Iris memory", ""]
    for kind in PROFILE_ORDER:
        group = [f for f in facts if f.type == kind]
        if not group:
            continue
        out += [f"## {kind}", ""]
        for fact in group:
            state = "" if fact.active else f" (superseded by {fact.superseded_by})"
            out += [
                f"### {fact.name}{state}",
                "",
                f"_{fact.description}_",
                "",
                fact.body,
                "",
            ]
            out += [
                f"id {fact.id}, source {fact.source or 'unknown'}, updated {fact.updated}",
                "",
            ]
    summaries = memory.store.list_summaries(scopes)
    if summaries:
        out += ["## Daily summaries", ""]
        for date, text in summaries:
            out += [f"### {date}", "", text, ""]
    return "\n".join(out).rstrip() + "\n"
