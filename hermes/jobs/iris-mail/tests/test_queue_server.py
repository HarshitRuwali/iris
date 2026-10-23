"""The pull server: auth on every request, loopback bind, ack semantics, token files."""

from __future__ import annotations

import base64
import http.client
import inspect
import itertools
import json
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from iris_mail import queue_server
from iris_mail.common import IrisMailError
from iris_mail.queue_server import (
    DRAIN_LIMIT_BYTES,
    MAX_ACK_IDS,
    MAX_BODY_BYTES,
    make_server,
    read_token,
    serve,
    show_token,
    token_path,
)
from iris_mail.state import append_queue, delivered_path, queue_path, read_queue

from .helpers import IsolatedCase

METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "FOO")
PATHS = ("/todos", "/todos/ack", "/nope", "/", "/todos/", "/todos/ack/extra")
UNAUTHORIZED_BODY = b'{"error": "unauthorized"}'
PUBLIC = {"id", "title", "notes", "due", "priority"}
INTERNAL_WORDS = ("attempts", "last_error", "created_at", "source_id")
NO_SUCH_ID = "0" * 32


@dataclass
class Resp:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


def read_response(conn: http.client.HTTPConnection) -> Resp:
    resp = conn.getresponse()
    headers = {k.lower(): v for k, v in resp.getheaders()}
    return Resp(resp.status, headers, resp.read())


def item(title: str, **extra: Any) -> dict[str, Any]:
    return {
        "title": title,
        "notes": f"notes for {title}",
        "due": "2026-10-20",
        "priority": "high",
        "source_id": f"gmail:{title}",
        **extra,
    }


