"""End to end: planted sentinels in sensitive mail never reach any output, request, file or log.

Every fixture in tests/fixtures/sensitive carries `ZQX-SENTINEL-*` strings in its subject and
body. These tests run the real commands over those messages (mixed with ordinary mail) and
search everything the program emits or stores for the sentinel. The capture points are:
stdout and stderr, the payload given to `iris-matrix-send` (Matrix), every request the fake
model server received, every file under the state and config directories, and every log
record at DEBUG level.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from unittest import mock

from iris_mail import cli
from iris_mail.gmail_api import GmailClient

from .helpers import (
    EML_DIR,
    FIXTURES,
    FakeLLM,
    IsolatedCase,
    eml_bytes,
    have_openssl,
    write_stub,
)
from .imap_server import FakeIMAPServer, Mail, make_cert
from .test_digest import CANNED
from .test_gmail_api import FakeGmail

SENSITIVE_DIR = FIXTURES / "sensitive"
SENTINEL = re.compile(r"ZQX-SENTINEL")
# Other private details planted in the fixture bodies.
PRIVATE_DETAILS = (
    "483920",
    "774411",
    "4111 1111 1111 1111",
    "ABCDE1234F",
    "2345 6789 0123",
    "628282828282",
    "51,200.55",
    "GB82",
)
HERMES_STUB = """\
printf '%s\\n' "$@" > "$STUB_LOG.argv"
cat > "$STUB_LOG.stdin"
"""


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@dataclass
class Outcome:
    code: int
    stdout: str
    stderr: str
    logs: list[str] = field(default_factory=list)


class PrivacyCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        stubs = self.tmp / "stubs"
        write_stub(stubs, "iris-matrix-send", HERMES_STUB)
        self.stub_path(stubs)
        self.hermes_log = self.tmp / "hermes-log"
        patcher = mock.patch.dict(os.environ, {"STUB_LOG": str(self.hermes_log)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mixed = self.tmp / "mixed"
        self.mixed.mkdir()
        for path in [*EML_DIR.glob("*.eml"), *SENSITIVE_DIR.glob("*.eml")]:
            shutil.copy(path, self.mixed)

    def run_cli(self, *argv: str) -> Outcome:
        """Run main() at DEBUG level, capturing stdout, stderr and every log record."""
        out, err, handler = io.StringIO(), io.StringIO(), ListHandler()
        root = logging.getLogger()
        saved, root.handlers = root.handlers, [handler]
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["-v", *argv])
        finally:
            root.handlers = saved
        return Outcome(code, out.getvalue(), err.getvalue(), handler.lines)

    def file_texts(self) -> list[str]:
        files = [
            p
            for d in (self.state_dir, self.config_dir)
            for p in d.rglob("*")
            if p.is_file()
        ]
        return [p.read_text(encoding="utf-8", errors="replace") for p in files]

    def matrix_payload(self) -> str:
        argv, stdin = (
            self.hermes_log.with_name(f"hermes-log.{n}") for n in ("argv", "stdin")
        )
        return (argv.read_text() + stdin.read_text()) if stdin.exists() else ""

    def assert_no_leak(
        self, outcome: Outcome, llm: FakeLLM | None = None, label: str = ""
    ) -> None:
        places = {
            "stdout": outcome.stdout,
            "stderr": outcome.stderr,
            "matrix payload": self.matrix_payload(),
            "logs": "\n".join(outcome.logs),
            "files": "\n".join(self.file_texts()),
            "model requests": "\n".join(r.body.decode() for r in llm.requests)
            if llm
            else "",
        }
        for where, text in places.items():
            self.check_place(where, text, label)

    def check_place(self, where: str, text: str, label: str) -> None:
        with self.subTest(where=where, case=label):
            self.assertNotRegex(text, SENTINEL, f"sentinel leaked into {where}")
            for detail in PRIVATE_DETAILS:
                self.assertNotIn(detail, text, f"{detail!r} leaked into {where}")

    def gmail_mailbox(self) -> dict[str, tuple[str, list[str], int]]:
        names = sorted(p.stem for p in SENSITIVE_DIR.glob("*.eml"))
        box = {
            f"s-{n}": (
                f"../sensitive/{n}.eml",
                ["INBOX", "Newsletters"],
                1791700000000 + i,
            )
            for i, n in enumerate(names)
        }
        box["m-invoice"] = ("invoice.eml", ["INBOX", "Newsletters"], 1791774300000)
        box["n-tech"] = ("tech-weekly.eml", ["INBOX", "Newsletters"], 1791774400000)
        box["n-markets"] = (
            "markets-daily.eml",
            ["INBOX", "Newsletters"],
            1791774500000,
        )
        return box

    def run_todos(self, llm: FakeLLM, *flags: str) -> Outcome:
        """`todos gmail` against a fake Gmail holding the sensitive and ordinary fixtures."""
        gmail = self.serve(FakeGmail(self.gmail_mailbox(), ("INBOX",)))
        client = self.gmail_client(gmail)
        with mock.patch.object(cli, "gmail_client", return_value=client):
            return self.run_cli(
                "todos", "gmail", *flags, "--llm-base-url", llm.url + "/v1"
            )

    def gmail_client(self, gmail: FakeGmail) -> GmailClient:
        return GmailClient(lambda: "tok", base_url=gmail.url + "/gmail/v1")


class DigestPrivacyTests(PrivacyCase):
    def digest(self, llm: FakeLLM, *extra: str) -> Outcome:
        base = [
            "digest",
            "newsletters",
            "--source",
            "eml",
            "--eml-dir",
            str(self.mixed),
        ]
        window = ["--since", "all", "--max", "50", "--llm-base-url", llm.url + "/v1"]
        return self.run_cli(*base, *window, *extra)

    def test_digest_from_files_glance_detail_and_matrix(self) -> None:
        variants = (
            [],
            ["--detail"],
            ["--deliver", "matrix"],
            ["--detail", "--deliver", "matrix"],
        )
        for extra in variants:
            with self.subTest(extra=extra):
                llm = self.serve(FakeLLM([CANNED]))
                outcome = self.digest(llm, *extra)
                self.assertEqual(outcome.code, 0)
                self.assert_no_leak(outcome, llm, " ".join(extra))
                self.assertIn("sensitive", outcome.stdout + self.matrix_payload())

    def test_the_model_sees_newsletters_only(self) -> None:
        llm = self.serve(FakeLLM([CANNED]))
        self.digest(llm)
        prompt = llm.chat_calls()[0].json()["messages"][1]["content"]
        senders = (
            "Acme Login",
            "HDFC Bank",
            "ICICI Bank",
            "Acme Card",
            "CityLabs",
            "Mehta Associates",
            "Ravi Kumar",
        )
        for name in senders:
            self.assertNotIn(name, prompt)
        self.assertIn("Systems Dispatch", prompt)

    def test_detail_mentions_each_sensitive_message_by_kind_and_sender_only(
        self,
    ) -> None:
        llm = self.serve(FakeLLM([CANNED]))
        outcome = self.digest(llm, "--detail")
        self.assertIn("### Sensitive, not read", outcome.stdout)
        self.assertIn("- a one-time code from Acme Login", outcome.stdout)
        self.assertIn("- a bank statement from Acme Card", outcome.stdout)
        self.assertIn("- a legal notice from Mehta Associates", outcome.stdout)
        after = outcome.stdout.split("### Sensitive, not read\n", 1)[1]
        self.assertEqual(
            sum(1 for line in after.splitlines() if line.startswith("- ")), 14
        )

    def test_the_counts_line_summarises_sensitive_mail(self) -> None:
        llm = self.serve(FakeLLM([CANNED]))
        also = self.digest(llm).stdout.splitlines()[-1]
        self.assertTrue(
            also.startswith(
                "Also: 3 without newsletter headers skipped, 14 sensitive ("
            ),
            also,
        )
        self.assertIn("2 OTP", also)


class FetchPrivacyTests(PrivacyCase):
    def test_gmail_fetch_jsonl_and_glance(self) -> None:
        gmail = self.serve(FakeGmail(self.gmail_mailbox(), ("INBOX", "Newsletters")))
        with mock.patch.object(
            cli, "gmail_client", return_value=self.gmail_client(gmail)
        ):
            jsonl = self.run_cli("fetch", "gmail", "--max", "50")
            glance = self.run_cli("fetch", "gmail", "--max", "50", "--format", "glance")
        self.assert_no_leak(jsonl, label="jsonl")
        self.assert_no_leak(glance, label="glance")
        rows = [json.loads(line) for line in jsonl.stdout.splitlines()]
        stubs = [r for r in rows if r.get("sensitive")]
        self.assertEqual(len(stubs), 14)
        for stub in stubs:
            self.assertEqual(
                set(stub),
                {
                    "id",
                    "from_name",
                    "category",
                    "sensitive",
                    "internal_date_ms",
                    "account",
                },
            )
        self.assertEqual(sum(1 for r in rows if not r.get("sensitive")), 3)
        self.assertIn("14 sensitive (", glance.stdout.splitlines()[-1])

    def test_gmail_snippets_are_not_a_side_channel(self) -> None:
        """Gmail's own `snippet` field repeats the body start; for sensitive mail it must not survive."""
        gmail = self.serve(FakeGmail(self.gmail_mailbox(), ("INBOX",)))
        original = gmail._get

        def with_leaky_snippet(msg_id: str):
            reply = original(msg_id)
            if msg_id.startswith("s-"):
                reply.body["snippet"] = "ZQX-SENTINEL-SNIPPET your OTP is 483920"
            return reply

        gmail._get = with_leaky_snippet
        with mock.patch.object(
            cli, "gmail_client", return_value=self.gmail_client(gmail)
        ):
            outcome = self.run_cli("fetch", "gmail", "--max", "50")
        rows = [json.loads(line) for line in outcome.stdout.splitlines()]
        stubs = [r for r in rows if r.get("sensitive")]
        self.assertEqual(len(stubs), 14)
        self.assertTrue(all("snippet" not in r for r in stubs))
        self.assertNotIn("483920", json.dumps(stubs))

    def proton_mails(self) -> list[Mail]:
        sensitive = sorted(SENSITIVE_DIR.glob("*.eml"))
        mails = [
            Mail(i + 1, p.read_bytes(), "12-Oct-2026 05:00:00 +0000")
            for i, p in enumerate(sensitive)
        ]
        ordinary = ("tech-weekly.eml", "markets-daily.eml", "personal.eml")
        return mails + [
            Mail(100 + i, eml_bytes(n), "12-Oct-2026 02:00:00 +0000")
            for i, n in enumerate(ordinary)
        ]

    def pin_bridge(self, server: FakeIMAPServer) -> None:
        payload = {
            "user": server.user,
            "password": server.password,
            "host": "127.0.0.1",
            "port": server.port,
        }
        self.write_config_file("proton.json", json.dumps(payload))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["proton", "pin-cert"]), 0)

    @unittest.skipUnless(
        have_openssl(), "openssl CLI is needed to mint test certificates"
    )
    def test_proton_fetch_and_digest(self) -> None:
        certs = self.tmp / "certs"
        certs.mkdir()
        cert, key = make_cert(certs, "bridge")
        server = self.serve(FakeIMAPServer(cert, key, self.proton_mails()))
        self.pin_bridge(server)
        llm = self.serve(FakeLLM([CANNED]))
        window = ["--since", "all", "--max", "50"]
        digest = [
            "digest",
            "newsletters",
            "--source",
            "proton",
            "--since",
            "all",
            "--llm-base-url",
            llm.url + "/v1",
        ]
        runs = {
            "fetch": self.run_cli("fetch", "proton", *window),
            "glance": self.run_cli("fetch", "proton", *window, "--format", "glance"),
            "digest": self.run_cli(*digest),
            "newsletters-only": self.run_cli(
                "fetch", "proton", *window, "--newsletters-only"
            ),
        }
        for label, outcome in runs.items():
            self.assert_no_leak(outcome, llm, label)
        rows = [json.loads(line) for line in runs["fetch"].stdout.splitlines()]
        self.assertEqual(sum(1 for r in rows if r.get("sensitive")), 14)
        self.assertFalse({"STORE", "COPY", "EXPUNGE"} & set(server.verbs()))


