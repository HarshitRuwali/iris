"""Scopes: what may be spoken or posted to the personal Matrix room, and what may not.

Everything the memory holds, a fact, an episode or a daily summary, has a scope: `personal`
(the default) or `work`. Work content (the T3 environments the digest flags as work and
their projects, the Google `work` account) may be spoken and posted only to a separate work room, never to the
personal one, so every reader that feeds a personal prompt asks for the personal scope only.

A writer may ask for a scope, but anything that matches a work signal is forced into `work`:

* a route header line whose first word after `=>` is `work` (quotes, backticks and spaces
  around it are ignored, as the relay does for its own headers);
* a term from `~/.local/share/iris/context/work-terms.json` (`IRIS_WORK_TERMS_FILE` points
  elsewhere), `{"generated_at": ..., "terms": [...]}`, plus the owner's site terms: the
  plain text file `$IRIS_SITE_WORK_TERMS`, else `${XDG_CONFIG_HOME:-~/.config}/iris/work-terms`,
  one term per line (blank lines and lines starting with `#` ignored, whitespace around a
  term stripped). Terms and text are compared lower case with hyphens and underscores
  read as spaces and runs of whitespace as one space; a generated term shorter than 5
  characters is ignored, a site term is always used.

A false positive only moves something into the work scope, which is the safe direction, so
the match is a plain substring test. A missing or unreadable file leaves the terms of the
other one; with neither, only the header counts.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

PERSONAL = "personal"
WORK = "work"
SCOPES = (PERSONAL, WORK)
DEFAULT_TERMS_FILE = "~/.local/share/iris/context/work-terms.json"
SITE_TERMS_ENV = "IRIS_SITE_WORK_TERMS"
MIN_TERM = 5
HEADER_FRILLS = " \t\r\n'\"`"

log = logging.getLogger("iris-memory")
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


def site_terms_path() -> Path:
    """The owner's always-work terms file: `$IRIS_SITE_WORK_TERMS`, else
    `${XDG_CONFIG_HOME:-~/.config}/iris/work-terms`."""
    given = os.environ.get(SITE_TERMS_ENV)
    if given:
        return Path(given).expanduser()
    config = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(config).expanduser() / "iris" / "work-terms"


def _read_site_terms(path: Path) -> tuple[str, ...]:
    """One term per line, `#` lines and blanks skipped; unreadable counts as missing."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    except (OSError, ValueError):
        log.warning("site work terms file unreadable: treated as missing")
        return ()
    lines = (x.strip() for x in text.splitlines())
    terms = (normalise(x) for x in lines if x and not x.startswith("#"))
    return tuple(t for t in terms if t)


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


class WorkSignals:
    """The work-term list, reread when the terms file or the site file changes."""

    def __init__(
        self,
        path: str | os.PathLike | None = None,
        site_path: str | os.PathLike | None = None,
    ):
        self.path = Path(
            path or os.environ.get("IRIS_WORK_TERMS_FILE") or DEFAULT_TERMS_FILE
        ).expanduser()
        self._site_path = Path(site_path).expanduser() if site_path else None
        self._stamp: tuple[int, int] | None = None
        self._terms: tuple[str, ...] = ()
        self._site_key: tuple | None = None
        self._site: tuple[str, ...] = ()

    def terms(self) -> tuple[str, ...]:
        stamp = _stamp(self.path)
        if stamp != self._stamp:
            self._stamp = stamp
            self._terms = _read_terms(self.path) if stamp else ()
        site = self._site_path or site_terms_path()
        key = (site, _stamp(site))
        if key != self._site_key:
            self._site_key = key
            self._site = _read_site_terms(site) if key[1] else ()
        return tuple(dict.fromkeys((*self._site, *self._terms)))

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
