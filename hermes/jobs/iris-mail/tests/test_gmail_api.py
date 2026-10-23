"""Gmail access is GET-only on five read endpoints; nothing else can be issued."""

from __future__ import annotations

import json
import urllib.parse
from unittest import mock

from iris_mail import gmail_api
from iris_mail.gmail_api import (
    ALLOWED_ENDPOINTS,
    ForbiddenGmailCall,
    GmailClient,
    GmailError,
    gmail_records,
    gmail_request,
)

from .helpers import FakeServer, IsolatedCase, Recorded, Reply, gmail_raw

READ_ENDPOINTS = {
    "users.messages.list",
    "users.messages.get",
    "users.threads.get",
    "users.labels.list",
    "users.getProfile",
}


class FakeGmail(FakeServer):
    """Serves a small mailbox under /gmail/v1."""

    def __init__(
        self,
        mailbox: dict[str, tuple[str, list[str], int]] | None = None,
        label_names: tuple[str, ...] = ("INBOX", "UNREAD"),
    ) -> None:
        self.mailbox = mailbox or {
            "m-invoice": ("invoice.eml", ["INBOX", "UNREAD"], 1791774300000),
            "m-personal": ("personal.eml", ["INBOX"], 1791781800000),
        }
        self.label_names = label_names
        super().__init__(self._route)

    def _route(self, req: Recorded) -> Reply:
        path = req.path.removeprefix("/gmail/v1")
        if path == "/users/me/profile":
            return Reply(
                200, {"emailAddress": "harshit@example.net", "messagesTotal": 2}
            )
        if path == "/users/me/labels":
            return Reply(
                200,
                {"labels": [{"id": n, "name": n} for n in self.label_names]},
            )
        if path == "/users/me/messages":
            return self._list(req)
        if path.startswith("/users/me/messages/"):
            return self._get(path.rsplit("/", 1)[1])
        return Reply(404, {"error": {"message": "not found"}})

    def _list(self, req: Recorded) -> Reply:
        ids = list(self.mailbox)
        params = urllib.parse.parse_qs(req.query)
        start = int(params.get("pageToken", ["0"])[0])
        size = int(params["maxResults"][0])
        page = ids[start : start + min(size, 1)]  # one per page to exercise paging
        body: dict[str, object] = {
            "messages": [{"id": i, "threadId": "t-" + i} for i in page]
        }
        if start + 1 < len(ids):
            body["nextPageToken"] = str(start + 1)
        return Reply(200, body)

    def _get(self, msg_id: str) -> Reply:
        if msg_id not in self.mailbox:
            return Reply(404, {"error": {"message": "Requested entity was not found."}})
        name, labels, internal = self.mailbox[msg_id]
        return Reply(
            200,
            {
                "id": msg_id,
                "threadId": "t-" + msg_id,
                "labelIds": labels,
                "snippet": "snippet for " + msg_id,
                "internalDate": str(internal),
                "raw": gmail_raw(name),
            },
        )


