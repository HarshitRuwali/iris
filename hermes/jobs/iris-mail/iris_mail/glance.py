"""The "CEO glance" shape every human-facing output follows.

One headline line, then at most five bullets of one line each (most important
first), then a single line of counts for everything else. No preamble, no
closing. Details only on request (`digest --detail`, or `fetch`). The format is
in the model's system prompt and is enforced here too: bullets are capped and
every line is trimmed, whatever the model sent.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from .sensitive import noun

MAX_BULLETS = 5
MAX_LINE = 140
MAX_ALSO = 220

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_WWW = re.compile(r"\bwww\.\S+", re.IGNORECASE)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
# Any `label.label` whose last label is 2 or more letters, with or without a scheme or a path.
# Over-matching (`Node.js`, `end.Next`) is the safe side; version numbers and amounts have no
# letters in the last label and pass.
_DOMAIN = re.compile(
    r"\b(?:[a-z][a-z0-9+.-]*://)?(?:[a-z0-9-]+\.)+[a-z]{2,}\b(?:/\S*)?",
    re.IGNORECASE,
)
# Dates and short decimals are matched first so they come through; anything else that is a run of
# digits, spaces, dots, dashes and parentheses (optional leading plus) is a phone number when it
# holds 8 or more digits. A run cannot start inside a word or after a dash (`CVE-2026-31877`).
_PHONE = re.compile(
    r"(?<![\w-])(?:"
    r"(?P<keep>\d{4}[-./]\d{1,2}[-./]\d{1,2}(?!\d)|\d{1,2}[-./]\d{1,2}[-./]\d{4}(?!\d)|\d+\.\d{1,2}(?!\d))"
    r"|\+?\(?\d[\d ().-]{6,}\d)"
)
_PHONE_MIN_DIGITS = 8
# `MEDIA:`, any case, optional spaces, then an optional path (quoted, backticked or bare).
_MEDIA = re.compile(
    r"""media\s*:\s*(?:"[^"\n]*"|'[^'\n]*'|`[^`\n]*`|\S+)?""", re.IGNORECASE
)
EM_DASH = chr(0x2014)


def _phone_or_keep(match: re.Match[str]) -> str:
    """Drop a run of 8 or more digits; keep dates, decimals and shorter numbers."""
    text = match.group()
    if match.group("keep") or sum(c.isdigit() for c in text) < _PHONE_MIN_DIGITS:
        return text
    return ""


def strip_media_tags(text: str) -> str:
    """Remove every `MEDIA:<path>` tag, wherever it sits in the text.

    The Matrix gateway reads `MEDIA:<path>` anywhere in a message as "upload this local file",
    so mail text, or model output steered by it, must never carry one. Repeats until nothing is
    left, so a tag assembled from pieces (`MEMEDIA:DIA:/x`) cannot survive one pass.
    """
    while True:
        cleaned = _MEDIA.sub("", text)
        if cleaned == text:
            return text
        text = cleaned


def strip_contact_details(text: str) -> str:
    """Model text carries no links, domains, e-mail addresses or phone numbers, and no em dashes.

    A hostile newsletter can steer a summary or a to-do into "re-verify at bank-login.example"
    or "call +1 800 555 0100"; none of that is ever passed on.
    """
    text = strip_media_tags(text)
    for pattern in (_URL, _WWW, _EMAIL, _DOMAIN):
        text = pattern.sub("", text)
    return _PHONE.sub(_phone_or_keep, text).replace(EM_DASH, " - ")


def one_line(text: str, limit: int = MAX_LINE) -> str:
    """Collapse to a single line and trim to `limit` characters."""
    flat = " ".join(strip_media_tags(_CONTROL.sub(" ", text)).split())
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def clean_text(text: Any, limit: int = MAX_LINE) -> str:
    """Untrusted text (event titles, subjects) for output: no links, addresses or control characters."""
    return one_line(strip_contact_details(str(text or "")), limit)


def sensitive_counts(categories: list[str]) -> str:
    """'2 sensitive (1 OTP, 1 statement)', or '' when there are none."""
    if not categories:
        return ""
    counts = Counter(noun(c) for c in categories)
    detail = ", ".join(f"{n} {name}" for name, n in counts.most_common())
    return f"{len(categories)} sensitive ({detail})"


def render(headline: str, bullets: list[str], also: list[str]) -> str:
    """Headline, at most MAX_BULLETS bullets, one 'Also:' line. Nothing else."""
    lines = [one_line(headline)]
    lines += [
        one_line("- " + bullet.lstrip("-*• ")) for bullet in bullets[:MAX_BULLETS]
    ]
    parts = [part for part in also if part]
    if parts:
        lines.append(one_line("Also: " + ", ".join(parts), MAX_ALSO))
    return "\n".join(lines)