class QueueCase(IsolatedCase):
    """A running server on a free loopback port and a freshly created token."""

    def setUp(self) -> None:
        super().setUp()
        self.token, _ = show_token()
        self.bearer = f"Bearer {self.token}"
        self.server = make_server(0)
        self.port = self.server.server_address[1]
        thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        thread.start()
        self.addCleanup(self.stop_server, thread)

    def stop_server(self, thread: threading.Thread) -> None:
        self.server.shutdown()
        self.server.server_close()
        thread.join(timeout=5)

    def new_conn(self) -> http.client.HTTPConnection:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        return conn

    def call(
        self,
        method: str,
        path: str,
        *,
        auth: str | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Resp:
        sent = dict(headers or {})
        if auth is not None:
            sent["Authorization"] = auth
        conn = self.new_conn()
        conn.request(method, path, body=body, headers=sent)
        return read_response(conn)

    def authed(self, method: str, path: str, body: bytes | None = None) -> Resp:
        return self.call(method, path, auth=self.bearer, body=body)

    def raw_exchange(self, payload: bytes) -> tuple[bytes, bytes]:
        """Send raw bytes, return the response head and body."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(payload)
            raw = b""
            while chunk := sock.recv(4096):
                raw += chunk
        head, _, body = raw.partition(b"\r\n\r\n")
        return head, body

    def get_todos(self) -> Resp:
        return self.authed("GET", "/todos")

    def ack(self, payload: Any) -> Resp:
        return self.authed("POST", "/todos/ack", json.dumps(payload).encode("utf-8"))

    def post_length(self, value: str | None) -> Resp:
        """POST /todos/ack with only the given Content-Length header and no body."""
        conn = self.new_conn()
        conn.putrequest("POST", "/todos/ack", skip_accept_encoding=True)
        conn.putheader("Authorization", self.bearer)
        if value is not None:
            conn.putheader("Content-Length", value)
        conn.endheaders()
        return read_response(conn)

    def seed(self, count: int = 3, prefix: str = "task") -> list[str]:
        append_queue([item(f"{prefix} {n}") for n in range(count)])
        return [entry["id"] for entry in read_queue()][-count:]

    def pending_ids(self) -> list[str]:
        return [entry["id"] for entry in self.get_todos().json()["items"]]

    def snapshot(self) -> tuple[bytes | None, bytes | None]:
        """Raw bytes of the queue and delivered files, None where absent."""
        return tuple(
            p.read_bytes() if p.exists() else None
            for p in (queue_path(), delivered_path())
        )

    def delivered(self) -> list[dict[str, Any]]:
        if not delivered_path().exists():
            return []
        lines = delivered_path().read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]


def unauthorized_signature(resp: Resp, method: str) -> tuple[Any, ...]:
    """Everything a caller could use to tell two 401s apart (HEAD has no body)."""
    body = resp.body
    if method == "HEAD":
        assert body == b"", "HEAD must not carry a body"
        body = UNAUTHORIZED_BODY
    return (
        resp.status,
        resp.headers.get("www-authenticate"),
        resp.headers.get("content-type"),
        resp.headers.get("cache-control"),
        resp.headers.get("content-length"),
        body,
    )


class AuthTests(QueueCase):
    def bad_credentials(self) -> dict[str, str | None]:
        basic = base64.b64encode(f"iris:{self.token}".encode()).decode()
        return {
            "no header": None,
            "wrong token": "Bearer " + "x" * len(self.token),
            "basic scheme with the real token": f"Basic {basic}",
            "empty bearer": "Bearer ",
            "bare scheme": "Bearer",
            "token without scheme": self.token,
            "other scheme": f"Token {self.token}",
            "truncated token": f"Bearer {self.token[:-1]}",
            "token with a suffix": f"Bearer {self.token}x",
            "token with a prefix": f"Bearer x{self.token}",
        }

    def test_bad_credentials_are_401_and_identical_on_every_path_and_method(
        self,
    ) -> None:
        expected = (
            401,
            "Bearer",
            "application/json; charset=utf-8",
            "no-store",
            str(len(UNAUTHORIZED_BODY)),
            UNAUTHORIZED_BODY,
        )
        combos = itertools.product(self.bad_credentials().items(), PATHS, METHODS)
        for (name, auth), path, method in combos:
            with self.subTest(credentials=name, path=path, method=method):
                resp = self.call(method, path, auth=auth)
                self.assertEqual(unauthorized_signature(resp, method), expected)

    def test_token_in_the_query_string_is_not_a_credential(self) -> None:
        for path, method in itertools.product(PATHS, METHODS):
            with self.subTest(path=path, method=method):
                resp = self.call(method, f"{path}?token={self.token}")
                self.assertEqual(resp.status, 401)

    def test_query_string_does_not_stop_a_valid_header_working(self) -> None:
        resp = self.call("GET", "/todos?token=nope", auth=self.bearer)
        self.assertEqual(resp.status, 200)

    def test_scheme_is_case_insensitive(self) -> None:
        for scheme in ("Bearer", "bearer", "BEARER", "bEaReR"):
            with self.subTest(scheme=scheme):
                resp = self.call("GET", "/todos", auth=f"{scheme} {self.token}")
                self.assertEqual(resp.status, 200)

    def test_unauthenticated_post_changes_nothing(self) -> None:
        ids = self.seed(2)
        before = self.snapshot()
        body = json.dumps({"ids": ids}).encode()
        resp = self.call("POST", "/todos/ack", body=body)
        self.assertEqual(resp.status, 401)
        self.assertEqual(self.snapshot(), before)

    def test_big_unauthenticated_bodies_still_get_the_401(self) -> None:
        for _ in range(10):
            resp = self.call(
                "POST", "/todos/ack", body=b"x" * (DRAIN_LIMIT_BYTES - 1000)
            )
            self.assertEqual(resp.status, 401)

    def test_responses_do_not_advertise_python(self) -> None:
        resp = self.call("GET", "/todos")
        self.assertEqual(resp.headers["server"].strip(), "iris-mail")
        self.assertNotIn("python", json.dumps(resp.headers).lower())

    def test_unknown_method_without_credentials_is_401_not_501(self) -> None:
        self.assertEqual(self.call("BREW", "/todos").status, 401)

    def test_expected_token_is_reread_on_every_request(self) -> None:
        self.assertEqual(self.get_todos().status, 200)
        new, _ = show_token(rotate=True)
        self.assertEqual(self.get_todos().status, 401)
        self.assertEqual(self.call("GET", "/todos", auth=f"Bearer {new}").status, 200)

    def test_missing_token_file_means_401_and_an_error_log(self) -> None:
        token_path().unlink()
        with self.assertLogs("iris_mail", level="ERROR") as logs:
            resp = self.get_todos()
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.body, UNAUTHORIZED_BODY)
        self.assertIn("no queue token yet", "\n".join(logs.output))

    def test_unreadable_token_file_means_401_and_an_error_log(self) -> None:
        token_path().unlink()
        token_path().mkdir()
        with self.assertLogs("iris_mail", level="ERROR") as logs:
            resp = self.get_todos()
        self.assertEqual(resp.status, 401)
        self.assertIn("cannot read the queue token", "\n".join(logs.output))


class RoutingTests(QueueCase):
    def test_wrong_method_on_a_known_path_is_405_with_allow(self) -> None:
        wrong = {
            "/todos": ("GET", ("POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")),
            "/todos/ack": (
                "POST",
                ("GET", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"),
            ),
        }
        cases = [(p, allow, m) for p, (allow, ms) in wrong.items() for m in ms]
        for path, allow, method in cases:
            with self.subTest(path=path, method=method):
                resp = self.authed(method, path)
                self.assertEqual(resp.status, 405)
                self.assertEqual(resp.headers["allow"], allow)

    def test_unknown_path_is_404_for_every_method(self) -> None:
        paths = ("/nope", "/", "/todos/", "/todos/ack/extra", "/TODOS")
        for path, method in itertools.product(paths, METHODS):
            with self.subTest(path=path, method=method):
                self.assertEqual(self.authed(method, path).status, 404)

    def test_every_response_is_json_with_correct_length_and_no_store(self) -> None:
        responses = [
            self.get_todos(),
            self.ack([]),
            self.authed("DELETE", "/todos"),
            self.authed("GET", "/nope"),
            self.authed("POST", "/todos/ack", b"not json"),
            self.call("GET", "/todos"),
        ]
        for resp in responses:
            with self.subTest(status=resp.status):
                self.assertEqual(
                    resp.headers["content-type"], "application/json; charset=utf-8"
                )
                self.assertEqual(resp.headers["cache-control"], "no-store")
                self.assertEqual(int(resp.headers["content-length"]), len(resp.body))
                self.assertIsInstance(resp.json(), dict)

    def test_head_gets_headers_and_no_body(self) -> None:
        resp = self.authed("HEAD", "/todos")
        self.assertEqual(resp.status, 405)
        self.assertEqual(resp.body, b"")
        self.assertGreater(int(resp.headers["content-length"]), 0)

    def test_handler_settings(self) -> None:
        handler = self.server.RequestHandlerClass
        self.assertEqual(handler.timeout, 15)
        self.assertEqual(handler.server_version, "iris-mail")
        self.assertEqual(handler.sys_version, "")
        self.assertEqual(handler.protocol_version, "HTTP/1.0")

    def test_garbage_request_line_gets_a_json_400_without_credentials(self) -> None:
        # Python before 3.14 answers a one-word request line HTTP/0.9 style (no
        # status line), so only check the JSON body and, when present, the status.
        head, body = self.raw_exchange(b"GARBAGE\r\n\r\n")
        raw = head + b"\r\n\r\n" + body
        self.assertIn(b'{"error": "bad request"}', raw)
        self.assertNotIn(b"<html", raw.lower())
        if raw.startswith(b"HTTP/"):
            self.assertTrue(raw.startswith(b"HTTP/1.0 400"), raw[:40])

    def test_control_characters_in_the_path_are_still_authenticated(self) -> None:
        head, body = self.raw_exchange(b"GET /a\x1b[31m HTTP/1.1\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.0 401"), head[:40])
        self.assertEqual(body, UNAUTHORIZED_BODY)

    def test_control_characters_in_the_method_never_reach_the_log(self) -> None:
        with self.assertLogs("iris_mail", level="DEBUG") as logs:
            head, _ = self.raw_exchange(b"G\x1b[31mET /todos HTTP/1.1\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.0 401"), head[:40])
        logged = "\n".join(logs.output)
        self.assertNotIn("\x1b", logged)
        self.assertIn("queue-server G?[31mET /todos -> 401", logged)

    def test_unexpected_failure_is_a_generic_500_and_the_server_lives_on(self) -> None:
        boom = RuntimeError("boom-secret-detail")
        with (
            mock.patch.object(queue_server, "pending_items", side_effect=boom),
            self.assertLogs("iris_mail", level="ERROR") as logs,
        ):
            resp = self.get_todos()
        self.assertEqual(resp.status, 500)
        self.assertEqual(resp.json(), {"error": "internal error"})
        self.assertNotIn(b"boom", resp.body)
        logged = "\n".join(logs.output)
        self.assertIn("unhandled RuntimeError", logged)
        self.assertNotIn(
            "boom-secret-detail", logged, "only the exception type is logged"
        )
        self.assertEqual(self.get_todos().status, 200)


class BindTests(QueueCase):
    def test_server_is_bound_to_loopback_only(self) -> None:
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(self.server.socket.getsockname()[0], "127.0.0.1")

    def test_there_is_no_host_parameter_anywhere(self) -> None:
        self.assertEqual(list(inspect.signature(make_server).parameters), ["port"])
        self.assertEqual(list(inspect.signature(serve).parameters), ["port"])

    def test_non_loopback_address_of_this_machine_is_refused(self) -> None:
        address = non_loopback_ipv4()
        if address is None:
            self.skipTest("this machine has no non-loopback IPv4 address")
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection((address, self.port), timeout=3).close()

    def test_wildcard_and_loopback_mapped_hosts_are_not_in_use(self) -> None:
        self.assertNotIn(self.server.server_address[0], ("", "0.0.0.0", "::"))

    def test_port_in_use_is_a_friendly_error(self) -> None:
        with self.assertRaises(IrisMailError) as ctx:
            make_server(self.port)
        self.assertIn("cannot listen on 127.0.0.1", str(ctx.exception))


def udp_probe_address() -> str | None:
    """The local address the kernel would use to reach a routable host, if any."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        reachable = probe.connect_ex(("192.0.2.1", 9)) == 0
        return probe.getsockname()[0] if reachable else None


def hostname_address() -> str | None:
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return None


def non_loopback_ipv4() -> str | None:
    """An IPv4 address of this machine that is not 127.x, or None."""
    for address in (udp_probe_address(), hostname_address()):
        if address and not address.startswith(("127.", "0.")):
            return address
    return None


class TodosTests(QueueCase):
    def test_empty_queue(self) -> None:
        self.assertEqual(self.get_todos().json(), {"items": [], "count": 0})

    def test_exactly_the_pending_items_oldest_first_with_public_fields(self) -> None:
        ids = self.seed(3)
        resp = self.get_todos()
        data = resp.json()
        self.assertEqual(set(data), {"items", "count"})
        self.assertEqual(data["count"], 3)
        self.assertEqual([i["id"] for i in data["items"]], ids)
        self.assertEqual(
            [i["title"] for i in data["items"]], [f"task {n}" for n in range(3)]
        )
        for entry in data["items"]:
            self.assertEqual(set(entry), PUBLIC)
        self.assertEqual(data["items"][0]["notes"], "notes for task 0")
        self.assertEqual(data["items"][0]["due"], "2026-10-20")
        self.assertEqual(data["items"][0]["priority"], "high")

    def test_internal_queue_fields_do_not_leak(self) -> None:
        append_queue([item("leaky", reason="private-reason")])
        queue_entry = read_queue()[0]
        self.assertTrue({"attempts", "last_error", "created_at"} <= set(queue_entry))
        text = self.get_todos().body.decode()
        for word in (*INTERNAL_WORDS, "private-reason", "gmail:leaky"):
            self.assertNotIn(word, text)

    def test_at_most_one_hundred_items(self) -> None:
        ids = self.seed(105)
        data = self.get_todos().json()
        self.assertEqual(data["count"], 100)
        self.assertEqual([i["id"] for i in data["items"]], ids[:100])

    def test_weird_titles_round_trip_as_valid_json(self) -> None:
        title = 'She said "hi" \\ back\nline two\ttab \x00 \x1f \ud800 caf\u00e9 \u65e5\u672c \U0001f642'
        notes = 'multi\r\nline </script> {"a": [1, 2]}'
        append_queue([item(title, notes=notes)])
        resp = self.get_todos()
        raw = resp.body.decode("utf-8")
        self.assertEqual(json.loads(raw)["items"][0]["title"], title)
        self.assertEqual(json.loads(raw)["items"][0]["notes"], notes)
        self.assertNotIn("\n", raw)

    def test_null_due_stays_null(self) -> None:
        append_queue([item("no due", due=None)])
        self.assertIsNone(self.get_todos().json()["items"][0]["due"])


class AckTests(QueueCase):
    def test_ack_a_subset_moves_it_to_delivered(self) -> None:
        a, b, c = self.seed(3)
        resp = self.ack([a, c])
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            resp.json(), {"acked": [a, c], "already_acked": [], "unknown": []}
        )
        self.assertEqual(self.pending_ids(), [b])
        rows = self.delivered()
        self.assertEqual([r["id"] for r in rows], [a, c])
        for row in rows:
            self.assertEqual(row["delivered_via"], "shortcut")
            self.assertRegex(row["delivered_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual([r["id"] for r in read_queue()], [b])

    def test_object_body_with_ids_key_works_and_extra_keys_are_ignored(self) -> None:
        a, b = self.seed(2)
        resp = self.ack({"ids": [a], "client": "shortcut 1.2"})
        self.assertEqual(resp.json()["acked"], [a])
        self.assertEqual(self.pending_ids(), [b])

    def test_repeating_an_ack_is_idempotent(self) -> None:
        a, b = self.seed(2)
        self.ack([a])
        before = self.snapshot()
        resp = self.ack([a])
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            resp.json(), {"acked": [], "already_acked": [a], "unknown": []}
        )
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.pending_ids(), [b])
        self.assertEqual([r["id"] for r in self.delivered()], [a])

    def test_unknown_ids_are_reported_and_change_nothing(self) -> None:
        a, b = self.seed(2)
        before = self.snapshot()
        resp = self.ack([NO_SUCH_ID])
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            resp.json(), {"acked": [], "already_acked": [], "unknown": [NO_SUCH_ID]}
        )
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.pending_ids(), [a, b])

    def test_mixed_request_sorts_each_id_into_its_bucket(self) -> None:
        a, b, c = self.seed(3)
        self.ack([a])
        resp = self.ack([a, b, NO_SUCH_ID])
        self.assertEqual(
            resp.json(), {"acked": [b], "already_acked": [a], "unknown": [NO_SUCH_ID]}
        )
        self.assertEqual(self.pending_ids(), [c])

    def test_duplicate_ids_in_one_request_ack_once(self) -> None:
        a, b = self.seed(2)
        resp = self.ack([a, a])
        self.assertEqual(resp.json()["acked"], [a])
        self.assertEqual([r["id"] for r in self.delivered()], [a])
        self.assertEqual(self.pending_ids(), [b])

    def test_empty_list_is_a_successful_no_op(self) -> None:
        self.seed(2)
        before = self.snapshot()
        resp = self.ack([])
        self.assertEqual(resp.json(), {"acked": [], "already_acked": [], "unknown": []})
        self.assertEqual(self.snapshot(), before)

    def test_exactly_the_maximum_number_of_ids_is_accepted(self) -> None:
        ids = [f"{n:032x}" for n in range(MAX_ACK_IDS)]
        resp = self.ack(ids)
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(resp.json()["unknown"]), MAX_ACK_IDS)

    def test_a_body_of_exactly_the_size_limit_is_accepted(self) -> None:
        prefix = b'{"ids": [], "pad": "'
        suffix = b'"}'
        body = prefix + b"x" * (MAX_BODY_BYTES - len(prefix) - len(suffix)) + suffix
        self.assertEqual(len(body), MAX_BODY_BYTES)
        resp = self.authed("POST", "/todos/ack", body)
        self.assertEqual(resp.status, 200)

    def test_content_type_header_is_not_required(self) -> None:
        (a,) = self.seed(1)
        body = json.dumps([a]).encode()
        resp = self.call("POST", "/todos/ack", auth=self.bearer, body=body)
        self.assertEqual(resp.json()["acked"], [a])


