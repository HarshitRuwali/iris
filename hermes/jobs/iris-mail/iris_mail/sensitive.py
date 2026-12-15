"""Deterministic guard for sensitive mail.

The owner's rule: sensitive information is not read, logged or passed on. Just say
that something is there. This module decides, in memory and before anything
else sees a message, whether a message is sensitive. If it is, `mailparse`
replaces the whole message with a stub (id, sender name, category) and the
subject, snippet, body and attachment names are dropped on the spot. Nothing
that reaches a model, a log, a state file or any output ever holds the content.

There is no switch to turn this off and no flag to include sensitive mail.

What is judged: everything iris-mail could later output, so nothing can slip
through by being cut or reshaped on the way out. That is the sender, the subject,
attachment names, the To, Cc, List-Id and Message-ID headers, the plain body, the
HTML source (so link targets count), the text converted from HTML, and the
provider's snippet. A message too large to scan completely is treated as
sensitive (`unclassified`), never scanned in part.

The rules below are the whole policy, in priority order (the first rule that
matches decides the category). A rule fires when ANY of its parts match:

* `sender`: regex over the From header (display name and address)
* `subject`: regex over the subject and attachment file names, tried as written
  and again with `_`, `-` and `.` read as spaces (so `Payslip_Oct.pdf` counts)
* `body`: regex over all of the text collapsed to one line (line breaks, tabs
  and non-breaking spaces read as single spaces, so a code on its own line or in
  its own table cell is still next to its label)
* `line`: regex over the text with line breaks kept, for weak words such as a bare
  "code" that must share a line with the number to count
* `label`: regex over Gmail label names
* `checks`: structural checks that regexes cannot do (Luhn card numbers, IBAN
  mod 97, PAN, Aadhaar 4-4-4, SSN, passport numbers, IFSC)

The rules are deliberately broad: a false positive costs one line saying "a
bank statement from X"; a false negative leaks content.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

MAX_SCAN_CHARS = 2_000_000


class ScanLimitExceeded(Exception):
    """The message is too large to scan completely; the caller treats it as sensitive."""


# category -> (phrase used in sentences, short noun used in counts)
CATEGORIES: dict[str, tuple[str, str]] = {
    "otp": ("a one-time code", "OTP"),
    "password_reset": ("a password reset link", "reset link"),
    "security_alert": ("a security alert", "security alert"),
    "bank_transaction": ("a bank transaction alert", "bank alert"),
    "bank_statement": ("a bank statement", "statement"),
    "salary_slip": ("a salary slip", "salary slip"),
    "tax_document": ("a tax document", "tax doc"),
    "medical": ("a medical message", "medical"),
    "legal": ("a legal notice", "legal"),
    "government_id": ("government ID details", "ID"),
    "financial_account": ("bank account details", "bank mail"),
    "unclassified": ("a message that could not be safely checked", "unchecked"),
}

# Categories whose stub may become a to-do with no content in it, and its title.
ACTION_TITLES: dict[str, str] = {
    "bank_statement": "Review statement from {sender}",
    "tax_document": "Review tax document from {sender}",
    "legal": "Review legal notice from {sender}",
}

_SEPARATORS = re.compile(r"[_.\-]+")


@dataclass(frozen=True)
class Parts:
    """The text a message is judged on. Lives only in memory, never stored."""

    sender: str
    subject: str
    body: str
    labels: str
    flat: str
    attachments: str = ""


def collapse(text: str) -> str:
    """One line: every run of whitespace (tabs, NBSP, line breaks) becomes one space."""
    return " ".join(text.split())


def make_parts(
    sender: str,
    subject: str,
    body: str,
    labels: str = "",
    extra: str = "",
    attachments: str = "",
) -> Parts:
    """Build the judged text. `extra` is header text that is also output (To, List-Id, ...)."""
    spaced = _SEPARATORS.sub(" ", subject)
    subject_text = subject if spaced == subject else f"{subject}\n{spaced}"
    names = f"{attachments}\n{_SEPARATORS.sub(' ', attachments)}"
    size = len(sender) + len(subject) + len(body) + len(extra) + len(attachments)
    if size > MAX_SCAN_CHARS:
        raise ScanLimitExceeded
    flat = collapse(f"{sender} {subject_text} {body} {extra} {attachments}")
    return Parts(sender, subject_text, body, labels, flat, names)


def luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


_CARD = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b")
_IFSC = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")
_PAN = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_AADHAAR = re.compile(
    r"(?<![\d-])(?<!\d )[2-9]\d{3}[ -]\d{4}[ -]\d{4}(?![\d-])(?![ -]\d)"
)
_AADHAAR_PLAIN = re.compile(
    r"\b(?:aadhaar|aadhar|uidai|uid)\b[^\d]{0,30}[2-9]\d{11}\b", re.IGNORECASE
)
_SSN = re.compile(
    r"(?<![\d-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\d-])"
)
_SSN_SPACED = re.compile(
    r"\b(?:ssn|social security)\b[^\d]{0,30}(?!000|666|9\d\d)\d{3}[ -]\d{2}[ -]\d{4}\b",
    re.IGNORECASE,
)
_PASSPORT = re.compile(
    r"\bpassport\b[^\n]{0,40}?\b[A-PR-WY][1-9]\d{6}\b", re.IGNORECASE
)


def card_number(parts: Parts) -> bool:
    """A 13 to 19 digit run (spaces or dashes allowed) that passes the Luhn check."""
    for match in _CARD.finditer(parts.flat):
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and luhn_valid(digits):
            return True
    return False


def iban(parts: Parts) -> bool:
    """An IBAN whose mod 97 checksum is valid."""
    for match in _IBAN.finditer(parts.flat):
        raw = match.group().replace(" ", "")
        rearranged = raw[4:] + raw[:4]
        number = "".join(str(int(c, 36)) for c in rearranged)
        if 15 <= len(raw) <= 34 and int(number) % 97 == 1:
            return True
    return False


def ifsc(parts: Parts) -> bool:
    return bool(_IFSC.search(parts.flat))


def pan(parts: Parts) -> bool:
    return bool(_PAN.search(parts.flat))


def aadhaar(parts: Parts) -> bool:
    return bool(_AADHAAR.search(parts.flat) or _AADHAAR_PLAIN.search(parts.flat))


def ssn(parts: Parts) -> bool:
    return bool(_SSN.search(parts.flat) or _SSN_SPACED.search(parts.flat))


def passport(parts: Parts) -> bool:
    return bool(_PASSPORT.search(parts.flat))


Check = Callable[[Parts], bool]


class Rule(NamedTuple):
    category: str
    sender: re.Pattern[str] | None = None
    subject: re.Pattern[str] | None = None
    body: re.Pattern[str] | None = None
    line: re.Pattern[str] | None = None
    label: re.Pattern[str] | None = None
    attach: re.Pattern[str] | None = None
    checks: tuple[Check, ...] = ()


def _rule(category: str, checks: tuple[Check, ...] = (), **patterns: str) -> Rule:
    """A rule from keyword regexes (sender, subject, body, line, label, attach), all case-insensitive."""
    compiled = {
        name: re.compile(text, re.IGNORECASE) for name, text in patterns.items() if text
    }
    return Rule(category, checks=checks, **compiled)


_BANKS = (
    r"(?:^|[@.\s<\"])(?:hdfcbank|icicibank|sbicard|onlinesbi|sbi|axisbank|kotak|yesbank|"
    r"idfcfirstbank|pnb|bankofbaroda|canarabank|unionbankofindia|indusind|rblbank|federalbank|"
    r"aubank|bandhanbank|hsbc|citi|standardchartered|americanexpress|amex|chase|wellsfargo|"
    r"bankofamerica|barclays|paytm|phonepe|razorpay|wise|revolut|npci|bhimupi)\b"
)
# Code words in English, Spanish, German, French and Hindi (no \b around the Hindi: combining marks).
_CODE_WORDS = (
    r"(?:\b(?:otp|passcode|one[- ]?time (?:password|code|pin)|"
    r"(?:verification|security|confirmation|authentication|login|log[- ]?in|sign[- ]?in|access|activation) code|"
    r"c[oó]digo de (?:verificaci[oó]n|seguridad|confirmaci[oó]n)|c[oó]digo (?:[uú]nico|de un solo uso)|"
    r"best[aä]tigungscode|verifizierungscode|sicherheitscode|einmalpasswort|"
    r"code de (?:v[eé]rification|s[eé]curit[eé]|confirmation)|mot de passe [aà] usage unique)\b"
    r"|सत्यापन कोड|ओटीपी|वन टाइम पासवर्ड)"
)
_AMOUNT = (
    r"(?:(?:rs\.?|inr|usd|eur|gbp|aed|sgd|₹|\$|€|£)\s*\d[\d,.]*"
    r"|\d[\d,.]*\s*(?:rs|inr|usd|eur|gbp|aed|sgd)\b)"
)
_MONEY_VERBS = (
    r"(?:you (?:sent|received|paid)|payment (?:of|received|made)|charged|spent|withdrew|"
    r"deposited|transferred|debited|credited)"
)

# Priority order. The first matching rule decides the category.
RULES: tuple[Rule, ...] = (
    _rule(
        "otp",
        subject=rf"{_CODE_WORDS}|\b2fa\b|two[- ]?factor code|verify your (?:email|identity|account|phone|device)"
        r"|\b\d{4,8}\b[^\n]{0,20}\b(?:is|as) your\b[^\n]{0,30}\b(?:code|otp|pin|password|passcode)\b"
        r"|\bcode\b\s*(?:is|:|=|-)?\s*\d{4,8}\b|\b\d{4,8}\b\s+(?:is\s+)?(?:your\s+|the\s+|a\s+)?code\b",
        body=rf"{_CODE_WORDS}[^\n]{{0,80}}?\b\d{{4,8}}\b"
        rf"|{_CODE_WORDS}[^\n]{{0,40}}?(?=[A-Z0-9-]{{0,10}}\d)\b[A-Z0-9][A-Z0-9-]{{3,11}}\b"
        rf"|\b\d{{4,8}}\b[^\n]{{0,30}}\b(?:is|as) (?:your|the)\b[^\n]{{0,30}}(?:\b(?:otp|code|pin|passcode)\b|{_CODE_WORDS})"
        r"|\b\d{4,8}\b[^\n]{0,30}\bto (?:verify|sign in|log in|login|confirm|authenticate)\b",
        line=r"(?<!pin )(?<!zip )(?<!postal )(?<!area )\bcode\b\s*(?:is|:|=|-)?\s*\d{4,8}\b"
        r"|\b(?:your|enter|use|new|atm|upi|card|login|transaction)\s+pin\b[^\d\n]{0,25}\b\d{4,8}\b",
        label=r"\b(?:otp|verification codes?)\b",
    ),
    _rule(
        "password_reset",
        subject=r"\b(?:reset|change|recover|forgot(?:ten)?)\b[^\n]{0,25}\bpassword\b|password (?:reset|recovery|change)"
        r"|\b(?:magic|sign[- ]?in|log[- ]?in) link\b|set (?:a )?new password|\b(?:sign|log)[- ]?in to \w+",
        body=r"https?://\S*(?:reset[-_]?password|password[-_]?reset|set[-_]?password|/reset\b|magic[-_]?link|login[-_]?token"
        r"|signin[-_]?token|auth[-_]?token|one[-_]?time[-_]?(?:link|login)|verify[-_]?(?:email|account)"
        r"|confirm[-_]?(?:email|account|login)|passwordless)"
        r"|\b(?:click|use|follow|tap) (?:the|this|below|here)[^\n]{0,60}\b(?:to|and) (?:reset|sign[- ]?in|log[- ]?in|verify)\b"
        r"|\bclick (?:below|here) to (?:sign|log)[- ]?in\b",
    ),
    _rule(
        "security_alert",
        sender=r"@accounts\.google\.com|@id\.apple\.com|@(?:[a-z0-9.-]*\.)?(?:okta|auth0)\.com|account-?security|accountprotection",
        subject=r"security alert|critical security|new (?:sign[- ]?in|log[- ]?in|device|browser)"
        r"|(?:sign[- ]?in|log[- ]?in) (?:attempt|alert|detected|notification)"
        r"|suspicious (?:activity|log[- ]?in|sign[- ]?in|transaction|attempt)"
        r"|unusual (?:sign[- ]?in|activity|log[- ]?in)|account (?:locked|compromised|suspended)|unauthori[sz]ed"
        r"|was (?:just )?(?:signed|logged) in|password (?:was|has been) (?:changed|reset|updated)"
        r"|(?:ssh|public|api|access) (?:authentication )?key (?:was )?added"
        r"|(?:two|2)[- ]?(?:factor|step)[^\n]{0,30}\b(?:enabled|disabled|turned (?:on|off))\b"
        r"|recovery (?:email|phone|options?) (?:was )?(?:changed|added|removed)|app password",
    ),
    _rule(
        "bank_transaction",
        subject=r"\b(?:debited|credited|debit alert|credit alert|transaction alert|(?:cash|atm) withdrawal|withdrawn"
        r"|payment (?:received|successful|failed|declined)|money (?:sent|received)|spent (?:on|at)"
        r"|card (?:used|transaction|declined)|you (?:sent|received|paid))\b",
        body=rf"\b{_MONEY_VERBS}\b[^\n]{{0,60}}{_AMOUNT}"
        rf"|{_AMOUNT}[^\n]{{0,60}}\b(?:debited|credited|spent|charged|withdrawn|received|deducted)\b"
        r"|\b(?:upi|imps|neft|rtgs)\b[^\n]{0,40}\b(?:ref|utr|id|txn)\b|\bvpa\b"
        r"|\b(?:a/c|acct?\.?|account|card)\b[^\n]{0,20}(?:x{2,}|\*{2,}|ending(?: in)?|\bno\.?)[^\n]{0,6}\d{3,4}\b"
        r"|\b(?:available|avl|current|closing|opening|account) (?:bal|balance)\b|\b(?:your )?balance is\b",
    ),
    _rule(
        "bank_statement",
        subject=r"\b(?:e-?statement|statement of account|account statement|credit card statement|card statement|mini statement"
        r"|monthly statement|your statement|statement for|statement is ready|bank statement)\b",
        body=r"\bstatement (?:period|date)\b|\bminimum (?:amount )?due\b|\bcredit limit\b",
        attach=r"statement",
    ),
    _rule(
        "salary_slip",
        subject=r"\b(?:pay ?slips?|salary (?:slip|credit|credited|statement|certificate)|form 16|compensation statement|payroll|ctc breakup)\b",
        body=r"\b(?:net (?:pay|salary)|gross (?:pay|salary|earnings)|basic salary|pf contribution|uan)\b",
        attach=r"pay ?slip|salary|form ?16",
    ),
    _rule(
        "tax_document",
        sender=r"@(?:[a-z0-9.-]*\.)?(?:incometax|incometaxindia|gst\.gov|tin-nsdl|utiitsl|tdscpc)",
        subject=r"\b(?:income[- ]tax (?:return|refund|notice|department|intimation|demand)|itr[- ]?[0-9v]?"
        r"|tax (?:return|refund|notice|statement|certificate|assessment)"
        r"|form 26as|tds (?:certificate|return)|gst (?:return|notice|invoice)|advance tax|intimation under section)\b",
        body=r"\b(?:assessment year|income tax department)\b",
        attach=r"\bitr[0-9]*v?\b|form ?26as|tax (?:return|refund|certificate|notice)|\btds[0-9]*\b",
    ),
    _rule(
        "medical",
        sender=r"\b(?:diagnostics?|hospital|clinic|pharmacy|pharmeasy|1mg|netmeds|apollo|practo|medplus|thyrocare|metropolis)\b|path ?labs?",
        subject=r"\b(?:lab (?:report|results?)|test (?:report|results?)|blood (?:test|report)|prescription"
        r"|medical (?:report|record|certificate)|diagnos(?:is|tic)|discharge summary|radiology|pathology|mri|ct scan"
        r"|x-?ray|vaccination|health report|doctor'?s? (?:note|appointment)|consultation)\b",
        body=r"\b(?:patient (?:name|id)|reference range|test result|specimen|dosage|take \d+ (?:tablet|capsule)s?)\b",
        attach=r"prescription|lab ?report|test ?report|blood|radiology|discharge",
    ),
    _rule(
        "legal",
        sender=r"\b(?:court|advocates?|law ?firm|solicitors?|lawyers?)\b|\blegal@",
        subject=r"\b(?:legal notice|court (?:notice|order|summons|hearing)|summons|subpoena|cease and desist"
        r"|arbitration (?:notice|award)|notice under section|show[- ]cause notice|affidavit|power of attorney)\b",
        body=r"\b(?:legal notice|without prejudice|hereby (?:called|notified)|filed (?:a )?(?:case|suit|complaint)|case no\.?)\b",
        attach=r"legal ?notice|summons|affidavit",
    ),
    _rule(
        "government_id",
        sender=r"@(?:[a-z0-9.-]*\.)?(?:uidai|passportindia|digilocker)",
        subject=r"\b(?:aadhaar|aadhar|uidai|e-?pan|pan card|passport|driving licen[cs]e|voter id|national id|ssn|social security)\b",
        attach=r"aadhaar|aadhar|passport|pan ?card|e-?pan|driving ?licen",
        checks=(pan, aadhaar, ssn, passport),
    ),
    _rule(
        "financial_account",
        sender=_BANKS,
        body=r"\b(?:account|a/c|acct)\s*(?:no\.?|number|#)\s*[:\-]?\s*[x*\d]{6,18}\b|\b(?:card (?:no|number)|cvv|cvc)\b",
        label=r"\b(?:bank|banking|finance|statements?)\b",
        checks=(card_number, iban, ifsc),
    ),
)


def _hit(pattern: re.Pattern[str] | None, text: str) -> bool:
    return pattern is not None and pattern.search(text) is not None


def _fires(rule: Rule, parts: Parts) -> bool:
    return (
        _hit(rule.sender, parts.sender)
        or _hit(rule.subject, parts.subject)
        or _hit(rule.body, parts.flat)
        or _hit(rule.line, parts.body)
        or _hit(rule.label, parts.labels)
        or _hit(rule.attach, parts.attachments)
        or any(check(parts) for check in rule.checks)
    )


def classify_parts(parts: Parts) -> str | None:
    """The category of the first rule that fires, or None for ordinary mail."""
    for rule in RULES:
        if _fires(rule, parts):
            return rule.category
    return None


def phrase(category: str) -> str:
    """'a one-time code', 'a bank statement', ... for sentences."""
    return CATEGORIES.get(category, CATEGORIES["unclassified"])[0]


def noun(category: str) -> str:
    """'OTP', 'statement', ... for counts."""
    return CATEGORIES.get(category, CATEGORIES["unclassified"])[1]


def mention(stub: dict[str, object]) -> str:
    """The only sentence ever written about a sensitive message."""
    return f"{phrase(str(stub.get('category')))} from {stub.get('from_name') or 'an unknown sender'}"


def action_title(stub: dict[str, object]) -> str | None:
    """A content-free to-do title for categories that imply an action, else None."""
    template = ACTION_TITLES.get(str(stub.get("category")))
    return (
        template.format(sender=stub.get("from_name") or "an unknown sender")
        if template
        else None
    )
