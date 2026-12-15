"""Proton path: read-only by construction (EXAMINE, BODY.PEEK) and pinned to Bridge's certificate."""

from __future__ import annotations

import hashlib
import io
import json
import ssl
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from typing import Any

from iris_mail import cli
from iris_mail.common import IrisMailError
from iris_mail.proton import (
    CertPinError,
    ForbiddenIMAPCommand,
    ProtonConfig,
    ReadOnlyIMAP4,
    ReadOnlyMailbox,
    connect_proton,
    format_fingerprint,
    imap_date,
    load_pin,
    open_mailbox,
    parse_fetch,
    parse_internal_date,
    pin_certificate,
    pinned_context,
    proton_records,
    validate_fetch_spec,
)

from .helpers import IsolatedCase, have_openssl
from .imap_server import FakeIMAPServer, make_cert

FORBIDDEN_NAMES = [
    "store", "copy", "move", "expunge", "append", "delete", "create", "rename", "uid", "select",
    "fetch", "search", "xatom", "_command", "send", "setflags", "subscribe", "setacl", "noop", "close",
]  # fmt: skip


class FakeImap:
    """Stands in for imaplib.IMAP4 and records every call made on it."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"3"]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        self.calls.append(("uid", command, *args))
        if command == "SEARCH":
            return "OK", [b"1 2 3"]
        meta = b'1 (UID 2 INTERNALDATE "12-Oct-2026 02:30:00 +0000" BODY[] {5}'
        return "OK", [(meta, b"hello"), b")"]

    def list(self) -> tuple[str, list[bytes]]:
        self.calls.append(("list",))
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"']

    def logout(self) -> tuple[str, list[bytes]]:
        self.calls.append(("logout",))
        return "BYE", [b"bye"]

    def _record(self, name: str) -> Any:
        def method(*args: Any, **kwargs: Any) -> tuple[str, list[bytes]]:
            self.calls.append((name, *args))
            return "OK", [b""]

        return method

    def __getattr__(self, name: str) -> Any:
        if name in FORBIDDEN_NAMES:
            return self._record(name)
        raise AttributeError(name)


class ReadOnlyMailboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeImap()
        self.mailbox = ReadOnlyMailbox(self.fake)

    def test_select_is_always_examine(self) -> None:
        self.assertEqual(self.mailbox.select_readonly("INBOX"), 3)
        self.assertEqual(self.fake.calls, [("select", '"INBOX"', True)])

    def test_odd_mailbox_names_are_refused(self) -> None:
        for name in ('INBOX"', "IN\nBOX", "a\\b", ""):
            with self.subTest(name=name), self.assertRaises(ForbiddenIMAPCommand):
                self.mailbox.select_readonly(name)
        self.assertEqual(self.fake.calls, [])

    def test_fetch_requires_peek(self) -> None:
        allowed = [
            "(BODY.PEEK[])",
            "(UID BODY.PEEK[])",
            "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (LIST-ID LIST-UNSUBSCRIBE PRECEDENCE)])",
            "(UID INTERNALDATE FLAGS RFC822.SIZE)",
            "(BODY.PEEK[HEADER])",
        ]
        for spec in allowed:
            with self.subTest(spec=spec):
                self.assertEqual(validate_fetch_spec(spec), spec)
                self.mailbox.fetch_peek("2", spec)
        self.assertEqual(len(self.fake.calls), len(allowed))

    def test_fetch_that_would_set_seen_is_refused(self) -> None:
        bad = [
            "(BODY[])",
            "(UID BODY[])",
            "(RFC822)",
            "(RFC822.TEXT)",
            "(BODY[HEADER])",
            "(BODY.PEEK[]) (BODY[])",
            "BODY.PEEK[]",
            "(BODY.PEEK[])\r\nA2 STORE 1 +FLAGS (\\Deleted)",
            "(BODY.PEEK[]; STORE 1 +FLAGS \\Deleted)",
            "(FAST)",
            "(ALL)",
        ]
        for spec in bad:
            with self.subTest(spec=spec), self.assertRaises(ForbiddenIMAPCommand):
                self.mailbox.fetch_peek("2", spec)
        self.assertEqual(
            self.fake.calls, [], "a forbidden fetch reached the connection"
        )

    def test_uid_sets_are_plain_numbers(self) -> None:
        for bad in ("1:*", "1; STORE 1", "", "a", "1,"):
            with self.subTest(uids=bad), self.assertRaises(ForbiddenIMAPCommand):
                self.mailbox.fetch_peek(bad, "(BODY.PEEK[])")
        self.assertEqual(self.fake.calls, [])
        self.mailbox.fetch_peek("5,9,11", "(BODY.PEEK[])")

    def test_every_other_operation_raises_and_is_never_forwarded(self) -> None:
        for name in FORBIDDEN_NAMES:
            with self.subTest(name=name), self.assertRaises(ForbiddenIMAPCommand):
                getattr(self.mailbox, name)("1", "+FLAGS", "\\Deleted")
        self.assertEqual(self.fake.calls, [])

    def test_search_and_list_are_forwarded_read_only(self) -> None:
        since = datetime(2026, 10, 12, tzinfo=timezone.utc)
        self.assertEqual(self.mailbox.search_since(since), ["1", "2", "3"])
        self.assertEqual(self.mailbox.search_since(None), ["1", "2", "3"])
        self.assertEqual(self.fake.calls[0], ("uid", "SEARCH", "SINCE", "12-Oct-2026"))
        self.assertEqual(self.fake.calls[1], ("uid", "SEARCH", "ALL"))
        self.assertEqual(self.mailbox.list_folders(), ['(\\HasNoChildren) "/" "INBOX"'])


class ParsingTests(unittest.TestCase):
    def test_imap_dates_do_not_depend_on_locale(self) -> None:
        self.assertEqual(
            imap_date(datetime(2026, 3, 5, tzinfo=timezone.utc)), "05-Mar-2026"
        )

    def test_internal_date_with_offset(self) -> None:
        moment = parse_internal_date('INTERNALDATE " 5-Oct-2026 07:30:00 +0530"')
        assert moment is not None
        self.assertEqual(moment.utcoffset(), timedelta(hours=5, minutes=30))
        self.assertEqual(moment.astimezone(timezone.utc).hour, 2)
        self.assertIsNone(parse_internal_date("no date here"))

    def test_fetch_parsing_handles_uid_before_or_after_the_literal(self) -> None:
        before = [
            (b'1 (UID 7 INTERNALDATE "12-Oct-2026 02:30:00 +0000" BODY[] {3}', b"abc"),
            b")",
        ]
        after = [
            (b'1 (INTERNALDATE "12-Oct-2026 02:30:00 +0000" BODY[] {3}', b"abc"),
            b" UID 7)",
        ]
        for data in (before, after):
            item = parse_fetch(data)[0]
            self.assertEqual((item.uid, item.payload), ("7", b"abc"))
        two = [
            (b"1 (UID 1 BODY[] {1}", b"a"),
            b")",
            (b"2 (UID 2 BODY[] {1}", b"b"),
            b")",
        ]
        self.assertEqual([f.uid for f in parse_fetch(two)], ["1", "2"])


class WireGuardUnitTests(unittest.TestCase):
    def test_forbidden_verbs_raise_before_anything_is_sent(self) -> None:
        stub = object.__new__(ReadOnlyIMAP4)
        for verb in (
            "STORE",
            "COPY",
            "MOVE",
            "EXPUNGE",
            "APPEND",
            "DELETE",
            "CREATE",
            "RENAME",
            "SELECT",
            "AUTHENTICATE",
        ):
            with self.subTest(verb=verb), self.assertRaises(ForbiddenIMAPCommand):
                stub._command(verb, "1")
        for sub in ("STORE", "COPY", "MOVE", "EXPUNGE"):
            with self.subTest(sub=sub), self.assertRaises(ForbiddenIMAPCommand):
                stub._command("UID", sub, "1", "+FLAGS", "\\Deleted")


@unittest.skipUnless(have_openssl(), "openssl CLI is needed to mint test certificates")
class WireTests(IsolatedCase):
    """The real imaplib path against a fake Bridge that speaks STARTTLS."""

    def setUp(self) -> None:
        super().setUp()
        self.certs = self.tmp / "certs"
        self.certs.mkdir()
        self.cert_a, self.key_a = make_cert(self.certs, "bridge-a")
        self.cert_b, self.key_b = make_cert(self.certs, "bridge-b")

    def server(self, which: str = "a") -> FakeIMAPServer:
        cert, key = (
            (self.cert_a, self.key_a) if which == "a" else (self.cert_b, self.key_b)
        )
        return FakeIMAPServer(cert, key)

    def write_config(
        self, srv: FakeIMAPServer, password: str | None = None
    ) -> ProtonConfig:
        payload = {
            "user": srv.user,
            "password": password or srv.password,
            "host": "127.0.0.1",
            "port": srv.port,
        }
        path = self.config_dir / "proton.json"
        path.write_text(json.dumps(payload))
        path.chmod(0o600)
        return ProtonConfig(srv.user, payload["password"], "127.0.0.1", srv.port)

    def test_pinned_session_reads_newsletters_with_examine_and_peek_only(self) -> None:
        now = datetime(2026, 10, 12, 8, 0, tzinfo=timezone.utc)
        with self.server() as srv:
            self.write_config(srv)
            pin_certificate("127.0.0.1", srv.port)
            mailbox = connect_proton()
            try:
                records = list(
                    proton_records(
                        mailbox,
                        "INBOX",
                        timedelta(days=2),
                        10,
                        newsletters_only=True,
                        now=now,
                    )
                )
            finally:
                mailbox.logout()
            verbs = srv.verbs()
            self.assertEqual(
                [r["id"] for r in records],
                ["proton:INBOX:4", "proton:INBOX:3", "proton:INBOX:2"],
            )
            self.assertTrue(all(r["is_newsletter"] for r in records))
            self.assertIn("EXAMINE", verbs)
            forbidden = {
                "SELECT",
                "STORE",
                "COPY",
                "MOVE",
                "EXPUNGE",
                "APPEND",
                "DELETE",
                "UID STORE",
                "UID COPY",
                "UID MOVE",
                "UID EXPUNGE",
            }
            self.assertEqual(forbidden & set(verbs), set(), verbs)
            fetches = [c for c in srv.commands if c.upper().startswith("UID FETCH")]
            self.assertTrue(fetches)
            for command in fetches:
                self.assertIn("BODY.PEEK[", command)
                self.assertNotRegex(command, r"\bBODY\[|RFC822(?!\.SIZE)")
            self.assertEqual(
                [sorted(m.flags) for m in srv.mails],
                [[]] * 5,
                "a message was marked read",
            )

    def test_the_fake_bridge_does_notice_a_non_peek_fetch(self) -> None:
        """Control: proves the \\Seen assertion above is capable of failing."""
        with self.server() as srv:
            config = self.write_config(srv)
            pin_certificate("127.0.0.1", srv.port)
            conn = ReadOnlyIMAP4("127.0.0.1", srv.port)
            conn.starttls(ssl_context=pinned_context(load_pin()["pem"]))
            conn.login(config.user, config.password)
            conn.select("INBOX", readonly=True)
            conn.uid("FETCH", "1", "(BODY[])")
            conn.logout()
            self.assertEqual(sorted(srv.mails[0].flags), ["\\Seen"])

    def test_personal_mail_is_decoded(self) -> None:
        with self.server() as srv:
            self.write_config(srv)
            pin_certificate("127.0.0.1", srv.port)
            mailbox = connect_proton()
            try:
                records = list(proton_records(mailbox, "INBOX", None, 10))
            finally:
                mailbox.logout()
        personal = next(r for r in records if r["id"] == "proton:INBOX:1")
        self.assertEqual(personal["from"], "Anika Réddy <anika@example.org>")
        self.assertEqual(personal["subject"], "Dinner Saturday? 🍝")
        self.assertIn("Café Lumi", personal["body"])
        self.assertFalse(personal["is_newsletter"])
        self.assertEqual(len(records), 5)

    def test_time_window_uses_internal_date(self) -> None:
        now = datetime(2026, 10, 12, 8, 0, tzinfo=timezone.utc)
        with self.server() as srv:
            self.write_config(srv)
            pin_certificate("127.0.0.1", srv.port)
            mailbox = connect_proton()
            try:
                ids = [
                    r["id"]
                    for r in proton_records(
                        mailbox, "INBOX", timedelta(hours=6), 10, now=now
                    )
                ]
            finally:
                mailbox.logout()
        self.assertEqual(
            ids, ["proton:INBOX:2", "proton:INBOX:1"]
        )  # 00:45 is outside six hours

    def test_a_different_certificate_is_refused_before_login(self) -> None:
        with self.server("a") as pinned_srv, self.server("b") as other:
            self.write_config(pinned_srv)
            pin_certificate("127.0.0.1", pinned_srv.port)
            config = ProtonConfig(other.user, other.password, "127.0.0.1", other.port)
            with self.assertRaises(CertPinError):
                open_mailbox(config, load_pin())
            self.assertIn("STARTTLS", other.verbs())
            self.assertNotIn(
                "LOGIN", other.verbs(), "credentials were sent to an unpinned server"
            )

    def test_a_matching_fingerprint_with_a_substituted_pem_is_still_refused(
        self,
    ) -> None:
        with self.server("a") as srv_a, self.server("b") as srv_b:
            self.write_config(srv_a)
            pin_certificate("127.0.0.1", srv_a.port)
            pin = load_pin()
            tampered = {
                **pin,
                "pem": self.cert_b.read_text(),
            }  # trust B's PEM, still claim A's fingerprint
            config = ProtonConfig(srv_b.user, srv_b.password, "127.0.0.1", srv_b.port)
            with self.assertRaises(CertPinError):
                open_mailbox(config, tampered)
            self.assertNotIn("LOGIN", srv_b.verbs())

    def test_connecting_without_a_pin_says_to_pin_first(self) -> None:
        with self.server() as srv:
            self.write_config(srv)
            with self.assertRaises(CertPinError) as ctx:
                connect_proton()
            self.assertIn("pin-cert", str(ctx.exception))
            self.assertEqual(srv.commands, [], "connected without a pin")

    def test_pin_file_records_the_fingerprint_privately(self) -> None:
        with self.server() as srv:
            self.write_config(srv)
            status = pin_certificate("127.0.0.1", srv.port)
        der = ssl.PEM_cert_to_DER_cert(self.cert_a.read_text())
        digest = hashlib.sha256(der).hexdigest()
        self.assertEqual(load_pin()["sha256"], digest)
        self.assertIn(format_fingerprint(digest), status)
        self.assertEqual(self.mode(self.config_dir / "proton_pin.json"), 0o600)
        self.assertEqual(srv.verbs().count("LOGIN"), 0, "pin-cert must not log in")

    def test_changing_the_pin_requires_force(self) -> None:
        with self.server("a") as srv_a, self.server("b") as srv_b:
            self.write_config(srv_a)
            pin_certificate("127.0.0.1", srv_a.port)
            first = load_pin()["sha256"]
            with self.assertRaises(CertPinError):
                pin_certificate("127.0.0.1", srv_b.port)
            self.assertEqual(load_pin()["sha256"], first)
            pin_certificate("127.0.0.1", srv_b.port, force=True)
            self.assertNotEqual(load_pin()["sha256"], first)
            pin_certificate("127.0.0.1", srv_b.port)  # same cert again is fine

    def test_the_wire_guard_refuses_writes_and_the_server_never_sees_them(self) -> None:
        srv = self.serve(self.server())
        config = self.write_config(srv)
        pin_certificate("127.0.0.1", srv.port)
        conn = ReadOnlyIMAP4("127.0.0.1", srv.port)
        conn.starttls(ssl_context=pinned_context(load_pin()["pem"]))
        conn.login(config.user, config.password)
        conn.select(
            "INBOX", readonly=True
        )  # SELECTED state, so imaplib's own state check passes
        attempts = [
            lambda: conn.store("1", "+FLAGS", "\\Deleted"),
            lambda: conn.copy("1", "Trash"),
            lambda: conn.expunge(),
            lambda: conn.append("INBOX", "", None, b"x"),
            lambda: conn.delete("INBOX"),
            lambda: conn.create("New"),
            lambda: conn.rename("a", "b"),
            lambda: conn.select("INBOX"),
            lambda: conn.uid("STORE", "1", "+FLAGS", "\\Deleted"),
            lambda: conn.uid("COPY", "1", "Trash"),
        ]
        for attempt in attempts:
            with self.subTest(), self.assertRaises(ForbiddenIMAPCommand):
                attempt()
        conn.logout()
        sent = set(srv.verbs())
        self.assertEqual(
            sent
            & {
                "STORE",
                "COPY",
                "EXPUNGE",
                "APPEND",
                "DELETE",
                "CREATE",
                "RENAME",
                "SELECT",
                "UID STORE",
                "UID COPY",
            },
            set(),
        )

    def test_wrong_bridge_password_fails_without_echoing_it(self) -> None:
        with self.server() as srv:
            self.write_config(srv, password="wrong-password-xyz")
            pin_certificate("127.0.0.1", srv.port)
            with self.assertRaises(IrisMailError) as ctx:
                connect_proton()
        self.assertNotIn("wrong-password-xyz", str(ctx.exception))
        self.assertIn("login failed", str(ctx.exception))

    def test_cli_fetch_proton_prints_json_lines(self) -> None:
        out = io.StringIO()
        with self.server() as srv:
            self.write_config(srv)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["proton", "pin-cert"]), 0)
            with redirect_stdout(out):
                code = cli.main(
                    [
                        "fetch",
                        "proton",
                        "--since",
                        "all",
                        "--max",
                        "10",
                        "--newsletters-only",
                    ]
                )
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(
            [r["id"] for r in rows],
            ["proton:INBOX:4", "proton:INBOX:3", "proton:INBOX:2"],
        )
        for key in (
            "id",
            "threadId",
            "from",
            "to",
            "date",
            "subject",
            "snippet",
            "labels",
            "body",
            "list_id",
            "has_list_unsubscribe",
        ):
            self.assertIn(key, rows[0])
        self.assertEqual(
            rows[2]["list_id"],
            '"The Systems Dispatch" <weekly.systems-dispatch.example>',
        )
        self.assertTrue(rows[1]["has_list_unsubscribe"])
        self.assertEqual(rows[0]["precedence"], "bulk")

    def test_cli_proton_check_opens_inbox_read_only(self) -> None:
        out = io.StringIO()
        with self.server() as srv:
            self.write_config(srv)
            with redirect_stdout(io.StringIO()):
                cli.main(["proton", "pin-cert"])
            with redirect_stdout(out):
                self.assertEqual(cli.main(["proton", "check"]), 0)
            self.assertIn("EXAMINE", srv.verbs())
        self.assertIn("read-only", out.getvalue())


if __name__ == "__main__":
    unittest.main()
