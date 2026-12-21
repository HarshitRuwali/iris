"""Calendar access: four allowlisted calls, one write, and everything else refused offline."""

from __future__ import annotations

import itertools
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from unittest import mock

from iris_mail import calendar_api
from iris_mail.calendar_api import (
    ALLOWED_ENDPOINTS,
    CALENDAR_BASE,
    INSERT_BODY_KEYS,
    CalendarClient,
    CalendarError,
    Call,
    ForbiddenCalendarCall,
)
from iris_mail.calendar_api import calendar_request as _request

from .helpers import FakeServer, IsolatedCase, Recorded, Reply

BASE = "/calendar/v3"
GOOD_BODY = {
    "id": "abc123",
    "summary": "Dentist",
    "start": {"dateTime": "2026-11-27T17:00:00+05:30"},
    "end": {"dateTime": "2026-11-27T18:00:00+05:30"},
}


def calendar_request(
    method: str,
    endpoint: str,
    token: str,
    *,
    base_url: str = CALENDAR_BASE,
    **call: object,
) -> dict:
    """The real request function with the call's arguments given as keywords."""
    return _request(method, endpoint, token, Call(**call), base_url=base_url)


def timed(event_id: str, summary: str, start: str, end: str, **extra: object) -> dict:
    return {
        "id": event_id,
        "iCalUID": f"{event_id}@example",
        "summary": summary,
        "start": {"dateTime": start},
        "end": {"dateTime": end},
        **extra,
    }


class FakeCalendar(FakeServer):
    """Serves calendar lists and events under /calendar/v3 and records inserts."""

    def __init__(
        self,
        events: dict[str, list[dict]] | None = None,
        calendars: list[dict] | None = None,
        list_status: int = 200,
        events_status: int = 200,
        insert_status: int = 200,
    ) -> None:
        self.events = events or {"primary": []}
        self.calendars = (
            calendars
            if calendars is not None
            else [
                {
                    "id": "primary",
                    "summary": "Main",
                    "selected": True,
                    "accessRole": "owner",
                }
            ]
        )
        self.list_status = list_status
        self.events_status = events_status
        self.insert_status = insert_status
        self.inserted: list[dict] = []
        super().__init__(self._route)

    def _route(self, req: Recorded) -> Reply:
        path = req.path.removeprefix(BASE)
        if path == "/users/me/calendarList":
            if self.list_status != 200:
                return Reply(
                    self.list_status, {"error": {"message": "Insufficient Permission"}}
                )
            return Reply(200, {"items": self.calendars})
        match = re.fullmatch(r"/calendars/([^/]+)/events", path)
        if not match:
            return Reply(404, {"error": {"message": "not found"}})
        calendar = urllib.parse.unquote(match.group(1))
        if req.method == "POST":
            if self.insert_status != 200:
                return Reply(
                    self.insert_status,
                    {"error": {"message": "The requested identifier already exists."}},
                )
            body = req.json()
            self.inserted.append(body)
            return Reply(
                200,
                {
                    "id": body["id"],
                    "htmlLink": "https://www.google.com/calendar/event?eid=zzz",
                },
            )
        if self.events_status != 200:
            return Reply(self.events_status, {"error": {"message": "backend"}})
        params = urllib.parse.parse_qs(req.query)
        items = [e for e in self.events.get(calendar, []) if self._overlaps(e, params)]
        start = int(params.get("pageToken", ["0"])[0])
        page = items[start : start + 2]  # two per page to exercise paging
        body: dict[str, object] = {"items": page}
        if start + 2 < len(items):
            body["nextPageToken"] = str(start + 2)
        return Reply(200, body)

    @staticmethod
    def _overlaps(event: dict, params: dict[str, list[str]]) -> bool:
        """Like Google: an event is returned when it overlaps [timeMin, timeMax)."""
        if "timeMin" not in params:
            return True

        def moment(block: dict) -> datetime:
            if "dateTime" in block:
                return datetime.fromisoformat(block["dateTime"])
            return datetime.fromisoformat(block["date"]).replace(
                tzinfo=timezone(timedelta(hours=5, minutes=30))
            )

        low = datetime.fromisoformat(params["timeMin"][0])
        high = datetime.fromisoformat(params["timeMax"][0])
        return moment(event["start"]) < high and moment(event["end"]) > low

    def event_queries(self) -> list[str]:
        return [
            r.query
            for r in self.requests
            if r.path.endswith("/events") and r.method == "GET"
        ]


class AllowlistTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(calendar_api, "_sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_allowlist_is_exactly_three_reads_and_one_insert(self) -> None:
        self.assertEqual(
            ALLOWED_ENDPOINTS,
            {
                "calendarList.list": ("GET", "/users/me/calendarList"),
                "events.list": ("GET", "/calendars/{calendarId}/events"),
                "events.get": ("GET", "/calendars/{calendarId}/events/{eventId}"),
                "events.insert": ("POST", "/calendars/{calendarId}/events"),
            },
        )
        self.assertEqual(calendar_api.WRITE_ENDPOINTS, {"events.insert"})

    def refused(self, method: str, endpoint: str, **call: object) -> None:
        shape = sorted(call)
        sub = self.subTest(method=method, endpoint=endpoint, call=shape)
        with sub, mock.patch("urllib.request.urlopen") as urlopen:
            self.assert_refused(method, endpoint, call)
            urlopen.assert_not_called()

    def assert_refused(self, method: str, endpoint: str, call: dict) -> None:
        with self.assertRaises(ForbiddenCalendarCall):
            calendar_request(method, endpoint, "tok", **call)

    def test_every_other_write_and_unknown_endpoint_raises_before_a_socket_opens(
        self,
    ) -> None:
        forbidden = [
            "events.update", "events.patch", "events.delete", "events.move", "events.import",
            "events.quickAdd", "events.watch", "events.instances", "acl.insert", "acl.list",
            "acl.delete", "calendars.insert", "calendars.delete", "calendars.clear",
            "calendarList.insert", "calendarList.delete", "settings.list", "channels.stop",
            "freebusy.query", "", "events.insert ", "EVENTS.INSERT",
        ]  # fmt: skip
        shapes = [
            {"calendar_id": "primary", "event_id": "e1", "body": dict(GOOD_BODY)},
            {"calendar_id": "primary", "event_id": "e1"},
            {"calendar_id": "primary"},
            {},
        ]  # a bare shape must be refused on the name alone, not by a missing argument
        methods = ("GET", "POST", "PUT", "PATCH", "DELETE")
        for endpoint, method, shape in itertools.product(forbidden, methods, shapes):
            self.refused(method, endpoint, **shape)

    def test_the_wrong_method_for_an_allowed_endpoint_raises(self) -> None:
        reads = ("calendarList.list", "events.list", "events.get")
        read_methods = ("POST", "PUT", "PATCH", "DELETE", "HEAD", "get")
        for endpoint, method in itertools.product(reads, read_methods):
            self.refused(method, endpoint, calendar_id="primary", event_id="e1")
        insert_methods = ("GET", "PUT", "PATCH", "DELETE", "post")
        for method in insert_methods:
            self.refused(
                method, "events.insert", calendar_id="primary", body=dict(GOOD_BODY)
            )

    def test_insert_is_only_for_the_primary_calendar_with_a_plain_body(self) -> None:
        bad_calls = [
            {"calendar_id": "someone@example.org", "body": dict(GOOD_BODY)},
            {"calendar_id": "team@group.calendar.google.com", "body": dict(GOOD_BODY)},
            {"calendar_id": None, "body": dict(GOOD_BODY)},
            {"calendar_id": "primary", "body": None},
            {"calendar_id": "primary", "body": dict(GOOD_BODY), "params": {"sendUpdates": "all"}},
            {"calendar_id": "primary", "body": {**GOOD_BODY, "attendees": [{"email": "x@y.example"}]}},
            {"calendar_id": "primary", "body": {**GOOD_BODY, "conferenceData": {}}},
            {"calendar_id": "primary", "body": {**GOOD_BODY, "recurrence": ["RRULE:FREQ=DAILY"]}},
            {"calendar_id": "primary", "body": {**GOOD_BODY, "guestsCanModify": True}},
            {"calendar_id": "primary", "body": {**GOOD_BODY, "source": {"url": "https://x.example"}}},
        ]  # fmt: skip
        for call in bad_calls:
            self.refused("POST", "events.insert", **call)
        self.assertEqual(
            INSERT_BODY_KEYS,
            {"id", "summary", "description", "start", "end", "reminders"},
        )

    def test_reads_take_no_body_and_ids_must_be_plain(self) -> None:
        self.refused("GET", "events.list", calendar_id="primary", body={"a": 1})
        for bad in ("", "../x", "a/b", "a b", "a?b", "x" * 300):
            self.refused("GET", "events.list", calendar_id=bad)
        for bad in ("", "../x", "a/b", None):
            self.refused("GET", "events.get", calendar_id="primary", event_id=bad)
        self.refused("GET", "calendarList.list", calendar_id="primary")
        self.refused("GET", "events.list", calendar_id="primary", event_id="e1")

    def test_insert_posts_json_with_the_bearer_token_and_is_not_retried(self) -> None:
        with FakeCalendar() as server:
            reply = calendar_request(
                "POST", "events.insert", "tok-1", calendar_id="primary",
                body=dict(GOOD_BODY), base_url=server.url + BASE,
            )  # fmt: skip
            self.assertEqual(reply["id"], "abc123")
            (request,) = server.requests
            self.assertEqual(
                (request.method, request.path),
                ("POST", BASE + "/calendars/primary/events"),
            )
            self.assertEqual(request.headers["authorization"], "Bearer tok-1")
            self.assertEqual(request.headers["content-type"], "application/json")
            self.assertEqual(request.json(), GOOD_BODY)
        with FakeCalendar(insert_status=503) as server:
            with self.assertRaises(CalendarError):
                calendar_request(
                    "POST", "events.insert", "tok", calendar_id="primary",
                    body=dict(GOOD_BODY), base_url=server.url + BASE,
                )  # fmt: skip
            self.assertEqual(
                len(server.requests), 1, "a retried insert could create the event twice"
            )

    def test_reads_retry_transient_errors_but_not_client_errors(self) -> None:
        with FakeCalendar(events_status=503) as server:
            with (
                self.assertLogs("iris_mail", "WARNING") as logged,
                self.assertRaises(CalendarError),
            ):
                calendar_request(
                    "GET",
                    "events.list",
                    "tok",
                    calendar_id="primary",
                    base_url=server.url + BASE,
                )
            self.assertEqual(len(server.requests), 3)
            self.assertEqual(len(logged.records), 2, "one warning per retry")
        with FakeCalendar(events_status=404) as server:
            with self.assertRaises(CalendarError) as ctx:
                calendar_request(
                    "GET",
                    "events.list",
                    "tok",
                    calendar_id="primary",
                    base_url=server.url + BASE,
                )
            self.assertEqual((len(server.requests), ctx.exception.status), (1, 404))

    def test_a_calendar_id_is_percent_encoded_in_the_path(self) -> None:
        with FakeCalendar() as server:
            calendar_request(
                "GET",
                "events.list",
                "tok",
                calendar_id="me@example.org",
                base_url=server.url + BASE,
            )
            self.assertEqual(
                server.requests[0].path, BASE + "/calendars/me%40example.org/events"
            )


class ClientTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(calendar_api, "_sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, server: FakeCalendar) -> CalendarClient:
        return CalendarClient(lambda: "tok", base_url=server.url + BASE)

    def test_calendar_list_denied_by_the_scope_falls_back_to_primary_only(self) -> None:
        with FakeCalendar(list_status=403) as server:
            self.assertEqual(
                self.client(server).calendars(), [{"id": "primary", "name": "primary"}]
            )

    def test_other_calendar_list_failures_are_not_swallowed(self) -> None:
        with (
            FakeCalendar(list_status=500) as server,
            self.assertLogs("iris_mail", "WARNING"),
            self.assertRaises(CalendarError),
        ):
            self.client(server).calendars()

    def test_calendar_list_keeps_selected_readable_calendars(self) -> None:
        listed = [
            {
                "id": "me@example.org",
                "summary": "Me",
                "selected": True,
                "accessRole": "owner",
            },
            {
                "id": "hidden",
                "summary": "Hidden",
                "selected": False,
                "accessRole": "owner",
            },
            {"id": "busy", "summary": "Busy only", "accessRole": "freeBusyReader"},
            {
                "id": "fam",
                "summary": "Family",
                "summaryOverride": "Home",
                "accessRole": "reader",
            },
        ]
        with FakeCalendar(calendars=listed) as server:
            self.assertEqual(
                self.client(server).calendars(),
                [{"id": "me@example.org", "name": "Me"}, {"id": "fam", "name": "Home"}],
            )

    def test_events_follow_pages_up_to_the_limit_and_ask_for_expanded_recurrences(
        self,
    ) -> None:
        items = [
            timed(
                f"e{i}",
                f"Event {i}",
                "2026-11-26T10:00:00+05:30",
                "2026-11-26T11:00:00+05:30",
            )
            for i in range(5)
        ]
        with FakeCalendar({"primary": items}) as server:
            got = self.client(server).events(
                "primary", "2026-11-26T00:00:00+05:30", "2026-11-27T00:00:00+05:30"
            )
            self.assertEqual([e["id"] for e in got], ["e0", "e1", "e2", "e3", "e4"])
            first = urllib.parse.parse_qs(server.requests[0].query)
            self.assertEqual(first["singleEvents"], ["true"])
            self.assertEqual(first["orderBy"], ["startTime"])
            self.assertEqual(first["timeMin"], ["2026-11-26T00:00:00+05:30"])
            self.assertNotIn("q", first)
        with FakeCalendar({"primary": items}) as server:
            got = self.client(server).events(
                "primary",
                "2026-11-26T00:00:00+05:30",
                "2026-11-27T00:00:00+05:30",
                limit=3,
                query="dentist",
            )
            self.assertEqual(len(got), 3)
            self.assertEqual(
                urllib.parse.parse_qs(server.requests[0].query)["q"], ["dentist"]
            )

    def test_insert_goes_to_the_primary_calendar(self) -> None:
        with FakeCalendar() as server:
            self.assertEqual(
                self.client(server).insert(dict(GOOD_BODY))["id"], "abc123"
            )
            self.assertEqual(server.inserted, [GOOD_BODY])

    def test_event_get_is_a_plain_get(self) -> None:
        with FakeCalendar() as server:
            with self.assertRaises(CalendarError):  # the fake has no such route: a 404
                self.client(server).event("primary", "e1")
            self.assertEqual(server.requests[0].method, "GET")
            self.assertEqual(
                server.requests[0].path, BASE + "/calendars/primary/events/e1"
            )
