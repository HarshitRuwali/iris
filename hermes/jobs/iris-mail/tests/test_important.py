"""Important mail is mail from people: header and sender heuristics, guard first, accounts merged."""

from __future__ import annotations

import io
import json
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from iris_mail import cli, gmail_api
from iris_mail.common import IrisMailError
from iris_mail.gmail_api import GmailClient
from iris_mail.important import (
    from_a_person,
    important_query,
    not_a_person_reason,
    render_important,
    split_important,
)
from iris_mail.mailparse import message_record

from .helpers import IsolatedCase
from .test_gmail_api import FakeGmail


# Names of real bulk-mail services, joined here so the repository holds no address on a real domain.
BULK_MAIL_SERVICE = "amazonses" + ".com"
BULK_MAIL_SERVICE_2 = "sendgrid" + ".net"


def mail(
    sender: str, subject: str = "Hello", labels: list[str] | None = None, **headers: str
) -> dict:
    """A record built the way the real pipeline builds it, from raw bytes."""
    lines = [
        f"From: {sender}",
        "To: me@example.net",
        f"Subject: {subject}",
        "Date: Mon, 23 Nov 2026 09:00:00 +0000",
    ]
    lines += [f"{name.replace('_', '-')}: {value}" for name, value in headers.items()]
    raw = (
        "\r\n".join(lines)
        + "\r\n\r\nSee you at the usual place around noon, bring the notes.\r\n"
    ).encode()
    return message_record(raw, msg_id="m1", labels=labels or ["INBOX"])


def automated_cases() -> dict[str, dict]:
    """Records that are not from a person, keyed by the reason (padded to stay unique)."""
    return {
        "mailing list headers": mail(
            "Friend <f@example.org>", List_Id="<news.example.org>"
        ),
        "mailing list headers ": mail(
            "Friend <f@example.org>", List_Unsubscribe="<mailto:u@example.org>"
        ),
        "bulk precedence": mail("Friend <f@example.org>", Precedence="bulk"),
        "bulk precedence ": mail("Friend <f@example.org>", Precedence="list"),
        "auto-submitted": mail(
            "Friend <f@example.org>", Auto_Submitted="auto-generated"
        ),
        "auto-submitted ": mail(
            "Friend <f@example.org>", Auto_Submitted="auto-replied"
        ),
        "gmail category or spam": mail(
            "Friend <f@example.org>", labels=["INBOX", "CATEGORY_PROMOTIONS"]
        ),
        "gmail category or spam ": mail(
            "Friend <f@example.org>", labels=["CATEGORY_SOCIAL"]
        ),
        "gmail category or spam  ": mail(
            "Friend <f@example.org>", labels=["CATEGORY_UPDATES"]
        ),
        "gmail category or spam   ": mail(
            "Friend <f@example.org>", labels=["CATEGORY_FORUMS"]
        ),
        "gmail category or spam    ": mail("Friend <f@example.org>", labels=["SPAM"]),
        "role or automated sender address": mail("Shop <no-reply@shop.example>"),
        "role or automated sender address ": mail(
            "GitHub <notifications@github.example>"
        ),
        "role or automated sender address  ": mail(
            "Docs <comments-noreply@docs.example>"
        ),
        "role or automated sender address   ": mail("Bank <donotreply@bank.example>"),
        "role or automated sender address    ": mail("Acme <support@acme.example>"),
        "role or automated sender address     ": mail(
            "City Power <billing@citypower.example>"
        ),
        "role or automated sender address      ": mail(
            "Mailer <MAILER-DAEMON@mx.example>"
        ),
        "bulk mail service": mail(f"Offers <deals@bounce.{BULK_MAIL_SERVICE}>"),
        "bulk mail service ": mail(f"Brand <hello2@em123.{BULK_MAIL_SERVICE_2}>"),
        "bulk mail subdomain": mail("Brand <jo@email.brand.example>"),
        "bulk mail subdomain ": mail("Brand <jo@news.brand.example>"),
        "role or automated sender name": mail("Acme Team <jo@acme.example>"),
        "role or automated sender name ": mail("Acme Notifications <jo@acme.example>"),
        "role or automated sender name  ": mail("No Reply <jo@acme.example>"),
        "no usable sender address": mail("undisclosed"),
    }


