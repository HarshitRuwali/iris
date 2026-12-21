""" "Important" mail: messages from real people, not newsletters, notifications or bots.

`from_a_person` judges a record (as `gmail_records` builds it) from headers first, then
sender heuristics. The sensitive-mail guard has already run by then: sensitive messages are
stubs without headers, and `split_important` handles those separately.
"""

from __future__ import annotations

import email.utils
import re
from typing import Any

from .common import IrisMailError
from .glance import clean_text, one_line, render
from .mailparse import is_sensitive

# Gmail's own tabs. System label names match their ids (CATEGORY_PROMOTIONS, ...).
BULK_CATEGORIES = frozenset({"promotions", "social", "updates", "forums"})
BULK_LABELS = frozenset({"spam", "trash"})
# Sensitive stubs in these categories come from machines (codes, alerts, statements): not
# "important mail from people", so they are counted and left out. Any other category may be
# a person writing about something private, and its stub stays.
AUTOMATED_SENSITIVE = frozenset(
    {
        "otp",
        "password_reset",
        "security_alert",
        "bank_transaction",
        "bank_statement",
        "financial_account",
    }
)

# Sender local parts that are a role or a machine, never a person.
_ROLE_LOCALS = frozenset(
    {
        "info", "hello", "hi", "team", "support", "help", "helpdesk", "billing", "invoice",
        "invoices", "receipt", "receipts", "order", "orders", "shipping", "sales",
        "marketing", "admin", "accounts", "account", "security", "service", "services",
        "careers", "jobs", "automated", "system", "news", "newsletter", "newsletters",
        "update", "updates", "digest", "alert", "alerts", "notify", "postmaster",
        "mailer", "mail", "contact", "feedback", "subscriptions", "offers", "promo",
        "promotions", "reminder", "reminders", "events", "webinar", "community",
    }
)  # fmt: skip
_AUTOMATED_LOCAL_PARTS = (
    "noreply", "no-reply", "no_reply", "no.reply", "donotreply", "do-not-reply",
    "do_not_reply", "do.not.reply", "notification", "bounce", "mailer-daemon",
)  # fmt: skip
_ESP_DOMAINS = (
    "amazonses.com", "sendgrid.net", "mailchimp.com", "mcsv.net", "mcdlv.net", "rsgsv.net",
    "mandrillapp.com", "mailgun.org", "mailgun.net", "sparkpostmail.com", "mktomail.com",
    "constantcontact.com", "sendinblue.com", "brevo.com", "hubspotemail.net",
    "klaviyomail.com", "postmarkapp.com", "exacttarget.com", "customeriomail.com",
)  # fmt: skip
_BULK_SUBDOMAINS = frozenset(
    {
        "email", "e", "em", "news", "newsletter", "mailer", "notify", "notifications",
        "bounce", "bounces", "marketing", "send", "sender", "click", "mkt", "t",
    }
)  # fmt: skip
_ROLE_NAME = re.compile(
    r"(^|\s|\()(no[- ]?reply|notifications?|alerts?|newsletter|digest|support|"
    r"customer (care|service)|team|bot|mailer-daemon|do not reply)\)?$",
    re.IGNORECASE,
)


def _address_parts(from_header: str) -> tuple[str, str, str]:
    name, address = email.utils.parseaddr(from_header)
    local, _, domain = address.lower().rpartition("@")
    return name, local.split("+", 1)[0], domain


def _role_or_domain_reason(local: str, domain: str) -> str | None:
    if local in _ROLE_LOCALS or any(m in local for m in _AUTOMATED_LOCAL_PARTS):
        return "role or automated sender address"
    if any(domain == d or domain.endswith("." + d) for d in _ESP_DOMAINS):
        return "bulk mail service"
    labels = domain.split(".")
    if len(labels) >= 3 and labels[0] in _BULK_SUBDOMAINS:
        return "bulk mail subdomain"
    return None


def _automated_sender(from_header: str) -> str | None:
    """Why the sender is not a person, or None."""
    name, local, domain = _address_parts(from_header)
    if not local or not domain:
        return "no usable sender address"
    reason = _role_or_domain_reason(local, domain)
    if reason is None and name and _ROLE_NAME.search(name.strip()):
        return "role or automated sender name"
    return reason


def _bulk_label(labels: list[str]) -> str | None:
    for label in labels:
        flat = label.lower().removeprefix("category_")
        if flat in BULK_CATEGORIES or label.lower() in BULK_LABELS:
            return "gmail category or spam"
    return None


def not_a_person_reason(record: dict[str, Any]) -> str | None:
    """Why this (non-sensitive) record is automated mail, or None if a person sent it."""
    if record.get("list_id") or record.get("has_list_unsubscribe"):
        return "mailing list headers"
    if record.get("is_newsletter") or record.get("precedence") in {
        "bulk",
        "list",
        "junk",
    }:
        return "bulk precedence"
    auto = record.get("auto_submitted")
    if auto and auto != "no":
        return "auto-submitted"
    return _bulk_label(record.get("labels") or []) or _automated_sender(
        str(record.get("from") or "")
    )


def from_a_person(record: dict[str, Any]) -> bool:
    return not is_sensitive(record) and not_a_person_reason(record) is None


def _verdict(record: dict[str, Any]) -> str:
    """`kept`, `automated` or `sensitive_skipped` for one record."""
    if is_sensitive(record):
        automated = record.get("category") in AUTOMATED_SENSITIVE
        return "sensitive_skipped" if automated else "kept"
    return "kept" if not_a_person_reason(record) is None else "automated"


def split_important(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """(kept records, counts). Sensitive stubs are judged by category, the rest by headers."""
    kept: list[dict[str, Any]] = []
    counts = {"examined": len(records), "automated": 0, "sensitive_skipped": 0}
    for record in records:
        verdict = _verdict(record)
        if verdict == "kept":
            kept.append(record)
        else:
            counts[verdict] += 1
    return kept, counts


def important_query(days: int) -> str:
    """Server-side narrowing; `split_important` is still what decides."""
    if not 1 <= days <= 90:
        raise IrisMailError("--days must be 1 to 90")
    tabs = " ".join(f"-category:{name}" for name in sorted(BULK_CATEGORIES))
    return f"in:inbox newer_than:{days}d -from:me {tabs}"


def important_line(record: dict[str, Any]) -> str:
    """One glance bullet for a kept record."""
    account = f"[{record['account']}] "
    if is_sensitive(record):
        return f"{account}{record['from_name']}: private message"
    name, address = email.utils.parseaddr(str(record.get("from") or ""))
    sender = clean_text(name or address.split("@")[0], 40)
    return one_line(f"{account}{sender}: {clean_text(record.get('subject'), 90)}")


def render_important(
    days: int,
    kept: list[dict[str, Any]],
    counts: dict[str, int],
    errors: list[dict[str, str]],
) -> str:
    bullets = [important_line(r) for r in kept]
    also = []
    if len(bullets) > 5:
        also.append(f"{len(bullets) - 5} more")
    if counts["automated"]:
        also.append(f"{counts['automated']} automated skipped")
    if counts["sensitive_skipped"]:
        also.append(f"{counts['sensitive_skipped']} sensitive automated skipped")
    also += [f"{e['account']} mail failed" for e in errors]
    return render(
        f"Important mail, last {days} day(s): {len(kept)} from people", bullets, also
    )
