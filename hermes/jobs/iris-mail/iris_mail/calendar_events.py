"""Calendar events as records: windows, cleaning, merging accounts, text output, and creation.

Event text is untrusted data, exactly like mail: titles and locations are stripped of links,
addresses and control characters and clipped before anyone sees them, and the sensitive-text
guard judges them first (an event whose text is a secret keeps its time and loses its title). Nothing in an
event is ever treated as an instruction.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

from .calendar_api import CalendarClient
from .common import IrisMailError
from .glance import clean_text, render
from .google_auth import CalendarNotGranted
from .sensitive import classify_parts, make_parts, phrase

log = logging.getLogger("iris_mail")

DEFAULT_TZ_NAME = "Asia/Kolkata"
MAX_TEXT = 120
MAX_TITLE_INPUT = 200
MAX_DESCRIPTION = 2000
MAX_EVENT_HOURS = 24
PAST_GRACE = timedelta(minutes=1)
MAX_REMINDER_MINUTES = 40320
# Event titles are short and mostly harmless ("Doctor appointment" is exactly what a reminder
# needs), so only text that is itself a secret is hidden: codes, ID and card or account numbers.
SECRET_CATEGORIES = frozenset(
    {"otp", "password_reset", "government_id", "financial_account", "unclassified"}
)
_ISO_WITH_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def display_tz() -> tzinfo:
    """Asia/Kolkata. The fixed +05:30 fallback is exact (India has no daylight saving)."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(DEFAULT_TZ_NAME)
    except Exception:  # noqa: BLE001  no tz database on this host
        return timezone(timedelta(hours=5, minutes=30), "IST")


# ---- windows ---------------------------------------------------------------------


def today_window(now: datetime, tz: tzinfo) -> tuple[datetime, datetime]:
    start = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def forward_window(
    now: datetime, delta: timedelta, tz: tzinfo
) -> tuple[datetime, datetime]:
    start = now.astimezone(tz)
    return start, start + delta


# ---- records ---------------------------------------------------------------------


def _moment(block: Any, tz: tzinfo) -> tuple[datetime, bool] | None:
    if not isinstance(block, dict):
        return None
    try:
        if block.get("dateTime"):
            return datetime.fromisoformat(str(block["dateTime"])).astimezone(tz), False
        if block.get("date"):
            day = date.fromisoformat(str(block["date"]))
            return datetime(day.year, day.month, day.day, tzinfo=tz), True
    except ValueError:
        return None
    return None


def _declined(raw: dict[str, Any]) -> bool:
    return any(
        a.get("self") and a.get("responseStatus") == "declined"
        for a in raw.get("attendees", [])
        if isinstance(a, dict)
    )


def event_record(
    raw: dict[str, Any], account: str, calendar_name: str, tz: tzinfo
) -> dict[str, Any] | None:
    """One cleaned record, or None for events that are cancelled, declined or unreadable."""
    if raw.get("status") == "cancelled" or _declined(raw):
        return None
    start, end = _moment(raw.get("start"), tz), _moment(raw.get("end"), tz)
    if start is None or end is None:
        return None
    record: dict[str, Any] = {
        "account": account,
        "calendar": clean_text(calendar_name, 60),
        "id": str(raw.get("id", "")),
        "start": start[0].isoformat(),
        "end": end[0].isoformat(),
        "all_day": start[1],
    }
    title = str(raw.get("summary") or "")
    location = str(raw.get("location") or "")
    category = classify_parts(make_parts(sender="", subject=title, body=location))
    if category in SECRET_CATEGORIES:
        return {
            **record,
            "title": None,
            "location": "",
            "sensitive": True,
            "category": category,
        }
    return {
        **record,
        "title": clean_text(title, MAX_TEXT) or "(no title)",
        "location": clean_text(location, MAX_TEXT),
    }


def _dedupe_key(raw: dict[str, Any]) -> str:
    return str(raw.get("iCalUID") or raw.get("id") or id(raw))