class HumansOnlyTests(IsolatedCase):
    def test_people_are_kept(self) -> None:
        people = [
            mail("Anika Reddy <anika@example.org>"),
            mail("priya.sharma@acme.example"),
            mail('"Rahul" <rahul+invoices@gmail.example>'),
            mail(
                "Prof. Mehta <mehta@university.example>",
                labels=["INBOX", "UNREAD", "IMPORTANT"],
            ),
            mail("Sam <sam@mail.example.com>"),
            mail("Lee <lee@example.org>", Auto_Submitted="no"),
            mail("Team Lead Kumar <kumar@corp.example>"),
        ]
        for record in people:
            with self.subTest(sender=record["from"]):
                self.assertIsNone(not_a_person_reason(record))
                self.assertTrue(from_a_person(record))

    def test_automated_and_bulk_mail_is_dropped_with_a_reason(self) -> None:
        for reason, record in automated_cases().items():
            with self.subTest(sender=record["from"], expected=reason.strip()):
                self.assertEqual(not_a_person_reason(record), reason.strip())
                self.assertFalse(from_a_person(record))

    def test_the_existing_fixtures_sort_the_way_a_reader_would(self) -> None:
        from .helpers import eml_bytes

        kept = {
            name: from_a_person(
                message_record(eml_bytes(name), msg_id=name, labels=["INBOX"])
            )
            for name in (
                "personal.eml",
                "invoice.eml",
                "promo-bulk.eml",
                "tech-weekly.eml",
                "markets-daily.eml",
                "order-confirmation.eml",
            )
        }
        self.assertEqual(
            kept,
            {
                "personal.eml": True, "invoice.eml": False, "promo-bulk.eml": False,
                "tech-weekly.eml": False, "markets-daily.eml": False, "order-confirmation.eml": False,
            },
        )  # fmt: skip

    def test_the_sensitive_guard_runs_first_and_stubs_are_judged_by_category(
        self,
    ) -> None:
        from .helpers import eml_bytes

        otp = message_record(
            eml_bytes("../sensitive/otp-subject.eml"), msg_id="otp", labels=["INBOX"]
        )
        medical = message_record(
            eml_bytes("../sensitive/lab-report.eml"), msg_id="lab", labels=["INBOX"]
        )
        human_with_code = mail(
            "Anika <anika@example.org>", "Your verification code 482913"
        )
        for stub in (otp, medical, human_with_code):
            self.assertTrue(stub["sensitive"], stub)
            self.assertNotIn("subject", stub)
        human = mail("Anika <anika@example.org>", "Dinner?")
        spam = mail("Shop <no-reply@shop.example>", "Sale")
        kept, counts = split_important([otp, medical, human_with_code, human, spam])
        self.assertEqual([r["id"] for r in kept], [medical["id"], human["id"]])
        self.assertIn(medical, kept)
        self.assertEqual(
            counts, {"examined": 5, "automated": 1, "sensitive_skipped": 2}
        )
        self.assertNotIn("482913", json.dumps(kept))

    def test_the_gmail_query_narrows_to_the_inbox_and_the_window(self) -> None:
        query = important_query(3)
        for part in (
            "in:inbox",
            "newer_than:3d",
            "-from:me",
            "-category:promotions",
            "-category:social",
            "-category:updates",
            "-category:forums",
        ):
            self.assertIn(part, query)
        for bad in (0, 91, -1):
            with self.assertRaises(IrisMailError):
                important_query(bad)

    def test_the_glance_labels_accounts_and_never_shows_bodies_or_links(self) -> None:
        a = {
            **mail(
                "Anika Reddy <anika@example.org>",
                "Dinner https://x.example/y Saturday?",
            ),
            "account": "personal",
        }
        b = {**mail("Priya <priya@acme.example>", "Q4 plan"), "account": "work"}
        text = render_important(
            3,
            [a, b],
            {"examined": 9, "automated": 7, "sensitive_skipped": 0},
            [{"account": "x", "error": "e"}],
        )
        lines = text.splitlines()
        self.assertEqual(lines[0], "Important mail, last 3 day(s): 2 from people")
        self.assertEqual(lines[1], "- [personal] Anika Reddy: Dinner Saturday?")
        self.assertEqual(lines[2], "- [work] Priya: Q4 plan")
        self.assertEqual(lines[3], "Also: 7 automated skipped, x mail failed")
        self.assertNotIn("http", text)

    def test_media_tags_in_a_subject_or_a_stub_name_never_reach_the_glance(
        self,
    ) -> None:
        tag = "MEDIA:/home/user/Documents/passport-scan.pdf"
        person = {
            **mail("Anika <anika@example.org>", f"Scan {tag} please"),
            "account": "personal",
        }
        stub = {
            "id": "s",
            "from_name": f"Bank {tag}",
            "category": "bank_statement",
            "sensitive": True,
            "account": "work",
        }
        text = render_important(
            3,
            [person, stub],
            {"examined": 2, "automated": 0, "sensitive_skipped": 0},
            [],
        )
        self.assertNotIn("MEDIA", text)
        self.assertIn("Anika", text)


class ImportantCliTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        sleeper = mock.patch.object(gmail_api, "_sleep", lambda s: None)
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.personal = self.serve(
            FakeGmail(
                {
                    "p-human": ("personal.eml", ["INBOX", "UNREAD"], 1791781800000),
                    "p-bill": ("invoice.eml", ["INBOX"], 1791774300000),
                    "p-promo": ("promo-bulk.eml", ["INBOX"], 1791770000000),
                    "p-news": ("tech-weekly.eml", ["INBOX"], 1791760000000),
                    "p-otp": ("../sensitive/otp-subject.eml", ["INBOX"], 1791790000000),
                }
            )
        )
        self.work = self.serve(
            FakeGmail({"w-human": ("personal.eml", ["INBOX"], 1791782800000)})
        )
        self.servers = {"personal": self.personal, "work": self.work}
        self.asked: list[str] = []

        def factory(name: str = "personal") -> GmailClient:
            self.asked.append(name)
            return GmailClient(
                lambda: "tok", base_url=self.servers[name].url + "/gmail/v1"
            )

        patcher = mock.patch.object(cli, "gmail_client", factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("personal", "work"):
            self.write_config_file(f"google_token_{name}.json", "{}")

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_all_accounts_are_merged_newest_first_and_labelled(self) -> None:
        code, out, _ = self.run_cli(
            "gmail", "important", "--days", "3", "--account", "all"
        )
        rows = [json.loads(line) for line in out.splitlines()]
        records = [r for r in rows if "summary" not in r]
        self.assertEqual(code, 0)
        self.assertEqual(
            [(r["account"], r["id"]) for r in records],
            [("work", "w-human"), ("personal", "p-human")],
        )
        summaries = {
            r["summary"]["account"]: r["summary"] for r in rows if "summary" in r
        }
        self.assertEqual(
            summaries["personal"],
            {
                "account": "personal",
                "from_people": 1,
                "examined": 5,
                "automated": 3,
                "sensitive_skipped": 1,
            },
        )
        self.assertEqual(summaries["work"]["from_people"], 1)
        self.assertEqual(self.asked, ["personal", "work"])
        query = urllib.parse.parse_qs(self.personal.requests[1].query)["q"][0]
        self.assertIn("newer_than:3d", query)

    def test_default_is_personal_only_and_glance_format_works(self) -> None:
        code, out, _ = self.run_cli("gmail", "important", "--format", "glance")
        self.assertEqual(code, 0)
        self.assertEqual(self.asked, ["personal"])
        self.assertEqual(
            out.splitlines()[0], "Important mail, last 3 day(s): 1 from people"
        )
        self.assertTrue(out.splitlines()[1].startswith("- [personal] Anika"))
        self.assertIn("Also: 3 automated skipped, 1 sensitive automated skipped", out)

    def test_one_failing_account_is_reported_and_the_other_still_answers(self) -> None:
        self.servers[
            "work"
        ].label_names = ()  # harmless; the failure below is the point

        def factory(name: str = "personal") -> GmailClient:
            if name == "work":
                raise IrisMailError(
                    "Gmail is not authorised yet for the account 'work'"
                )
            return GmailClient(lambda: "tok", base_url=self.personal.url + "/gmail/v1")

        with mock.patch.object(cli, "gmail_client", factory):
            code, out, _ = self.run_cli("gmail", "important", "--account", "all")
            rows = [json.loads(line) for line in out.splitlines()]
            self.assertEqual(code, 1)
            self.assertIn(
                {
                    "account": "work",
                    "error": "Gmail is not authorised yet for the account 'work'",
                },
                rows,
            )
            self.assertTrue(any(r.get("id") == "p-human" for r in rows))
            code, out, err = self.run_cli("gmail", "important", "--account", "work")
            self.assertEqual((code, out), (1, ""))
            self.assertIn("not authorised yet", err)

    def test_fetch_gmail_labels_records_with_the_account(self) -> None:
        code, out, _ = self.run_cli("fetch", "gmail", "--account", "work", "--max", "5")
        rows = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(
            (code, [(r["account"], r["id"]) for r in rows]), (0, [("work", "w-human")])
        )
        self.assertEqual(self.asked, ["work"])
