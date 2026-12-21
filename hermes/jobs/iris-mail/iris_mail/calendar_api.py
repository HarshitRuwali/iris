"""Google Calendar access: GET to read, and exactly one write, `events.insert`.

Every Calendar API call in iris-mail goes through `calendar_request`. Its allowlist is the
four entries below. There is no code path that updates, patches, moves, imports, deletes or
quick-adds an event, or touches calendar settings or sharing; such an endpoint raises before
a socket is opened. `events.insert` is further restricted: POST only, the `primary` calendar
only, no query parameters, and a body limited to `INSERT_BODY_KEYS` (no attendees, so no
invitation is ever sent to anyone).
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .common import IrisMailError
from .gmail_api import _RETRY_STATUS, _http_error_message

log = logging.getLogger("iris_mail")

CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"
PRIMARY = "primary"

# Endpoint name -> (HTTP method, path template). This table is the whole allowlist.
ALLOWED_ENDPOINTS: dict[str, tuple[str, str]] = {
    "calendarList.list": ("GET", "/users/me/calendarList"),
    "events.list": ("GET", "/calendars/{calendarId}/events"),
    "events.get": ("GET", "/calendars/{calendarId}/events/{eventId}"),
    "events.insert": ("POST", "/calendars/{calendarId}/events"),
}
WRITE_ENDPOINTS = frozenset({"events.insert"})
INSERT_BODY_KEYS = frozenset(
    {"id", "summary", "description", "start", "end", "reminders"}
)

_CALENDAR_ID = re.compile(r"[A-Za-z0-9_.@#+-]{1,256}")
_EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,1024}")
_MAX_PAGES = 5
READ_RETRIES = 2

# Replaced in tests so retries do not slow the suite down.
_sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class Call:
    """The arguments of one Calendar API call besides its method, name and token."""

    calendar_id: str | None = None
    event_id: str | None = None
    params: dict[str, Any] | None = None
    body: dict[str, Any] | None = None


class ForbiddenCalendarCall(IrisMailError):
    """Raised for any endpoint off the allowlist or a write outside the one allowed shape."""


class CalendarError(IrisMailError):
    """The Calendar API answered with an error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Calendar API {status}: {message}")
        self.status = status


def _build_url(base_url: str, endpoint: str, call: Call) -> str:
    template = ALLOWED_ENDPOINTS[endpoint][1]
    if "{calendarId}" in template:
        if call.calendar_id is None or not _CALENDAR_ID.fullmatch(call.calendar_id):
            raise ForbiddenCalendarCall(f"{endpoint} needs a plain calendar id")
        quoted = urllib.parse.quote(call.calendar_id, safe="")
        template = template.replace("{calendarId}", quoted)
    elif call.calendar_id is not None:
        raise ForbiddenCalendarCall(f"{endpoint} takes no calendar id")
    if "{eventId}" in template:
        if call.event_id is None or not _EVENT_ID.fullmatch(call.event_id):
            raise ForbiddenCalendarCall(f"{endpoint} needs a plain event id")
        template = template.replace("{eventId}", call.event_id)
    elif call.event_id is not None:
        raise ForbiddenCalendarCall(f"{endpoint} takes no event id")
    url = base_url.rstrip("/") + template
    if not call.params:
        return url
    return f"{url}?{urllib.parse.urlencode(call.params, doseq=True)}"


def _check_insert(call: Call) -> None:
    if call.calendar_id != PRIMARY:
        raise ForbiddenCalendarCall(
            "events.insert is only allowed on the primary calendar"
        )
    if call.params:
        raise ForbiddenCalendarCall("events.insert takes no query parameters")
    if not isinstance(call.body, dict):
        raise ForbiddenCalendarCall("events.insert needs a JSON object body")
    extra = sorted(set(call.body) - INSERT_BODY_KEYS)
    if extra:
        raise ForbiddenCalendarCall(
            f"events.insert body may not carry {', '.join(extra)} (attendees and anything "
            "beyond the event itself are refused)"
        )


def _check_allowed(method: str, endpoint: str, call: Call) -> None:
    """Raise unless this exact method, endpoint and shape is on the allowlist."""
    if endpoint not in ALLOWED_ENDPOINTS:
        raise ForbiddenCalendarCall(
            f"Calendar endpoint {endpoint!r} is not on the allowlist"
        )
    allowed_method = ALLOWED_ENDPOINTS[endpoint][0]
    if method != allowed_method:
        raise ForbiddenCalendarCall(
            f"Calendar method {method!r} is not allowed for {endpoint} "
            f"(only {allowed_method})"
        )
    if endpoint in WRITE_ENDPOINTS:
        _check_insert(call)
    elif call.body is not None:
        raise ForbiddenCalendarCall(f"{endpoint} takes no request body")