class BadBodyTests(QueueCase):
    def bad_bodies(self, good_id: str) -> list[tuple[str, bytes, str]]:
        pad = "a" * 32
        too_many = json.dumps([f"{n:032x}" for n in range(MAX_ACK_IDS + 1)])
        return [
            ("invalid json", b"{not json", "invalid json"),
            ("empty body", b"", "invalid json"),
            ("truncated json", b'{"ids": [', "invalid json"),
            ("invalid utf-8", b"\xff\xfe\x00\x80", "invalid json"),
            ("deeply nested", b"[" * 40000, "invalid json"),
            (
                "object without ids",
                b'{"foo": ["' + pad.encode() + b'"]}',
                "expected a list of ids",
            ),
            ("ids is a string", b'{"ids": "abc"}', "expected a list of ids"),
            ("ids is null", b'{"ids": null}', "expected a list of ids"),
            ("scalar number", b"5", "expected a list of ids"),
            ("scalar string", b'"abc"', "expected a list of ids"),
            ("null", b"null", "expected a list of ids"),
            ("non-string ids", b"[1, 2]", "invalid id"),
            ("null id", b"[null]", "invalid id"),
            ("nested list id", b'[["' + pad.encode() + b'"]]', "invalid id"),
            ("uppercase hex", json.dumps(["A" * 32]).encode(), "invalid id"),
            ("31 chars", json.dumps(["a" * 31]).encode(), "invalid id"),
            ("33 chars", json.dumps(["a" * 33]).encode(), "invalid id"),
            ("non hex", json.dumps(["g" * 32]).encode(), "invalid id"),
            ("trailing newline", json.dumps(["a" * 32 + "\n"]).encode(), "invalid id"),
            ("echo marker", json.dumps(["MARKER-do-not-echo"]).encode(), "invalid id"),
            ("one bad among good", json.dumps([good_id, "bad"]).encode(), "invalid id"),
            ("too many ids", too_many.encode(), "too many ids"),
        ]

    def test_bad_bodies_are_400_with_a_fixed_message_and_change_nothing(self) -> None:
        good_id, _ = self.seed(2)
        before = self.snapshot()
        for name, body, message in self.bad_bodies(good_id):
            with self.subTest(case=name):
                resp = self.authed("POST", "/todos/ack", body)
                self.assertEqual(resp.status, 400)
                self.assertEqual(resp.json(), {"error": message})
                self.assertNotIn(b"MARKER", resp.body)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.pending_ids()), 2)

    def test_missing_content_length_is_400_length_required(self) -> None:
        before = self.snapshot()
        resp = self.post_length(None)
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json(), {"error": "length required"})
        self.assertEqual(self.snapshot(), before)

    def test_malformed_content_length_is_400(self) -> None:
        for value in ("abc", "-5", "1e3", "", "  ", "0x10", "9" * 40, "1 2"):
            with self.subTest(value=value):
                resp = self.post_length(value)
                self.assertEqual(resp.status, 400)
                self.assertEqual(resp.json(), {"error": "invalid content length"})

    def test_oversized_body_is_413_and_queue_untouched(self) -> None:
        ids = self.seed(2)
        before = self.snapshot()
        body = json.dumps({"ids": ids, "pad": "x" * MAX_BODY_BYTES}).encode()
        self.assertGreater(len(body), MAX_BODY_BYTES)
        resp = self.authed("POST", "/todos/ack", body)
        self.assertEqual(resp.status, 413)
        self.assertEqual(resp.json(), {"error": "body too large"})
        self.assertEqual(self.snapshot(), before)

    def test_one_byte_over_the_limit_is_413(self) -> None:
        body = b" " * (MAX_BODY_BYTES + 1)
        self.assertEqual(self.authed("POST", "/todos/ack", body).status, 413)

    def test_oversized_declared_length_is_rejected_without_reading_the_body(
        self,
    ) -> None:
        resp = self.post_length(str(10_000_000))
        self.assertEqual(resp.status, 413)

    def test_oversized_bodies_get_their_413_reliably(self) -> None:
        for _ in range(10):
            resp = self.authed("POST", "/todos/ack", b"x" * (DRAIN_LIMIT_BYTES - 1000))
            self.assertEqual(resp.status, 413)

    def read_one_response(self, sock: socket.socket) -> bytes:
        """Read exactly one response (head plus Content-Length bytes), keep the socket."""
        raw = b""
        while b"\r\n\r\n" not in raw:
            raw += sock.recv(4096)
        head, _, body = raw.partition(b"\r\n\r\n")
        match = re.search(rb"(?i)content-length: (\d+)", head)
        wanted = int(match.group(1)) if match else 0
        while len(body) < wanted:
            body += sock.recv(4096)
        return head + b"\r\n\r\n" + body

    def test_client_still_uploading_when_the_413_goes_out_is_not_reset(self) -> None:
        total = DRAIN_LIMIT_BYTES - 1000
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(sock.close)
        head = (
            f"POST /todos/ack HTTP/1.1\r\nAuthorization: {self.bearer}\r\n"
            f"Content-Length: {total}\r\n\r\n"
        )
        sock.sendall(head.encode() + b"x" * 10_000)
        self.assertIn(b" 413", self.read_one_response(sock).split(b"\r\n")[0])
        time.sleep(0.2)
        for _ in range(8):
            sock.sendall(b"x" * ((total - 10_000) // 8))
            time.sleep(0.02)
        sock.sendall(b"x" * ((total - 10_000) % 8))
        sock.shutdown(socket.SHUT_WR)
        self.assertEqual(sock.recv(4096), b"")

    def test_body_on_a_405_route_is_drained_and_answered(self) -> None:
        for _ in range(5):
            resp = self.authed("POST", "/todos", b"x" * (DRAIN_LIMIT_BYTES - 1000))
            self.assertEqual(resp.status, 405)

    def test_short_body_is_400(self) -> None:
        conn = self.new_conn()
        conn.putrequest("POST", "/todos/ack", skip_accept_encoding=True)
        conn.putheader("Authorization", self.bearer)
        conn.putheader("Content-Length", "50")
        conn.endheaders(b"[]")
        conn.sock.shutdown(socket.SHUT_WR)
        resp = read_response(conn)
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json(), {"error": "incomplete body"})


class StalledClientTests(QueueCase):
    def short_timeout(self):
        return mock.patch.object(self.server.RequestHandlerClass, "timeout", 0.3)

    def test_silent_client_is_dropped_after_the_socket_timeout(self) -> None:
        with self.short_timeout():
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(sock.close)
            sock.sendall(b"GET /todos HTTP/1.1\r\nHost: x\r\n")
            self.assertEqual(sock.recv(4096), b"")

    def test_client_that_stops_mid_body_gets_408_and_changes_nothing(self) -> None:
        (a,) = self.seed(1)
        before = self.snapshot()
        with (
            self.short_timeout(),
            self.assertLogs("iris_mail", level="WARNING") as logs,
        ):
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(sock.close)
            head = f"POST /todos/ack HTTP/1.1\r\nAuthorization: {self.bearer}\r\n"
            sock.sendall(f'{head}Content-Length: 80\r\n\r\n["{a[:5]}'.encode())
            raw = b""
            while chunk := sock.recv(4096):
                raw += chunk
        self.assertTrue(raw.startswith(b"HTTP/1.0 408"), raw[:40])
        self.assertIn("reading the body failed: TimeoutError", "\n".join(logs.output))
        self.assertEqual(self.snapshot(), before)


class TokenTests(IsolatedCase):
    def test_show_token_creates_a_private_token_file(self) -> None:
        fresh = self.tmp / "nested" / "cfg"
        with mock.patch.dict(os.environ, {"IRIS_MAIL_CONFIG_DIR": str(fresh)}):
            token, created = show_token()
            self.assertTrue(created)
            self.assertEqual(self.mode(token_path()), 0o600)
            self.assertEqual(self.mode(fresh), 0o700)
            self.assertEqual(token_path().read_text(encoding="utf-8"), token + "\n")
            self.assertEqual(os.listdir(fresh), ["queue_token"])
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43,}$")

    def test_second_call_returns_the_same_token_and_created_false(self) -> None:
        first, created_first = show_token()
        second, created_second = show_token()
        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(first, second)

    def test_rotate_replaces_the_token(self) -> None:
        first, _ = show_token()
        second, created = show_token(rotate=True)
        self.assertTrue(created)
        self.assertNotEqual(first, second)
        self.assertEqual(read_token(), second)
        self.assertEqual(self.mode(token_path()), 0o600)

    def test_read_token_strips_and_returns_the_stored_token(self) -> None:
        token, _ = show_token()
        self.assertEqual(read_token(), token)

    def test_read_token_without_a_token_names_the_command_to_run(self) -> None:
        with self.assertRaises(IrisMailError) as ctx:
            read_token()
        self.assertEqual(
            str(ctx.exception),
            "no queue token yet: run `iris-mail queue token-show` first",
        )

    def test_empty_token_file_counts_as_missing(self) -> None:
        self.write_config_file("queue_token", "  \n")
        with self.assertRaises(IrisMailError):
            read_token()
        token, created = show_token()
        self.assertTrue(created)
        self.assertEqual(read_token(), token)

    def test_loose_permissions_are_tightened_with_a_content_free_warning(self) -> None:
        token, _ = show_token()
        token_path().chmod(0o644)
        with self.assertLogs("iris_mail", level="WARNING") as logs:
            self.assertEqual(read_token(), token)
        self.assertEqual(self.mode(token_path()), 0o600)
        self.assertNotIn(token, "\n".join(logs.output))
        token_path().chmod(0o664)
        with self.assertLogs("iris_mail", level="WARNING"):
            show_token()
        self.assertEqual(self.mode(token_path()), 0o600)

    def test_serve_without_a_token_fails_before_binding(self) -> None:
        with (
            mock.patch.object(queue_server, "make_server") as made,
            self.assertRaises(IrisMailError) as ctx,
        ):
            serve(0)
        self.assertIn("no queue token yet", str(ctx.exception))
        made.assert_not_called()

    def test_serve_logs_the_address_and_closes_on_interrupt(self) -> None:
        show_token()
        fake = mock.Mock()
        fake.server_address = ("127.0.0.1", 4242)
        fake.serve_forever.side_effect = KeyboardInterrupt
        with (
            mock.patch.object(queue_server, "make_server", return_value=fake) as made,
            self.assertLogs("iris_mail", level="INFO") as logs,
        ):
            serve(4242)
        made.assert_called_once_with(4242)
        self.assertIn("INFO:iris_mail:listening on 127.0.0.1:4242", logs.output)
        fake.server_close.assert_called_once_with()

    def test_serve_closes_the_server_when_serving_fails(self) -> None:
        show_token()
        fake = mock.Mock()
        fake.server_address = ("127.0.0.1", 4242)
        fake.serve_forever.side_effect = RuntimeError("socket gone")
        with (
            mock.patch.object(queue_server, "make_server", return_value=fake),
            self.assertRaises(RuntimeError),
        ):
            serve(4242)
        fake.server_close.assert_called_once_with()


