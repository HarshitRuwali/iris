"""Turn raw RFC 822 messages into the JSON records iris-mail emits.

Gmail (format=raw) and Proton (IMAP BODY.PEEK[]) both end up here, so
newsletter detection and HTML-to-text behave identically for both.

`message_record` is also where the sensitive-mail guard runs: the message is
classified in memory first, and a sensitive one is returned as a stub with no
subject, snippet or body (see `sensitive.py`). Nothing downstream ever sees it.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import logging
import re
from datetime import datetime
from email.message import EmailMessage, Message
from html.parser import HTMLParser
from typing import Any

from .sensitive import (
    MAX_SCAN_CHARS,
    Parts,
    ScanLimitExceeded,
    classify_parts,
    make_parts,
)

log = logging.getLogger("iris_mail")

DEFAULT_BODY_CHARS = 6000
BULK_PRECEDENCE = frozenset({"bulk", "list", "junk"})
_MIN_PLAIN_CHARS = 200

_SKIP_TAGS = frozenset({"script", "style", "head", "title", "noscript", "template"})
_PARA_TAGS = frozenset(
    {
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "pre",
        "ul",
        "ol",
        "table",
        "hr",
    }
)
_LINE_TAGS = frozenset(
    {
        "div",
        "section",
        "article",
        "header",
        "footer",
        "tr",
        "br",
        "form",
        "figure",
        "main",
        "nav",
    }
)
_INVISIBLE = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad\u034f\u2028\u2029]")
_NOISE_LINE = re.compile(r"^[\W_]{3,}$")


class _TextExtractor(HTMLParser):
    """Collect visible text, keeping paragraph and list structure, dropping URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._pre = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "body":
            self._skip = 0
        if tag == "pre":
            self._pre += 1
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in ("td", "th"):
            self.parts.append(" ")
        elif tag in _PARA_TAGS or tag in _LINE_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "pre":
            self._pre = max(0, self._pre - 1)
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag in _PARA_TAGS:
            self.parts.append("\n\n")
        elif tag in _LINE_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            # Whitespace in HTML is insignificant outside <pre>; only tags make line breaks.
            self.parts.append(data if self._pre else re.sub(r"\s+", " ", data))


def tidy_text(text: str) -> str:
    """Normalise whitespace, drop invisible characters and separator-only lines."""
    text = _INVISIBLE.sub("", text.replace("\xa0", " ").replace("\r\n", "\n"))
    lines: list[str] = []
    for raw in text.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", raw).strip()
        if line and _NOISE_LINE.match(line):
            continue
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip()


def html_to_text(html: str) -> str:
    """Convert an HTML document to readable plain text (no URLs, no scripts)."""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    return tidy_text("".join(parser.parts))


def _part_text(part: Message | None) -> str:
    """Decode a text part, tolerating unknown charsets."""
    if part is None:
        return ""
    try:
        return str(part.get_content())
    except (LookupError, UnicodeDecodeError, ValueError, AssertionError) as exc:
        log.debug(
            "get_content failed (%s); decoding payload leniently", type(exc).__name__
        )
    payload = part.get_payload(decode=True)
    return payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""


def extract_text(msg: EmailMessage) -> str:
    """Best plain-text rendering of a message body (plain preferred, else HTML)."""
    plain = tidy_text(_part_text(msg.get_body(preferencelist=("plain",))))
    if len(plain) >= _MIN_PLAIN_CHARS:
        return plain
    html_part = msg.get_body(preferencelist=("html",))
    html = html_to_text(_part_text(html_part)) if html_part is not None else ""
    return html if len(html) > len(plain) else plain


def _header(msg: Message, name: str) -> str:
    """A header as clean text; malformed headers degrade instead of raising."""
    try:
        value = msg.get(name)
        return "" if value is None else " ".join(str(value).split())
    except (ValueError, TypeError, IndexError) as exc:
        log.warning("unreadable %s header (%s)", name, type(exc).__name__)
        return ""


def is_newsletter_headers(list_id: str, list_unsubscribe: str, precedence: str) -> bool:
    """Newsletter test: List-Id or List-Unsubscribe present, or Precedence: bulk."""
    return bool(
        list_id or list_unsubscribe or precedence.strip().lower() in BULK_PRECEDENCE
    )


def newsletter_flags(msg: Message) -> dict[str, Any]:
    """The List-* and Precedence facts plus the combined verdict."""
    list_id = _header(msg, "List-Id")
    unsubscribe = _header(msg, "List-Unsubscribe")
    precedence = _header(msg, "Precedence")
    return {
        "list_id": list_id or None,
        "has_list_unsubscribe": bool(unsubscribe),
        "precedence": precedence.lower() or None,
        "auto_submitted": _header(msg, "Auto-Submitted").lower() or None,
        "is_newsletter": is_newsletter_headers(list_id, unsubscribe, precedence),
    }