def calendar_request(
    method: str,
    endpoint: str,
    token: str,
    call: Call | None = None,
    *,
    base_url: str = CALENDAR_BASE,
) -> dict[str, Any]:
    """The only function that talks to the Calendar API: an allowlisted call, nothing else."""
    call = call or Call()
    _check_allowed(method, endpoint, call)
    url = _build_url(base_url, endpoint, call)
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if call.body is not None:
        data = json.dumps(call.body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    # A retried insert could create the event twice.
    retries = 0 if endpoint in WRITE_ENDPOINTS else READ_RETRIES
    for attempt in range(retries + 1):
        try:
            return _read_json(request)
        except IrisMailError as exc:
            _raise_unless_retryable(exc, attempt, retries)
        _sleep(2**attempt)
    raise IrisMailError("Calendar request failed")  # pragma: no cover


def _raise_unless_retryable(exc: IrisMailError, attempt: int, retries: int) -> None:
    permanent = isinstance(exc, CalendarError) and exc.status not in _RETRY_STATUS
    if permanent or attempt >= retries:
        raise exc
    log.warning("Calendar request failed (%s); retrying", exc)


def _read_json(request: urllib.request.Request) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise CalendarError(exc.code, _http_error_message(exc)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise IrisMailError(f"Calendar API unreachable: {exc}") from exc


_EVENT_FIELDS = (
    "nextPageToken,items(id,iCalUID,status,summary,location,start,end,"
    "attendees(self,responseStatus),eventType)"
)


class CalendarClient:
    """Thin client. `token_provider` returns a fresh access token."""

    def __init__(
        self, token_provider: Callable[[], str], base_url: str = CALENDAR_BASE
    ) -> None:
        self._token_provider = token_provider
        self._base_url = base_url

    def _call(self, method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        return calendar_request(
            method,
            endpoint,
            self._token_provider(),
            Call(**kwargs),
            base_url=self._base_url,
        )

    def calendars(self) -> list[dict[str, str]]:
        """The calendars to read: the account's selected ones, or just `primary`.

        `calendarList.list` is not authorised by the `calendar.events` scope, so the usual
        answer is a 403 and the primary calendar is the only one read.
        """
        try:
            reply = self._call(
                "GET", "calendarList.list", params={"minAccessRole": "reader"}
            )
        except CalendarError as exc:
            if exc.status != 403:
                raise
            log.debug(
                "calendar list not permitted by the granted scope; using primary only"
            )
            return [{"id": PRIMARY, "name": PRIMARY}]
        found = [
            {
                "id": item["id"],
                "name": item.get("summaryOverride")
                or item.get("summary")
                or item["id"],
            }
            for item in reply.get("items", [])
            if item.get("selected") is not False
            and item.get("accessRole") != "freeBusyReader"
        ]
        return found or [{"id": PRIMARY, "name": PRIMARY}]

    def events(
        self,
        calendar_id: str,
        time_min: str,
        time_max: str,
        *,
        query: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Raw events overlapping [time_min, time_max), recurring ones expanded, by start."""
        out: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(_MAX_PAGES):
            params: dict[str, Any] = {
                "timeMin": time_min,
                "timeMax": time_max,
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": min(250, limit - len(out)),
                "fields": _EVENT_FIELDS,
            }
            if query:
                params["q"] = query
            if page_token:
                params["pageToken"] = page_token
            reply = self._call(
                "GET", "events.list", calendar_id=calendar_id, params=params
            )
            out.extend(reply.get("items", [])[: limit - len(out)])
            page_token = reply.get("nextPageToken")
            if not page_token or len(out) >= limit:
                break
        return out

    def insert(self, body: dict[str, Any]) -> dict[str, Any]:
        """Create one event on the primary calendar."""
        return self._call("POST", "events.insert", calendar_id=PRIMARY, body=body)

    def event(self, calendar_id: str, event_id: str) -> dict[str, Any]:
        """One raw event by id."""
        return self._call(
            "GET", "events.get", calendar_id=calendar_id, event_id=event_id
        )