class TodosPrivacyTests(PrivacyCase):
    def test_todos_end_to_end_with_matrix_delivery(self) -> None:
        due = (datetime.now().astimezone().date() + timedelta(days=8)).isoformat()
        item = {
            "title": "Pay electricity bill",
            "due": due,
            "notes": "City Power",
            "source_id": "m-invoice",
            "priority": "high",
        }
        llm = self.serve(FakeLLM([json.dumps([item])]))
        outcome = self.run_todos(llm, "--sink", "queue", "--deliver", "matrix")
        self.assertEqual(outcome.code, 0)
        self.assert_no_leak(outcome, llm, "todos")
        sent = llm.chat_calls()[0].body.decode()
        for name in (
            "Acme",
            "HDFC",
            "ICICI",
            "CityLabs",
            "Mehta",
            "s-otp-subject",
            "s-pan",
        ):
            self.assertNotIn(name, sent)
        payload = self.matrix_payload()
        self.assertIn("Review statement from Acme Card", payload)
        self.assertIn("Review tax document from Tax Desk", payload)
        self.assertIn("Review legal notice from Mehta Associates", payload)
        self.assertNotIn("one-time", payload, "no sentence about codes, only the count")
        self.assertIn("14 sensitive (", payload.splitlines()[-1])

    def test_only_action_categories_become_todos(self) -> None:
        self.run_todos(self.serve(FakeLLM(["[]"])), "--sink", "queue")
        lines = (self.state_dir / "reminders-queue.jsonl").read_text().splitlines()
        queue = [json.loads(line) for line in lines]
        expected = [
            "Review legal notice from Mehta Associates",
            "Review statement from Acme Card",
            "Review tax document from Tax Desk",
        ]
        self.assertEqual(sorted(q["title"] for q in queue), expected)
        for entry in queue:
            self.assertEqual(entry["due"], None)
            self.assertEqual(entry["notes"], "Sensitive mail: contents not read")

    def test_state_files_hold_only_ids_hashes_and_counts(self) -> None:
        self.run_todos(self.serve(FakeLLM(["[]"])), "--sink", "none")
        state = json.loads((self.state_dir / "gmail-todos-state.json").read_text())
        self.assertEqual(
            set(state),
            {"version", "processed_ids", "last_internal_date_ms", "item_keys"},
        )
        keys = state["item_keys"]
        self.assertTrue(
            all(re.fullmatch(r"[\w-]+\|[0-9a-f]{16}", key) for key in keys), keys
        )
        self.assertIn(
            "s-otp-subject", state["processed_ids"], "stubs are remembered by id only"
        )