def parse_raw(raw: bytes) -> EmailMessage:
    """Parse RFC 822 bytes with the modern policy."""
    parsed = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(parsed, EmailMessage)
    return parsed


def parse_date(value: str) -> datetime | None:
    """Parse an RFC 2822 Date header to an aware datetime, or None."""
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    return parsed


def record_moment(date_text: str) -> datetime | None:
    """The datetime of a record's `date` field (ISO from us, RFC 2822 if unparsed)."""
    try:
        return datetime.fromisoformat(date_text)
    except ValueError:
        return parse_date(date_text)


def _attachment_names(msg: EmailMessage) -> list[str]:
    names: list[str] = []
    for part in msg.iter_attachments():
        names.append(part.get_filename() or part.get_content_type())
    return names[:10]


_DIGIT_RUN = re.compile(r"\d{4,}")
_OUTPUT_HEADERS = ("To", "Cc", "Reply-To", "List-Id", "Message-ID")


def sender_label(from_header: str) -> str:
    """Display name, else the sender's domain: all a sensitive stub says about the sender.

    Runs of four or more digits are masked, since a display name can itself carry a code.
    """
    name, address = email.utils.parseaddr(from_header)
    label = name or address.split("@")[-1] or "an unknown sender"
    flat = " ".join(_INVISIBLE.sub("", label).split())[:60]
    return _DIGIT_RUN.sub("****", flat)


def _scan_clean(text: str) -> str:
    """Drop invisible and undecodable characters so they cannot split a code or keyword."""
    return _INVISIBLE.sub("", text).replace(chr(0xFFFD), "")


def _scan_parts(msg: EmailMessage, labels: list[str], snippet: str) -> Parts:
    """Everything iris-mail could output about a message, as strings kept only in memory.

    This is a superset of the output (plain body, HTML source, HTML as text, the extracted
    body, snippet, headers, attachment names), never a truncated or reshaped copy of it.
    """
    plain = _part_text(msg.get_body(preferencelist=("plain",)))
    html = _part_text(msg.get_body(preferencelist=("html",)))
    if len(plain) + len(html) > MAX_SCAN_CHARS:
        raise ScanLimitExceeded
    # The extracted output body is plain or html_to_text(html) re-spaced, so it adds nothing here.
    texts = [plain, html, html_to_text(html) if html else "", snippet]
    headers = " ".join(_header(msg, name) for name in _OUTPUT_HEADERS)
    names = _attachment_names(msg)
    return make_parts(
        sender=_header(msg, "From"),
        subject=_scan_clean(" ".join([_header(msg, "Subject"), *names])),
        attachments=_scan_clean("\n".join(names)),
        body=_scan_clean("\n".join(texts)),
        labels="\n".join(labels),
        extra=_scan_clean(headers),
    )


def classify_sensitive(
    msg: EmailMessage, labels: list[str] | None = None, snippet: str = ""
) -> str | None:
    """Category if the message is sensitive, else None. Fails closed: errors count as sensitive."""
    try:
        return classify_parts(_scan_parts(msg, labels or [], snippet))
    except ScanLimitExceeded:
        log.warning("message too large to scan completely; treating it as sensitive")
        return "unclassified"
    except Exception as exc:  # noqa: BLE001  fail closed on anything unexpected
        log.error(
            "sensitive check failed (%s); treating the message as sensitive",
            type(exc).__name__,
        )
        return "unclassified"


def sensitive_stub(msg_id: str, from_header: str, category: str) -> dict[str, Any]:
    """All that survives of a sensitive message."""
    return {
        "id": msg_id,
        "from_name": sender_label(from_header),
        "category": category,
        "sensitive": True,
    }


def is_sensitive(record: dict[str, Any]) -> bool:
    return record.get("sensitive") is True


def _clip(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + " [truncated]", True


def message_record(
    raw: bytes,
    *,
    msg_id: str,
    thread_id: str | None = None,
    labels: list[str] | None = None,
    snippet: str | None = None,
    body_chars: int = DEFAULT_BODY_CHARS,
) -> dict[str, Any]:
    """Build the JSON-lines record for one message."""
    msg = parse_raw(raw)
    category = classify_sensitive(msg, labels or [], snippet or "")
    if category:
        return sensitive_stub(msg_id, _header(msg, "From"), category)
    body, truncated = _clip(extract_text(msg), body_chars)
    date_header = _header(msg, "Date")
    parsed_date = parse_date(date_header)
    record: dict[str, Any] = {
        "id": msg_id,
        "threadId": thread_id,
        "from": _header(msg, "From"),
        "to": _header(msg, "To"),
        "date": parsed_date.isoformat() if parsed_date else date_header,
        "subject": _header(msg, "Subject"),
        "snippet": snippet if snippet is not None else " ".join(body.split())[:200],
        "labels": labels or [],
        "body": body,
        "body_truncated": truncated,
        "message_id": _header(msg, "Message-ID"),
        "attachments": _attachment_names(msg),
    }
    record.update(newsletter_flags(msg))
    return record
