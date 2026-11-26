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
_DOMAIN = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|co|in|app|dev|ai|me|info|biz|xyz|example|ly|to|gl|cc|tv|us|uk|de|ru|cn"
    r"|top|site|online|link|click)\b(?:/\S*)?",
    re.IGNORECASE,
)
_PHONE = re.compile(
    r"\+\d[\d\s().-]{7,}\d|\(\d{3}\)\s?\d{3}[-\s]?\d{4}|\b\d{3}[-\s]\d{3}[-\s]\d{4}\b"
)
EM_DASH = chr(0x2014)


def strip_contact_details(text: str) -> str:
    """Model text carries no links, domains, e-mail addresses or phone numbers, and no em dashes.

    A hostile newsletter can steer a summary or a to-do into "re-verify at bank-login.example"
    or "call +1 800 555 0100"; none of that is ever passed on.
    """
    for pattern in (_URL, _WWW, _EMAIL, _DOMAIN, _PHONE):
        text = pattern.sub("", text)
    return text.replace(EM_DASH, " - ")


def one_line(text: str, limit: int = MAX_LINE) -> str:
    """Collapse to a single line and trim to `limit` characters."""
    flat = " ".join(_CONTROL.sub(" ", text).split())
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
