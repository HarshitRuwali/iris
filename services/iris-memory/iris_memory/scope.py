"""Scopes: what may be spoken or posted to the personal Matrix room, and what may not.

Everything the memory holds, a fact, an episode or a daily summary, has a scope: `personal`
(the default) or `work`. Work content (the `optimuslabs` T3 environment and its projects, the
Google `work` account) may be spoken and posted only to a separate work room, never to the
personal one, so every reader that feeds a personal prompt asks for the personal scope only.

A writer may ask for a scope, but anything that matches a work signal is forced into `work`:

* a route header line whose first word after `=>` is `work` (quotes, backticks and spaces
  around it are ignored, as the relay does for its own headers);
* a term from `~/.local/share/iris/context/work-terms.json` (`IRIS_WORK_TERMS_FILE` points
  elsewhere), `{"generated_at": ..., "terms": [...]}`, plus the built-in terms `optimuslabs`
  and `optimus labs`. Terms and text are compared lower case with hyphens and underscores
  read as spaces and runs of whitespace as one space; a term shorter than 5 characters is
  ignored.

A false positive only moves something into the work scope, which is the safe direction, so
the match is a plain substring test. A missing or unreadable terms file leaves the built-in
terms.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

PERSONAL = "personal"
WORK = "work"
SCOPES = (PERSONAL, WORK)
DEFAULT_TERMS_FILE = "~/.local/share/iris/context/work-terms.json"
BUILTIN_TERMS = ("optimuslabs", "optimus labs")
MIN_TERM = 5
HEADER_FRILLS = " \t\r\n'\"`"

_SEPARATORS = re.compile(r"[-_\s]+")
_FIRST_WORD = re.compile(r"[^\W_]+")


class ScopeError(ValueError):
    """The scope is not one of `personal` or `work`."""


def check_scope(scope: str) -> str:
    if scope not in SCOPES:
        raise ScopeError(f"scope must be one of {', '.join(SCOPES)}")
    return scope


def scopes_for(scope: str = PERSONAL, include_work: bool = False) -> tuple[str, ...]:
    """The scopes a reader may see: just `scope`, or both when `include_work` is set."""
    check_scope(scope)
    return SCOPES if include_work else (scope,)


def normalise(text: str) -> str:
    """Lower case, hyphens and underscores as spaces, whitespace runs as one space."""
    return _SEPARATORS.sub(" ", text.lower()).strip()


def header_is_work(text: str) -> bool:
    """True when a line of `text` is a route header whose first word is `work`."""
    for line in text.splitlines():
        core = line.lstrip(HEADER_FRILLS)
        if not core.startswith("=>"):
            continue
        word = _FIRST_WORD.match(core[2:].lstrip(HEADER_FRILLS))
        if word and word.group().lower() == WORK:
            return True
    return False


def _read_terms(path: Path) -> tuple[str, ...]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))["terms"]
    except (OSError, ValueError, KeyError, TypeError):
        return ()
    if not isinstance(raw, list):
        return ()
    terms = (normalise(t) for t in raw if isinstance(t, str))
    return tuple(t for t in terms if len(t) >= MIN_TERM)


class WorkSignals:
    """The work-term list, reread when the terms file changes."""

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(
            path or os.environ.get("IRIS_WORK_TERMS_FILE") or DEFAULT_TERMS_FILE
        ).expanduser()
        self._stamp: tuple[int, int] | None = None
        self._terms: tuple[str, ...] = ()

    def terms(self) -> tuple[str, ...]:
        try:
            info = self.path.stat()
            stamp = (info.st_mtime_ns, info.st_size)
        except OSError:
            stamp = None
        if stamp != self._stamp:
            self._stamp = stamp
            self._terms = _read_terms(self.path) if stamp else ()
        return tuple(dict.fromkeys((*BUILTIN_TERMS, *self._terms)))

    def is_work(self, *texts: str) -> bool:
        """True when any text has a work header or holds a work term."""
        terms = self.terms()
        for text in texts:
            if header_is_work(text):
                return True
            flat = normalise(text)
            if any(term in flat for term in terms):
                return True
        return False

    def resolve(self, requested: str, *texts: str) -> str:
        """`work` when asked for or when a signal matches, else the requested scope."""
        check_scope(requested)
        return WORK if self.is_work(*texts) else requested
