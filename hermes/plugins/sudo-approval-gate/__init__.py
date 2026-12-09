# ruff: noqa: N999  (Hermes plugin directories are hyphenated by convention)
"""Ask the owner before Iris runs anything as root.

The owner's rule for the desk box (2026-10-12): "sudo commands are restricted if
harmful; or lets ask for approval by default." The account Iris runs as keeps
its passwordless sudo, so the limit lives here, in Hermes:

* Harmful commands are refused by ``approvals.deny`` globs in config.yaml (and
  by Hermes's own hardline list). This hook checks the deny globs first and
  returns ``block`` for a match, so the owner is never asked about a command
  that would be refused anyway.
* Every other command that elevates goes to the human-approval gate through a
  ``pre_tool_call`` hook returning ``{"action": "approve"}``. In a gateway
  session the owner gets the prompt in Matrix; with nobody to answer (cron,
  single query, unattended) Hermes refuses it.

The ``rule_key`` is a hash of the exact command, so "always" on one command
never approves a different one.

This is a guard inside the agent, not a privilege boundary: anything running
as the same user outside Hermes's tools can still use sudo.

Config (``~/.hermes/config.yaml``)::

    plugins:
      enabled:
        - sudo-approval-gate
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from typing import Any

_log = logging.getLogger(__name__)

# Tools whose arguments are run as shell commands or code.
GATED_TOOLS = frozenset({"terminal", "execute_code", "process_manage"})

# A privilege-elevating program used as a word. Over-matching (for example a
# grep for the word "sudo") only costs an extra prompt, which is the safe side.
_ELEVATE_RE = re.compile(r"(?<![\w.-])(sudo|pkexec|doas|su)(?![\w.-])", re.IGNORECASE)

_MAX_SHOWN = 400
# Upper bound on the argument nodes walked; tool arguments are small.
_MAX_NODES = 10_000


def _strings(value: Any) -> list[str]:
    """Every string inside ``value`` (nested dicts, lists and tuples), via a bounded worklist."""
    found: list[str] = []
    work: list[Any] = [value]
    for _ in range(_MAX_NODES):
        if not work:
            break
        item = work.pop()
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict):
            work.extend(item.values())
        elif isinstance(item, (list, tuple)):
            work.extend(item)
    return found


def _load_matcher() -> Callable[[str], str | None] | None:
    """Hermes's own ``approvals.deny`` matcher, or None outside Hermes (tests)."""
    try:
        from tools.approval_floors import _match_user_deny_rule
    except ImportError:
        _log.debug(
            "tools.approval_floors not importable; the terminal tool still applies the deny rules"
        )
        return None
    return _match_user_deny_rule


def _deny_rule(text: str) -> str | None:
    """The ``approvals.deny`` glob matching ``text`` or any of its lines."""
    matcher = _load_matcher()
    if matcher is None:
        return None
    candidates = [c for c in [text, *text.splitlines()] if c.strip()]
    return next((rule for rule in map(matcher, candidates) if rule), None)


def check(tool_name: str, args: dict | None, deny_rule=_deny_rule) -> dict | None:
    """Return a block directive for a harmful elevated call, an approve directive for any
    other elevated call, else None."""
    if tool_name not in GATED_TOOLS:
        return None
    text = "\n".join(_strings(args or {}))
    match = _ELEVATE_RE.search(text)
    if not match:
        return None
    rule = deny_rule(text)
    if rule:
        return {
            "action": "block",
            "message": (
                f"BLOCKED: this command matches the deny rule '{rule}' (approvals.deny in "
                "config.yaml). The owner has forbidden it; do not retry or rephrase it."
            ),
        }
    shown = text if len(text) <= _MAX_SHOWN else text[:_MAX_SHOWN] + " ..."
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return {
        "action": "approve",
        "message": f"Iris wants to run this with {match.group(1).lower()}: {shown}",
        "rule_key": f"sudo-approval-gate:{tool_name}:{digest}",
    }


def _pre_tool_call(
    tool_name: str = "", args: dict | None = None, **_: Any
) -> dict | None:
    return check(tool_name, args)


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _pre_tool_call)