class GuardCoverageTests(PrivacyCase):
    """If the classifier says "sensitive", every way of producing records must emit only stubs."""

    def force_sensitive(self):
        return mock.patch("iris_mail.mailparse.classify_sensitive", return_value="otp")

    def assert_all_stubs(self, records: list[dict]) -> None:
        self.assertTrue(records)
        for record in records:
            self.assertEqual(
                set(record) - {"internal_date_ms"},
                {"id", "from_name", "category", "sensitive"},
                record,
            )

    def test_gmail_records(self) -> None:
        from iris_mail.gmail_api import gmail_records

        gmail = self.serve(FakeGmail(self.gmail_mailbox(), ("INBOX",)))
        client = GmailClient(lambda: "tok", base_url=gmail.url + "/gmail/v1")
        with self.force_sensitive():
            self.assert_all_stubs(list(gmail_records(client, "in:inbox", 50)))

    def test_eml_records(self) -> None:
        from iris_mail.sources import eml_records

        with self.force_sensitive():
            self.assert_all_stubs(list(eml_records(self.mixed, None, 50)))

    def test_gmail_newsletter_records(self) -> None:
        from iris_mail.sources import gmail_newsletter_records

        gmail = self.serve(FakeGmail(self.gmail_mailbox(), ("Newsletters",)))
        client = GmailClient(lambda: "tok", base_url=gmail.url + "/gmail/v1")
        with self.force_sensitive():
            self.assert_all_stubs(
                list(gmail_newsletter_records(client, "Newsletters", None, None, 50))
            )

    @unittest.skipUnless(
        have_openssl(), "openssl CLI is needed to mint test certificates"
    )
    def test_proton_records(self) -> None:
        from iris_mail.proton import connect_proton, proton_records

        certs = self.tmp / "certs"
        certs.mkdir()
        cert, key = make_cert(certs, "bridge")
        mails = [Mail(1, eml_bytes("personal.eml"), "12-Oct-2026 05:00:00 +0000")]
        server = self.serve(FakeIMAPServer(cert, key, mails))
        FetchPrivacyTests.pin_bridge(self, server)
        mailbox = connect_proton()
        try:
            with self.force_sensitive():
                self.assert_all_stubs(list(proton_records(mailbox, "INBOX", None, 10)))
        finally:
            mailbox.logout()

    def test_without_the_patch_the_same_inputs_are_readable(self) -> None:
        """Control: the forced stubs above come from the guard, not from the fixtures."""
        from iris_mail.sources import eml_records

        plain = [r for r in eml_records(EML_DIR, None, 50) if not r.get("sensitive")]
        self.assertGreaterEqual(len(plain), 5)


if __name__ == "__main__":
    unittest.main()