def matches(record: dict[str, Any], query: str) -> bool:
    """Every word of `query` appears in the event's title or location (case-insensitive)."""
    if record.get("sensitive"):
        return False
    haystack = f"{record['title']} {record['location']}".lower()
    return all(word in haystack for word in query.lower().split())


@dataclass
class CalendarResult:
    events: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(
        default_factory=list
    )  # accounts skipped: calendar not granted
    errors: list[dict[str, str]] = field(default_factory=list)  # accounts that failed
    accounts: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Lookup:
    """What to ask every account's calendar."""

    time_min: str
    time_max: str
    tz: tzinfo
    query: str | None = None
    limit: int = 100


def _collect_one(
    result: CalendarResult,
    name: str,
    make_client: Callable[[str], CalendarClient],
    lookup: Lookup,
    strict: bool,
) -> None:
    """Add one account's events to `result`; its failure is recorded unless `strict`."""
    try:
        result.events.extend(_account_events(make_client(name), name, lookup))
    except CalendarNotGranted:
        if strict:
            raise
        result.notes.append(f"{name}: calendar not granted")
    except IrisMailError as exc:
        if strict:
            raise
        result.errors.append({"account": name, "error": str(exc)})


def collect_events(
    names: list[str],
    make_client: Callable[[str], CalendarClient],
    window: tuple[datetime, datetime],
    tz: tzinfo,
    *,
    query: str | None = None,
    limit: int = 100,
    strict: bool = False,
) -> CalendarResult:
    """Events of every named account in one list, sorted by start.

    With `strict` (one account asked for by name) a failure raises. Otherwise a failing
    account is reported in `errors`, and one signed in without calendar access in `notes`,
    and the others still answer.
    """
    result = CalendarResult(accounts=list(names))
    lookup = Lookup(window[0].isoformat(), window[1].isoformat(), tz, query, limit)
    for name in names:
        _collect_one(result, name, make_client, lookup, strict)
    order = {name: i for i, name in enumerate(names)}
    result.events.sort(
        key=lambda e: (e["start"], order[e["account"]], e["title"] or "")
    )
    return result


def _raw_events(client: CalendarClient, lookup: Lookup) -> Iterator[tuple[str, dict]]:
    """(calendar name, raw event) for every calendar the client reads."""
    for calendar in client.calendars():
        raws = client.events(
            calendar["id"],
            lookup.time_min,
            lookup.time_max,
            query=lookup.query,
            limit=lookup.limit,
        )
        yield from ((calendar["name"], raw) for raw in raws)


def _account_events(
    client: CalendarClient, name: str, lookup: Lookup
) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for calendar_name, raw in _raw_events(client, lookup):
        key = _dedupe_key(raw)
        if key in seen:
            continue
        seen.add(key)
        record = event_record(raw, name, calendar_name, lookup.tz)
        if record is not None and (not lookup.query or matches(record, lookup.query)):
            out.append(record)
    return out


# ---- text output -----------------------------------------------------------------


def _event_line(record: dict[str, Any], tz: tzinfo, show_date: bool) -> str:
    start = datetime.fromisoformat(record["start"]).astimezone(tz)
    end = datetime.fromisoformat(record["end"]).astimezone(tz)
    prefix = f"{start:%a %d %b} " if show_date else ""
    if record["all_day"]:
        when = f"{prefix}all day"
    else:
        span = f"{end:%H:%M}" if end.date() == start.date() else f"{end:%a %H:%M}"
        when = f"{prefix}{start:%H:%M}-{span}"
    title = (
        record["title"]
        if not record.get("sensitive")
        else f"a private event ({phrase(record['category'])})"
    )
    place = f" ({record['location']})" if record.get("location") else ""
    return f"{when} [{record['account']}] {title}{place}"


