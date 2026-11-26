"""Helpers the skills share (not a skill): clipping text, safe command words."""

import re

TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9%_]*")


def clip(text, n=200):
    """`text` on one line, cut to `n` characters."""
    one = " ".join(str(text).split())
    return one if len(one) <= n else one[: n - 1].rstrip() + "..."


def first_line(text):
    """The first non-empty line of `text`, or ""."""
    return next((ln.strip() for ln in str(text).splitlines() if ln.strip()), "")


def tokens(value, limit):
    """`value` split into words that are safe as command arguments (each starts with a
    letter or digit), or None when it is empty, has more than `limit` words or any other
    character. They are passed as separate arguments, never through a shell."""
    words = str(value).split()
    if not words or len(words) > limit:
        return None
    return words if all(TOKEN.fullmatch(w) for w in words) else None