class RotationTests(QueueCase):
    def test_rotation_takes_effect_on_the_running_server(self) -> None:
        old = self.bearer
        self.assertEqual(self.call("GET", "/todos", auth=old).status, 200)
        new, created = show_token(rotate=True)
        self.assertTrue(created)
        self.assertEqual(self.call("GET", "/todos", auth=old).status, 401)
        self.assertEqual(self.call("POST", "/todos/ack", auth=old).status, 401)
        self.assertEqual(self.call("GET", "/todos", auth=f"Bearer {new}").status, 200)


class LoggingTests(QueueCase):
    def test_token_headers_bodies_and_queries_never_reach_the_log(self) -> None:
        wrong = "WRONGTOKEN-" + "z" * 30
        (a,) = self.seed(1, prefix="secret-title")
        with self.assertLogs("iris_mail", level="DEBUG") as logs:
            self.get_todos()
            self.call("GET", "/todos", auth=f"Bearer {wrong}")
            self.call("GET", f"/todos?token={self.token}&x=1")
            self.call("GET", f"/{self.token}", auth=self.bearer)
            self.raw_exchange(
                f"GET /nope\x1b[31m HTTP/1.1\r\nAuthorization: {self.bearer}\r\n\r\n".encode()
            )
            self.ack({"ids": [a], "note": "BODY-MARKER"})
            self.authed("POST", "/todos/ack", b"BODY-MARKER not json")
            self.post_length("abc")
            show_token(rotate=True)
        text = "\n".join(logs.output)
        for secret in (self.token, wrong, a, "secret-title", "BODY-MARKER"):
            self.assertNotIn(secret, text)
        for forbidden in ("token=", "x=1", "Authorization", "Bearer", "\x1b"):
            self.assertNotIn(forbidden, text)
        self.assertNotIn(read_token(), text)

    def test_one_info_line_per_request_with_method_path_and_status(self) -> None:
        (a,) = self.seed(1)
        with self.assertLogs("iris_mail", level="DEBUG") as logs:
            self.get_todos()
            self.call("GET", "/todos?token=abc")
            self.ack([a])
            self.authed("POST", "/todos", b"")
            self.authed("GET", "/nope")
        lines = [o for o in logs.output if "queue-server" in o and "->" in o]
        self.assertEqual(
            lines,
            [
                "INFO:iris_mail:queue-server GET /todos -> 200",
                "INFO:iris_mail:queue-server GET /todos -> 401",
                "INFO:iris_mail:queue-server POST /todos/ack -> 200",
                "INFO:iris_mail:queue-server POST /todos -> 405",
                "INFO:iris_mail:queue-server GET /nope -> 404",
            ],
        )

    def test_request_lines_have_the_documented_shape(self) -> None:
        with self.assertLogs("iris_mail", level="INFO") as logs:
            self.get_todos()
        self.assertTrue(
            all(
                re.fullmatch(r"INFO:iris_mail:queue-server [A-Z]+ \S+ -> \d{3}", o)
                for o in logs.output
            ),
            logs.output,
        )

    def test_long_paths_are_truncated_in_the_log(self) -> None:
        with self.assertLogs("iris_mail", level="INFO") as logs:
            self.call("GET", "/" + "a/" * 3000, auth=self.bearer)
        self.assertLess(max(len(o) for o in logs.output), 300)


class SourceTests(IsolatedCase):
    def test_module_is_stdlib_only_and_never_names_a_wildcard_host(self) -> None:
        source = Path(queue_server.__file__).read_text(encoding="utf-8")
        modules = set(re.findall(r"^(?:from|import) ([\w.]+)", source, re.MULTILINE))
        allowed = {
            "__future__",
            "hmac",
            "json",
            "logging",
            "re",
            "secrets",
            "sys",
            "http.server",
            "pathlib",
            "typing",
        }
        relative = {m for m in modules if m.startswith(".")}
        self.assertEqual(modules - allowed - relative, set())
        self.assertNotIn("0.0.0.0", source)