class AllowlistTests(IsolatedCase):
    def test_allowlist_is_exactly_the_five_read_endpoints(self) -> None:
        self.assertEqual(set(ALLOWED_ENDPOINTS), READ_ENDPOINTS)
        for template in ALLOWED_ENDPOINTS.values():
            self.assertTrue(template.startswith("/users/me/"), template)

    def test_anything_but_get_on_an_allowlisted_endpoint_raises(self) -> None:
        server = self.serve(FakeServer(lambda r: Reply(200, {})))
        for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "get", "GET "):
            with self.subTest(method=method), self.assertRaises(ForbiddenGmailCall):
                gmail_request(method, "users.labels.list", "tok", base_url=server.url)
        self.assertEqual(server.requests, [], "a forbidden call reached the network")

    def test_write_and_unknown_endpoints_raise_without_touching_the_network(
        self,
    ) -> None:
        forbidden = [
            "users.messages.send",
            "users.messages.trash",
            "users.messages.untrash",
            "users.messages.modify",
            "users.messages.batchModify",
            "users.messages.batchDelete",
            "users.messages.delete",
            "users.messages.insert",
            "users.messages.import",
            "users.drafts.create",
            "users.drafts.send",
            "users.labels.create",
            "users.labels.delete",
            "users.threads.modify",
            "users.threads.trash",
            "users.settings.filters.create",
            "users.messages.attachments.get",
            "users/me/messages",
            "/users/me/messages/abc/trash",
            "users.messages.list/../send",
            "",
        ]
        server = self.serve(FakeServer(lambda r: Reply(200, {})))
        for endpoint in forbidden:
            with (
                self.subTest(endpoint=endpoint),
                self.assertRaises(ForbiddenGmailCall),
            ):
                gmail_request(
                    "GET", endpoint, "tok", path_id="abc", base_url=server.url
                )
        self.assertEqual(server.requests, [], "a forbidden call reached the network")

    def test_path_ids_cannot_smuggle_a_different_resource(self) -> None:
        server = self.serve(FakeServer(lambda r: Reply(200, {})))
        for bad in ("abc/trash", "../labels", "abc?alt=media", "a b", "", "x" * 65):
            with self.subTest(path_id=bad), self.assertRaises(ForbiddenGmailCall):
                gmail_request(
                    "GET",
                    "users.messages.get",
                    "tok",
                    path_id=bad,
                    base_url=server.url,
                )
        with self.assertRaises(ForbiddenGmailCall):
            gmail_request("GET", "users.messages.get", "tok", base_url=server.url)
        with self.assertRaises(ForbiddenGmailCall):
            gmail_request(
                "GET",
                "users.labels.list",
                "tok",
                path_id="abc",
                base_url=server.url,
            )
        self.assertEqual(server.requests, [])

    def test_each_allowed_endpoint_issues_a_get_with_the_bearer_token(self) -> None:
        with FakeServer(lambda r: Reply(200, {"ok": True})) as server:
            for endpoint, template in ALLOWED_ENDPOINTS.items():
                path_id = "abc123" if "{id}" in template else None
                gmail_request(
                    "GET",
                    endpoint,
                    "tok-123",
                    path_id=path_id,
                    params={"q": "a b"},
                    base_url=server.url,
                )
            self.assertEqual(len(server.requests), len(READ_ENDPOINTS))
            for request in server.requests:
                self.assertEqual(request.method, "GET")
                self.assertEqual(request.headers["authorization"], "Bearer tok-123")
                self.assertEqual(request.query, "q=a+b")

    def test_retries_server_errors_but_not_client_errors(self) -> None:
        replies = iter(
            [
                Reply(503, {"error": {"message": "busy"}}),
                Reply(200, {"emailAddress": "x"}),
            ]
        )
        with (
            mock.patch.object(gmail_api, "_sleep"),
            FakeServer(lambda r: next(replies)) as server,
        ):
            self.assertEqual(
                gmail_request("GET", "users.getProfile", "tok", base_url=server.url),
                {"emailAddress": "x"},
            )
            self.assertEqual(len(server.requests), 2)
        with (
            mock.patch.object(gmail_api, "_sleep"),
            FakeServer(lambda r: Reply(403, {"error": {"message": "nope"}})) as server,
        ):
            with self.assertRaises(GmailError) as ctx:
                gmail_request("GET", "users.getProfile", "tok", base_url=server.url)
            self.assertEqual(ctx.exception.status, 403)
            self.assertEqual(len(server.requests), 1)

    def test_errors_never_echo_the_token(self) -> None:
        with (
            FakeServer(
                lambda r: Reply(401, {"error": {"message": "Invalid Credentials"}})
            ) as server,
            self.assertRaises(GmailError) as ctx,
        ):
            gmail_request(
                "GET", "users.getProfile", "secret-token-value", base_url=server.url
            )
        self.assertNotIn("secret-token-value", str(ctx.exception))


class ClientTests(IsolatedCase):
    def test_records_come_from_raw_messages_with_label_names_and_paging(self) -> None:
        with FakeGmail() as server:
            client = GmailClient(lambda: "tok", base_url=server.url + "/gmail/v1")
            records = list(gmail_records(client, "in:inbox", 5))
            self.assertEqual([r["id"] for r in records], ["m-invoice", "m-personal"])
            first = records[0]
            self.assertEqual(first["labels"], ["INBOX", "UNREAD"])
            self.assertEqual(first["subject"], "Your October electricity bill is ready")
            self.assertEqual(first["snippet"], "snippet for m-invoice")
            self.assertEqual(first["internal_date_ms"], 1791774300000)
            self.assertEqual(first["attachments"], ["bill-2026-10.pdf"])
            self.assertIn("Amount due: Rs 2,340.00", first["body"])
            self.assertFalse(first["is_newsletter"])
            json.dumps(first)  # JSON-serialisable
            self.assertTrue(all(r.method == "GET" for r in server.requests))

    def test_max_limits_the_number_of_messages(self) -> None:
        with FakeGmail() as server:
            client = GmailClient(lambda: "tok", base_url=server.url + "/gmail/v1")
            self.assertEqual(len(list(gmail_records(client, "in:inbox", 1))), 1)

    def test_profile_and_labels_use_read_endpoints(self) -> None:
        with FakeGmail() as server:
            client = GmailClient(lambda: "tok", base_url=server.url + "/gmail/v1")
            self.assertEqual(client.profile()["emailAddress"], "harshit@example.net")
            self.assertEqual(client.labels()["INBOX"], "INBOX")
