"""Offline mail source: a directory of .eml files (fixtures, exports, live checks)."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .common import IrisMailError
from .gmail_api import GmailClient, gmail_records
from .mailparse import DEFAULT_BODY_CHARS, message_record, parse_date, parse_raw

log = logging.getLogger("iris_mail")

_LABEL = re.compile(r"[^\x00-\x1f\"\\]{1,100}")


def eml_records(
    directory: Path,
    since: timedelta | None,
    limit: int,
    body_chars: int = DEFAULT_BODY_CHARS,
    now: datetime | None = None,
) -> Iterator[dict[str, Any]]:
    """Records from `*.eml` files in `directory`, newest first, within the window."""
    if not directory.is_dir():
        raise IrisMailError(f"{directory} is not a directory")
    cutoff = None if since is None else (now or datetime.now(timezone.utc)) - since
    records = []
    for path in sorted(directory.glob("*.eml")):
        raw = path.read_bytes()
        moment = parse_date(str(parse_raw(raw).get("Date") or ""))
        record = message_record(
            raw, msg_id=f"eml:{path.name}", labels=["eml"], body_chars=body_chars
        )
        record["internal_date_ms"] = int(moment.timestamp() * 1000) if moment else 0
        if cutoff is None or moment is None or moment >= cutoff:
            records.append(record)
    records.sort(key=lambda r: r["internal_date_ms"], reverse=True)
    yield from records[:limit]


def newsletter_query(
    label: str, query: str | None, since: timedelta | None, now: datetime | None = None
) -> str:
    """Gmail search for the digest: the label (or a custom query), limited to the window."""
    if query is None and not _LABEL.fullmatch(label):
        raise IrisMailError(f"unacceptable Gmail label name {label!r}")
    base = query if query is not None else f'label:"{label}"'
    if since is None:
        return base
    cutoff = (now or datetime.now(timezone.utc)) - since
    return f"{base} after:{int(cutoff.timestamp())}"


def gmail_newsletter_records(
    client: GmailClient,
    label: str,
    query: str | None,
    since: timedelta | None,
    limit: int,
    body_chars: int = DEFAULT_BODY_CHARS,
) -> Iterator[dict[str, Any]]:
    """Newsletters from a Gmail label (or custom query). Header detection still filters later."""
    if query is None and label.lower() not in {
        n.lower() for n in client.labels().values()
    }:
        raise IrisMailError(
            f"Gmail has no label named {label!r}. Create it and a filter that applies it "
            "to your newsletters (see the README), or pass --query."
        )
    yield from gmail_records(
        client, newsletter_query(label, query, since), limit, body_chars
    )
