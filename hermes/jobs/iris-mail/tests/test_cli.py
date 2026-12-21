"""Commands end to end: fixtures in, fake model and stubbed hermes, real CLI entry points."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import subprocess
import sys
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from unittest import mock

from iris_mail import cli
from iris_mail.cli import build_parser
from iris_mail.gmail_api import GmailClient
from iris_mail.state import read_queue

from .helpers import EML_DIR, JOB_DIR, FakeLLM, IsolatedCase, Reply, write_stub
from .test_digest import CANNED
from .test_gmail_api import FakeGmail

HERMES_STUB = """\
printf '%s\\n' "$@" > "$STUB_LOG.argv"
cat > "$STUB_LOG.stdin"
"""


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class DigestCliTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.stubs = self.tmp / "stubs"
        write_stub(self.stubs, "iris-matrix-send", HERMES_STUB)
        self.stub_path(self.stubs)
        self.log = self.tmp / "hermes-log"
        patcher = mock.patch.dict(os.environ, {"STUB_LOG": str(self.log)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def digest(self, server: FakeLLM, *extra: str, eml_dir=EML_DIR):
        return run_cli(
            "digest", "newsletters", "--source", "eml", "--eml-dir", str(eml_dir), "--since", "all",
            "--llm-base-url", server.url + "/v1", *extra,
        )  # fmt: skip

    def test_stdout_delivery_prints_the_glance_and_sends_nothing(self) -> None:
        with FakeLLM([CANNED]) as server:
            code, out, _ = self.digest(server, "--deliver", "stdout")
            self.assertEqual(len(server.chat_calls()), 1)
        lines = out.splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(
            lines[0],
            "Newsletters: 2 worth reading, 1 skipped",
            "the headline leads, no preamble",
        )
        self.assertTrue(lines[1].startswith("- The Systems Dispatch: Postgres 19"))
        self.assertEqual(lines[-1], "Also: 3 without newsletter headers skipped")
        self.assertFalse(self.log.with_name("hermes-log.argv").exists())

    def test_detail_flag_lists_every_newsletter(self) -> None:
        with FakeLLM([CANNED]) as server:
            code, out, _ = self.digest(server, "--detail")
        self.assertEqual(code, 0)
        self.assertIn("### Market Brief", out)
        self.assertIn("- Infosys reports Q2 results on Thursday.", out)

    def test_matrix_delivery_pipes_the_glance_to_iris_matrix_send_with_no_subject_line(
        self,
    ) -> None:
        with FakeLLM([CANNED]) as server:
            code, out, _ = self.digest(server, "--deliver", "matrix")
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        argv = self.log.with_name("hermes-log.argv").read_text().splitlines()
        self.assertEqual(
            argv,
            ["-t", "matrix", "--text-only", "-q"],
            "nothing may precede the headline",
        )
        sent = self.log.with_name("hermes-log.stdin").read_text()
        self.assertTrue(sent.startswith("Newsletters: 2 worth reading, 1 skipped"))

    def test_default_delivery_is_stdout(self) -> None:
        with FakeLLM([CANNED]) as server:
            self.digest(server)
        self.assertFalse(self.log.with_name("hermes-log.argv").exists())

    def test_no_newsletters_means_no_model_call_and_no_message(self) -> None:
        only_personal = self.tmp / "mail"
        only_personal.mkdir()
        shutil.copy(EML_DIR / "personal.eml", only_personal)
        shutil.copy(EML_DIR / "invoice.eml", only_personal)
        with FakeLLM([CANNED]) as server:
            code, out, err = self.digest(
                server, "--deliver", "matrix", eml_dir=only_personal
            )
            self.assertEqual(server.requests, [])
        self.assertEqual((code, out), (0, ""))
        self.assertIn("No newsletters", err)
        self.assertFalse(self.log.with_name("hermes-log.argv").exists())

    def test_since_window_filters_by_message_date(self) -> None:
        mail = self.tmp / "dated"
        mail.mkdir()
        recent = (datetime.now().astimezone() - timedelta(hours=3)).strftime(
            "%a, %d %b %Y %H:%M:%S %z"
        )
        promo = (
            (EML_DIR / "promo-bulk.eml")
            .read_text()
            .replace("Sun, 11 Oct 2026 18:00:00 +0000", recent)
        )
        (mail / "recent.eml").write_text(promo)
        old = (
            (EML_DIR / "markets-daily.eml")
            .read_text()
            .replace(
                "Mon, 12 Oct 2026 00:45:00 +0000", "Mon, 01 Jan 2024 00:45:00 +0000"
            )
        )
        (mail / "old.eml").write_text(old)
        with FakeLLM([CANNED]) as server:
            code, _, _ = run_cli(
                "digest", "newsletters", "--source", "eml", "--eml-dir", str(mail), "--since", "1d",
                "--llm-base-url", server.url + "/v1",
            )  # fmt: skip
            prompt = server.chat_calls()[0].json()["messages"][1]["content"]
        self.assertEqual(code, 0)
        self.assertIn("Urban Threads", prompt)
        self.assertNotIn("Market Brief", prompt)

    def test_model_failure_still_delivers_a_partial_digest_and_exits_nonzero(
        self,
    ) -> None:
        with mock.patch("iris_mail.llm._sleep"), FakeLLM([Reply(400, {})]) as server:
            code, out, _ = self.digest(server)
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines()[0], "Newsletters: summary unavailable for 3")

    def test_eml_source_needs_a_directory(self) -> None:
        code, _, err = run_cli("digest", "newsletters", "--source", "eml")
        self.assertEqual(code, 1)
        self.assertIn("--eml-dir", err)


class GmailDigestCliTests(IsolatedCase):
    """The default source: newsletters read from a Gmail label."""

    def mailbox(self) -> dict[str, tuple[str, list[str], int]]:
        return {
            "n-tech": ("tech-weekly.eml", ["Label_1"], 1791774300000),
            "n-markets": ("markets-daily.eml", ["Label_1"], 1791770000000),
            "n-person": ("personal.eml", ["Label_1"], 1791781800000),
        }

    def run_digest(self, gmail: FakeGmail, llm: FakeLLM, *extra: str):
        client = GmailClient(lambda: "tok", base_url=gmail.url + "/gmail/v1")
        with mock.patch.object(cli, "gmail_client", return_value=client):
            return run_cli(
                "digest", "newsletters", "--llm-base-url", llm.url + "/v1", *extra
            )

    def test_gmail_is_the_default_source_and_reads_the_newsletters_label(self) -> None:
        with (
            FakeGmail(self.mailbox(), ("INBOX", "Newsletters")) as gmail,
            FakeLLM([CANNED]) as llm,
        ):
            code, out, _ = self.run_digest(gmail, llm, "--since", "1d")
            queries = [
                urllib.parse.unquote_plus(r.query)
                for r in gmail.requests
                if "q=" in r.query
            ]
            prompt = llm.chat_calls()[0].json()["messages"][1]["content"]
        self.assertEqual(code, 0)
        self.assertRegex(queries[0], r'^q=label:"Newsletters" after:\d+')
        self.assertTrue(all(r.method == "GET" for r in gmail.requests))
        self.assertTrue(out.startswith("Newsletters: 2 worth reading"))
        self.assertIn("Systems Dispatch", prompt)
        self.assertNotIn(
            "Dinner Saturday",
            prompt,
            "header detection still filters the labelled mail",
        )
        self.assertIn("Also: 1 without newsletter headers skipped", out)

    @staticmethod
    def first_search(gmail: FakeGmail) -> str:
        return urllib.parse.unquote_plus(
            next(r.query for r in gmail.requests if "q=" in r.query)
        )

    def test_label_flag_and_setting(self) -> None:
        gmail = self.serve(FakeGmail(self.mailbox(), ("Reading List", "Subs")))
        llm = self.serve(FakeLLM([CANNED]))
        self.run_digest(gmail, llm, "--label", "Reading List", "--since", "all")
        first = self.first_search(gmail)
        self.assertIn('q=label:"Reading List"', first)
        self.assertNotIn("after:", first)
        gmail.requests.clear()
        with mock.patch.dict(os.environ, {"IRIS_MAIL_NEWSLETTER_LABEL": "Subs"}):
            code, _, _ = self.run_digest(gmail, llm)
        self.assertEqual(code, 0)
        self.assertIn('q=label:"Subs"', self.first_search(gmail))

    def test_query_replaces_the_label(self) -> None:
        with FakeGmail(self.mailbox(), ("INBOX",)) as gmail, FakeLLM([CANNED]) as llm:
            code, _, _ = self.run_digest(
                gmail, llm, "--query", "to:me+news@example.net", "--since", "all"
            )
            first = self.first_search(gmail)
        self.assertEqual(code, 0)
        self.assertIn("q=to:me+news@example.net", first)

    def test_a_missing_label_is_explained_not_silently_empty(self) -> None:
        with FakeGmail(self.mailbox(), ("INBOX",)) as gmail, FakeLLM([CANNED]) as llm:
            code, _, err = self.run_digest(gmail, llm)
            self.assertEqual(llm.requests, [])
        self.assertEqual(code, 1)
        self.assertIn("no label named 'Newsletters'", err)
        self.assertIn("README", err)

    def test_odd_label_names_are_refused(self) -> None:
        with FakeGmail(self.mailbox(), ("INBOX",)) as gmail, FakeLLM([CANNED]) as llm:
            code, _, err = self.run_digest(gmail, llm, "--label", 'x" OR in:anywhere')
        self.assertEqual(code, 1)
        self.assertIn("label", err)


class TodosCliTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        due = (datetime.now().astimezone().date() + timedelta(days=8)).isoformat()
        self.reply = json.dumps(
            [
                {
                    "title": "Pay electricity bill",
                    "due": due,
                    "notes": "Rs 2,340 to City Power",
                    "source_id": "m-invoice",
                    "priority": "high",
                }
            ]
        )

    def run_todos(self, gmail: FakeGmail, llm: FakeLLM, *extra: str):
        client = GmailClient(lambda: "tok", base_url=gmail.url + "/gmail/v1")
        with mock.patch.object(cli, "gmail_client", return_value=client):
            return run_cli("todos", "gmail", "--llm-base-url", llm.url + "/v1", *extra)

    def test_default_sink_queues_and_prints_a_summary(self) -> None:
        with FakeGmail() as gmail, FakeLLM([self.reply]) as llm:
            code, out, _ = self.run_todos(gmail, llm)
            queries = [
                r.query
                for r in gmail.requests
                if r.path.endswith("/messages") and "q=" in r.query
            ]
        self.assertEqual(code, 0)
        self.assertIn(
            "in%3Ainbox+newer_than%3A2d+-category%3Apromotions+-category%3Asocial+-category%3Aforums",
            queries[0],
        )
        lines = out.splitlines()
        self.assertTrue(
            lines[0].startswith("Inbox: 1 action queued for Reminders, next due ")
        )
        self.assertTrue(lines[1].startswith("- Pay electricity bill (due "))
        self.assertEqual(lines[-1], "Also: 1 other email(s)")
        self.assertLessEqual(len(lines), 1 + 5 + 1)
        self.assertEqual([q["title"] for q in read_queue()], ["Pay electricity bill"])
        self.assertTrue(all(r.method == "GET" for r in gmail.requests))

    def test_since_state_adds_the_watermark_to_the_next_query(self) -> None:
        with FakeGmail() as gmail, FakeLLM([self.reply]) as llm:
            self.run_todos(gmail, llm, "--since-state")
            gmail.requests.clear()
            self.run_todos(gmail, llm, "--since-state")
            queries = [r.query for r in gmail.requests if "q=" in r.query]
        self.assertIn("after%3A", queries[0])

    def test_dry_run_prints_but_stores_nothing(self) -> None:
        with FakeGmail() as gmail, FakeLLM([self.reply]) as llm:
            code, out, _ = self.run_todos(
                gmail, llm, "--dry-run", "--deliver", "matrix"
            )
        self.assertEqual(code, 0)
        self.assertIn("dry run", out)
        self.assertEqual(read_queue(), [])
        self.assertFalse((self.state_dir / "gmail-todos-state.json").exists())

    def test_nothing_new_is_quiet(self) -> None:
        with FakeGmail() as gmail, FakeLLM(["[]"]) as llm:
            code, out, err = self.run_todos(gmail, llm)
        self.assertEqual((code, out), (0, ""))
        self.assertIn("No new action items", err)


class FetchGmailCliTests(IsolatedCase):
    def test_fetch_gmail_prints_json_lines(self) -> None:
        with FakeGmail() as gmail:
            client = GmailClient(lambda: "tok", base_url=gmail.url + "/gmail/v1")
            with mock.patch.object(cli, "gmail_client", return_value=client):
                code, out, _ = run_cli(
                    "fetch", "gmail", "--query", "in:inbox", "--max", "2"
                )
        rows = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(
            (code, [r["id"] for r in rows]), (0, ["m-invoice", "m-personal"])
        )

    def test_gmail_check_prints_profile_and_scope_without_secrets(self) -> None:
        with FakeGmail() as gmail:
            client = GmailClient(lambda: "tok-secret", base_url=gmail.url + "/gmail/v1")
            self.write_config_file(
                "google_token_personal.json",
                json.dumps(
                    {
                        "access_token": "tok-secret",
                        "refresh_token": "r",
                        "scope": "https://www.googleapis.com/auth/gmail.readonly",
                        "expires_at": 4102444800,
                    }
                ),
            )
            with mock.patch.object(cli, "gmail_client", return_value=client):
                code, out, _ = run_cli("gmail", "check")
        self.assertEqual(code, 0)
        self.assertIn("OK: owner@example.net", out)
        self.assertIn("gmail.readonly", out)
        self.assertNotIn("tok-secret", out)


class QueueCliTests(IsolatedCase):
    def test_token_show_prints_only_the_token_on_stdout(self) -> None:
        code, out, err = run_cli("queue", "token-show")
        token = (self.config_dir / "queue_token").read_text().strip()
        self.assertEqual(code, 0)
        self.assertEqual(out, token + "\n")
        self.assertNotIn(token, err)
        self.assertEqual(self.mode(self.config_dir / "queue_token"), 0o600)
        again, out2, err2 = run_cli("queue", "token-show")
        self.assertEqual((again, out2), (0, out))
        self.assertEqual(
            err2, "", "the creation note is shown only when a token is created"
        )

    def test_token_rotate_replaces_the_token(self) -> None:
        _, first, _ = run_cli("queue", "token-show")
        code, second, _ = run_cli("queue", "token-rotate")
        self.assertEqual(code, 0)
        self.assertNotEqual(first, second)
        self.assertEqual(
            (self.config_dir / "queue_token").read_text().strip(), second.strip()
        )

    def test_the_token_is_never_logged_even_at_debug(self) -> None:
        handler = logging.Handler(logging.DEBUG)
        seen: list[str] = []
        handler.emit = lambda record: seen.append(handler.format(record))  # type: ignore[method-assign]
        root = logging.getLogger()
        saved, root.handlers = root.handlers, [handler]
        try:
            _, out, _ = run_cli("-v", "queue", "token-show")
        finally:
            root.handlers = saved
        self.assertNotIn(out.strip(), "\n".join(seen))

    def test_serve_queue_refuses_to_start_without_a_token(self) -> None:
        code, _, err = run_cli("serve-queue", "--port", "8787")
        self.assertEqual(code, 1)
        self.assertIn("queue token-show", err)

    def test_serve_queue_hands_the_port_to_the_server(self) -> None:
        with mock.patch("iris_mail.queue_server.serve") as served:
            self.assertEqual(cli.main(["serve-queue", "--port", "9123"]), 0)
            served.assert_called_once_with(9123)
            cli.main(["serve-queue"])
            served.assert_called_with(8787)

    def test_ports_are_validated(self) -> None:
        for bad in ("0", "70000", "-1", "abc", ""):
            with (
                self.subTest(port=bad),
                self.assertRaises(SystemExit),
                redirect_stderr(io.StringIO()),
            ):
                build_parser().parse_args(["serve-queue", "--port", bad])

    def test_there_is_no_way_to_choose_the_bind_address(self) -> None:
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            build_parser().parse_args(["serve-queue", "--host", "0.0.0.0"])


class UnconfiguredGmailTests(IsolatedCase):
    """A fresh install, before any credentials: every Gmail command says what is missing."""

    def test_nothing_configured(self) -> None:
        for argv in (
            ["gmail", "check"],
            ["fetch", "gmail"],
            ["digest", "newsletters"],
            ["todos", "gmail"],
        ):
            with self.subTest(argv=argv):
                code, out, err = run_cli(*argv)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("Gmail is not configured", err)
                self.assertIn("README", err)
        self.assertFalse(self.state_dir.exists(), "failed runs leave no state behind")

    def test_client_but_no_token(self) -> None:
        self.write_config_file("gmail_client_secret.json", "{}")
        code, _, err = run_cli("gmail", "check")
        self.assertEqual(code, 1)
        self.assertIn("not authorised yet", err)
        self.assertIn("gmail auth-url", err)


class FetchGlanceTests(IsolatedCase):
    def test_fetch_gmail_glance_is_headline_bullets_counts(self) -> None:
        mailbox = {
            "m-invoice": ("invoice.eml", ["INBOX"], 1791774300000),
            "m-personal": ("personal.eml", ["INBOX", "UNREAD"], 1791781800000),
            "n-tech": ("tech-weekly.eml", ["INBOX"], 1791770000000),
            "s-otp": ("../sensitive/otp-subject.eml", ["INBOX"], 1791790000000),
        }
        with FakeGmail(mailbox) as gmail:
            client = GmailClient(lambda: "tok", base_url=gmail.url + "/gmail/v1")
            with mock.patch.object(cli, "gmail_client", return_value=client):
                code, out, _ = run_cli(
                    "fetch", "gmail", "--max", "10", "--format", "glance"
                )
        lines = out.splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(lines[0], "Inbox: 4 message(s), 2 from people")
        self.assertEqual(
            lines[1], "- Anika R\u00e9ddy: Dinner Saturday? \U0001f35d", "unread first"
        )
        self.assertEqual(
            lines[2], "- City Power: Your October electricity bill is ready"
        )
        self.assertEqual(lines[-1], "Also: 1 newsletter(s), 1 sensitive (1 OTP)")
        self.assertNotIn("483920", out)


class FailureHandlingTests(IsolatedCase):
    def test_unexpected_errors_name_the_type_and_never_print_the_message(self) -> None:
        for flags in ([], ["-v"]):
            with self.subTest(flags=flags):
                code, err = self.run_failing(flags)
                self.assertEqual(code, 1)
                self.assertIn("unexpected ValueError", err)
                self.assertNotIn("ZQX-SENTINEL-EXC", err)

    def run_failing(self, flags: list[str]) -> tuple[int, str]:
        secret = "Subject: ZQX-SENTINEL-EXC wire money"
        err = io.StringIO()
        root = logging.getLogger()
        saved, root.handlers = root.handlers, []
        boom = mock.patch.object(cli, "cmd_gmail_check", side_effect=ValueError(secret))
        try:
            with boom, redirect_stderr(err):
                code = cli.main([*flags, "gmail", "check"])
        finally:
            root.handlers = saved
        return code, err.getvalue()

    def test_proton_is_marked_as_needing_a_paid_plan_in_every_help(self) -> None:
        parser = build_parser()
        for path in (
            ["proton"],
            ["proton", "pin-cert"],
            ["proton", "check"],
            ["fetch", "proton"],
            ["digest", "newsletters"],
        ):
            with self.subTest(path=path):
                text = subparser_for(parser, path).format_help()
                self.assertIn(
                    "needs a paid Proton plan (Bridge)", " ".join(text.split())
                )


def subparser_for(parser, path):
    import argparse

    for name in path:
        action = next(
            a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
        )
        parser = action.choices[name]
    return parser


def subcommand_paths(parser) -> list[list[str]]:
    """Every leaf command path in the parser, e.g. ['fetch', 'gmail']."""
    import argparse

    paths: list[list[str]] = []

    pending = [(parser, [])]
    while pending:
        current, prefix = pending.pop(0)
        subs = [
            a for a in current._actions if isinstance(a, argparse._SubParsersAction)
        ]
        if not subs:
            paths.append(prefix)
            continue
        pending.extend(
            (child, [*prefix, name]) for name, child in subs[0].choices.items()
        )

    return paths


DOCUMENTED_OPTION_CASES = [
    ["fetch", "gmail", "--query", "in:inbox", "--max", "3"],
    [
        "fetch",
        "proton",
        "--folder",
        "INBOX",
        "--since",
        "1d",
        "--max",
        "3",
        "--newsletters-only",
    ],
    [
        "digest",
        "newsletters",
        "--source",
        "proton",
        "--since",
        "1d",
        "--deliver",
        "matrix",
    ],
    [
        "todos",
        "gmail",
        "--since-state",
        "--sink",
        "queue",
        "--deliver",
        "matrix",
    ],
    ["todos", "gmail", "--sink", "remindctl-ssh", "--ssh-host", "mac"],
    ["todos", "gmail", "--sink", "none"],
    ["drain-queue", "--sink", "remindctl-ssh"],
    [
        "digest",
        "newsletters",
        "--source",
        "gmail",
        "--label",
        "Newsletters",
        "--detail",
    ],
    ["digest", "newsletters", "--source", "gmail", "--query", "label:news"],
    ["fetch", "gmail", "--format", "glance"],
    ["serve-queue", "--port", "8787"],
    ["queue", "token-show"],
    ["gmail", "auth-code", "-"],
    ["gmail", "auth-code", "--account", "work", "-"],
    [
        "gmail",
        "auth-url",
        "--account",
        "work",
        "--gmail-only",
        "--login-hint",
        "a@b.example",
    ],
    ["gmail", "check", "--account", "all"],
    ["gmail", "important", "--days", "3", "--account", "all"],
    ["fetch", "gmail", "--account", "work"],
    ["google", "auth", "--account", "personal", "--listen"],
    [
        "google",
        "auth",
        "--account",
        "work",
        "--listen",
        "--port",
        "9000",
        "--no-open",
    ],
    ["google", "check", "--account", "all"],
    ["calendar", "today", "--account", "all", "--json"],
    ["calendar", "upcoming", "--hours", "6"],
    ["calendar", "find", "dentist", "--days", "30", "--account", "all"],
    [
        "calendar",
        "add",
        "--title",
        "X",
        "--start",
        "2026-12-04T17:00",
        "--minutes",
        "60",
        "--dry-run",
    ],
    [
        "calendar",
        "add",
        "--title",
        "X",
        "--start",
        "2026-12-04T17:00",
        "--end",
        "2026-12-04T18:00",
        "--reminder-minutes",
        "15",
        "--description",
        "d",
        "--force",
    ],
]


class HelpTests(IsolatedCase):
    def test_every_command_has_working_help_under_isolated_mode(self) -> None:
        for path in subcommand_paths(build_parser()):
            with self.subTest(command=" ".join(path)):
                result = subprocess.run(
                    [sys.executable, "-I", str(JOB_DIR / "iris-mail"), *path, "--help"],
                    capture_output=True, text=True, timeout=60, check=False,
                )  # fmt: skip
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage: iris-mail " + " ".join(path), result.stdout)

    def test_the_command_set_is_exactly_the_documented_one(self) -> None:
        paths = {" ".join(p) for p in subcommand_paths(build_parser())}
        self.assertEqual(
            paths,
            {
                "gmail auth-url", "gmail auth-code", "gmail check", "gmail important", "google auth", "google check",
                "calendar today", "calendar upcoming", "calendar find", "calendar add",
                "proton pin-cert", "proton check",
                "fetch gmail", "fetch proton", "digest newsletters", "todos gmail", "drain-queue",
                "serve-queue", "queue token-show", "queue token-rotate",
            },
        )  # fmt: skip

    def test_documented_options_parse(self) -> None:
        for argv in DOCUMENTED_OPTION_CASES:
            with self.subTest(argv=argv):
                build_parser().parse_args(argv)