def render_events(
    headline: str, result: CalendarResult, tz: tzinfo, *, show_date: bool
) -> str:
    """Headline, at most five bullets, one 'Also:' line (the shape every glance follows)."""
    bullets = [_event_line(e, tz, show_date) for e in result.events]
    also = []
    if len(bullets) > 5:
        also.append(f"{len(bullets) - 5} more")
    also += result.notes
    also += [f"{e['account']} calendar failed" for e in result.errors]
    return render(headline, bullets, also)


# ---- creating an event -----------------------------------------------------------


def parse_when(text: str, tz: tzinfo, what: str) -> datetime:
    """ISO date and time; Asia/Kolkata unless the text carries an offset (`Z` included)."""
    text = text.strip()
    if not _ISO_WITH_TIME.match(text):
        raise IrisMailError(f"{what} needs a date and a time, like 2026-12-04T17:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise IrisMailError(f"{what} is not a valid ISO time: {text!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)


def validate_text(text: str, what: str, limit: int, *, required: bool) -> str:
    cleaned = _CONTROL.sub(" ", text).strip()
    if required and not cleaned:
        raise IrisMailError(f"{what} must not be empty")
    if len(cleaned) > limit:
        raise IrisMailError(f"{what} is longer than {limit} characters")
    return cleaned


def stable_event_id(account: str, title: str, start: datetime, end: datetime) -> str:
    """Same account, title and times give the same id, so a repeat is refused, not doubled."""
    digest = hashlib.sha1(
        f"{account}|{title}|{start.isoformat()}|{end.isoformat()}".encode()
    ).digest()
    return base64.b32hexencode(digest).decode("ascii").lower().rstrip("=")


@dataclass(frozen=True)
class NewEvent:
    """What the caller asked for, before any check."""

    title: str
    start: datetime
    end: datetime | None = None
    minutes: int | None = None
    description: str | None = None
    reminder_minutes: int | None = None


def _event_end(event: NewEvent) -> datetime:
    """The end time, from exactly one of `end` and `minutes`."""
    if (event.end is None) == (event.minutes is None):
        raise IrisMailError("give exactly one of --end and --minutes")
    if event.end is not None:
        return event.end
    assert event.minutes is not None
    if event.minutes <= 0:
        raise IrisMailError("--minutes must be positive")
    return event.start + timedelta(minutes=event.minutes)


def _check_times(start: datetime, end: datetime, now: datetime, force: bool) -> None:
    if end <= start:
        raise IrisMailError("the event must end after it starts")
    if start < now - PAST_GRACE and not force:
        raise IrisMailError(
            "the event starts in the past (use --force to create it anyway)"
        )
    if end - start > timedelta(hours=MAX_EVENT_HOURS) and not force:
        raise IrisMailError(
            f"the event is longer than {MAX_EVENT_HOURS} hours "
            "(use --force to create it anyway)"
        )


def _reminders(minutes: int) -> dict[str, Any]:
    if not 0 <= minutes <= MAX_REMINDER_MINUTES:
        raise IrisMailError(f"--reminder-minutes must be 0 to {MAX_REMINDER_MINUTES}")
    return {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": minutes}],
    }


def build_event(
    account: str, event: NewEvent, now: datetime, force: bool
) -> dict[str, Any]:
    """The exact `events.insert` body, after every check."""
    title = validate_text(event.title, "--title", MAX_TITLE_INPUT, required=True)
    end = _event_end(event)
    _check_times(event.start, end, now, force)
    body: dict[str, Any] = {
        "id": stable_event_id(account, title, event.start, end),
        "summary": title,
        "start": {"dateTime": event.start.isoformat()},
        "end": {"dateTime": end.isoformat()},
    }
    if event.description is not None:
        body["description"] = validate_text(
            event.description, "--description", MAX_DESCRIPTION, required=False
        )
    if event.reminder_minutes is not None:
        body["reminders"] = _reminders(event.reminder_minutes)
    return body
