"""Refuse to store secrets and sensitive text.

Nothing secret or sensitive is stored in the memory, logged by it or sent to the semantic
search service. This is a small mirror of the idea in hermes/jobs/iris-mail
(iris_mail/sensitive.py: deliberately broad, a false positive costs one refused note, a false
negative leaks content). It covers credentials and the identifiers that file also treats as
sensitive. It has no switch to turn it off.

`check(text)` returns a category or None. `assert_clean(*texts)` raises `SensitiveText`.
Mail and calendar content has no pattern of its own: `private_origin` marks episodes that come
from those skills, and such episodes never leave the machine (see `distill`).
"""

from __future__ import annotations

import re

WITHHELD = "[withheld: {category}]"
PRIVATE_ORIGINS = ("mail", "gmail", "calendar")
MAX_SCAN_CHARS = 200_000

_TOKENS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}"
    r"|AKIA[0-9A-Z]{16}|AIza[\w-]{30,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,})"
    r"|\bbearer\s+[A-Za-z0-9._~+/=-]{20,}",
    re.IGNORECASE,
)
_ASSIGNED = re.compile(
    r"\b(?:password|passwd|passphrase|secret|api[_ -]?key|access[_ -]?key|token|credentials?)s?\b"
    r"\s*(?:is|are|=|:)\s*\S{4,}",
    re.IGNORECASE,
)
_OPAQUE = re.compile(r"(?<![\w/.-])[A-Za-z0-9+/]{40,}={0,2}(?![\w/.-])")
_OTP = re.compile(
    r"\b(?:otp|one[- ]?time (?:password|code|pin)|(?:verification|security|login|sign[- ]?in) code"
    r"|passcode)\b\D{0,40}\b\d{4,8}\b"
    r"|\b\d{4,8}\b\D{0,20}\b(?:is|as) your\b\D{0,30}\b(?:code|otp|pin|passcode)\b"
    r"|(?<!zip )(?<!postal )(?<!area )(?<!pin )\bcode\b\s*(?:is|:|=|-)\s*\d{4,8}\b",
    re.IGNORECASE,
)
_CARD = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b")
_PAN = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_AADHAAR = re.compile(r"(?<![\d-])[2-9]\d{3}[ -]\d{4}[ -]\d{4}(?![\d-])")
_SSN = re.compile(
    r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])"
)


class SensitiveText(ValueError):
    """The text holds a secret or sensitive data; `category` says which kind, never the text."""

    def __init__(self, category: str):
        super().__init__(f"refused: the text looks sensitive ({category})")
        self.category = category


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _card(text: str) -> bool:
    for match in _CARD.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return True
    return False


def _iban(text: str) -> bool:
    for match in _IBAN.finditer(text):
        raw = match.group().replace(" ", "")
        number = "".join(str(int(c, 36)) for c in raw[4:] + raw[:4])
        if 15 <= len(raw) <= 34 and int(number) % 97 == 1:
            return True
    return False


def _opaque(text: str) -> bool:
    """A long run of letters and digits with no words in it: a key, a hash or a token."""
    for match in _OPAQUE.finditer(text):
        run = match.group()
        if re.search(r"\d", run) and re.search(r"[A-Za-z]", run):
            return True
    return False


def check(text: str) -> str | None:
    """The category of the first rule that fires, or None for ordinary text."""
    if len(text) > MAX_SCAN_CHARS:
        return "unscannable"
    flat = " ".join(text.split())
    tests = (
        (
            "secret",
            lambda: bool(
                _TOKENS.search(flat) or _ASSIGNED.search(flat) or _opaque(flat)
            ),
        ),
        ("otp", lambda: bool(_OTP.search(flat))),
        ("card", lambda: _card(flat)),
        ("bank", lambda: _iban(flat)),
        (
            "government_id",
            lambda: bool(
                _PAN.search(flat) or _AADHAAR.search(flat) or _SSN.search(flat)
            ),
        ),
    )
    for category, test in tests:
        if test():
            return category
    return None


def assert_clean(*texts: str) -> None:
    """Raise SensitiveText for the first text that `check` flags."""
    for text in texts:
        category = check(text)
        if category:
            raise SensitiveText(category)


def redact(text: str) -> str:
    """The text itself, or a marker naming the category when it is sensitive."""
    category = check(text)
    return WITHHELD.format(category=category) if category else text


def private_origin(origin: str, actions: list | None = None) -> bool:
    """True for an episode from a mail or calendar skill: it stays on this machine."""
    names = [origin]
    for action in actions or []:
        if isinstance(action, dict):
            names.extend(str(action.get(key, "")) for key in ("skill", "name", "tool"))
        else:
            names.append(str(action))
    return any(
        name.lower().removeprefix("skill:").startswith(PRIVATE_ORIGINS)
        for name in names
        if name
    )
