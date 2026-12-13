"""The sensitive-mail guard: what it catches, what it keeps, and that it cannot be switched off."""

from __future__ import annotations

import argparse
import importlib
import json
import pkgutil
import re
import unittest
from unittest import mock

import iris_mail
from iris_mail import mailparse
from iris_mail.cli import build_parser
from iris_mail.mailparse import message_record, sender_label
from iris_mail.sensitive import (
    ACTION_TITLES,
    CATEGORIES,
    MAX_SCAN_CHARS,
    RULES,
    Parts,
    ScanLimitExceeded,
    action_title,
    classify_parts,
    luhn_valid,
    make_parts,
    mention,
    noun,
    phrase,
)

from .helpers import EML_DIR, FIXTURES, JOB_DIR, eml_bytes

SENSITIVE_DIR = FIXTURES / "sensitive"
SENTINEL = re.compile(r"ZQX-SENTINEL-[A-Z0-9]+")

EXPECTED = {
    "otp-subject": ("otp", "Acme Login"),
    "otp-bank": ("otp", "HDFC Bank"),
    "reset-link": ("password_reset", "Acme Accounts"),
    "security-alert": ("security_alert", "Acme Security"),
    "bank-debit": ("bank_transaction", "ICICI Bank"),
    "card-statement": ("bank_statement", "Acme Card"),
    "card-number": ("financial_account", "Anika Reddy"),
    "pan": ("government_id", "Ravi Kumar"),
    "aadhaar": ("government_id", "Ravi Kumar"),
    "iban": ("financial_account", "Lena Fischer"),
    "payslip": ("salary_slip", "Acme HR"),
    "tax-notice": ("tax_document", "Tax Desk"),
    "lab-report": ("medical", "CityLabs"),
    "legal-notice": ("legal", "Mehta Associates"),
}


def sensitive_bytes(name: str) -> bytes:
    return (SENSITIVE_DIR / f"{name}.eml").read_bytes()


def parts(
    sender: str = "", subject: str = "", body: str = "", labels: str = ""
) -> Parts:
    return make_parts(sender, subject, body, labels)


class FixtureTests(unittest.TestCase):
    def test_every_fixture_category_is_caught(self) -> None:
        self.assertEqual({p.stem for p in SENSITIVE_DIR.glob("*.eml")}, set(EXPECTED))
        for name, (category, _) in EXPECTED.items():
            with self.subTest(fixture=name):
                self.assertEqual(
                    message_record(sensitive_bytes(name), msg_id=name).get("category"),
                    category,
                )

    def test_the_fixtures_cover_every_category_the_guard_can_return(self) -> None:
        returned = {c for c, _ in EXPECTED.values()}
        self.assertEqual(returned | {"unclassified"}, set(CATEGORIES))

    def test_a_sensitive_message_becomes_a_stub_with_no_content_at_all(self) -> None:
        for name, (category, sender) in EXPECTED.items():
            with self.subTest(fixture=name):
                self.assert_stub(name, category, sender)

    def assert_stub(self, name: str, category: str, sender: str) -> None:
        raw = sensitive_bytes(name)
        self.assertRegex(raw.decode(), SENTINEL, "fixture must carry a sentinel")
        stub = message_record(
            raw,
            msg_id=f"id-{name}",
            thread_id="t1",
            labels=["INBOX"],
            snippet="snippet ZQX-SENTINEL-SNIP",
        )
        expected = {
            "id": f"id-{name}",
            "from_name": sender,
            "category": category,
            "sensitive": True,
        }
        self.assertEqual(stub, expected)
        self.assertNotRegex(json.dumps(stub), SENTINEL)
        for key in (
            "subject",
            "snippet",
            "body",
            "to",
            "date",
            "attachments",
            "labels",
            "message_id",
            "threadId",
        ):
            self.assertNotIn(key, stub)

    def test_ordinary_mail_is_untouched(self) -> None:
        for path in sorted(EML_DIR.glob("*.eml")):
            with self.subTest(fixture=path.stem):
                record = message_record(path.read_bytes(), msg_id=path.stem)
                self.assertNotIn("sensitive", record)
                self.assertIn("body", record)

    def test_a_sender_without_a_display_name_is_shown_by_domain(self) -> None:
        self.assertEqual(sender_label("alerts@hdfcbank.example"), "hdfcbank.example")
        self.assertEqual(sender_label('"Acme  Login" <a@b.example>'), "Acme Login")
        self.assertEqual(sender_label(""), "an unknown sender")
        self.assertLessEqual(len(sender_label("X" * 200 + " <a@b.example>")), 60)


class RuleTests(unittest.TestCase):
    def test_luhn(self) -> None:
        self.assertTrue(luhn_valid("4111111111111111"))
        self.assertTrue(luhn_valid("5500005555555559"))
        self.assertFalse(luhn_valid("4111111111111112"))

    def test_card_numbers_need_a_valid_luhn_checksum(self) -> None:
        self.assertEqual(
            classify_parts(parts(body="card 4111 1111 1111 1111 ok")),
            "financial_account",
        )
        self.assertEqual(
            classify_parts(parts(body="card 4111-1111-1111-1111 ok")),
            "financial_account",
        )
        self.assertEqual(
            classify_parts(parts(body="card 5500005555555559")), "financial_account"
        )
        self.assertIsNone(classify_parts(parts(body="tracking 4111 1111 1111 1112")))
        self.assertIsNone(classify_parts(parts(body="call 080 4111 1111")))

    def test_iban_needs_a_valid_checksum(self) -> None:
        self.assertEqual(
            classify_parts(parts(body="IBAN GB82 WEST 1234 5698 7654 32")),
            "financial_account",
        )
        self.assertIsNone(
            classify_parts(parts(body="IBAN GB82 WEST 1234 5698 7654 33"))
        )

    def test_indian_and_us_identifiers(self) -> None:
        self.assertEqual(classify_parts(parts(body="PAN ABCDE1234F")), "government_id")
        self.assertEqual(
            classify_parts(parts(body="Aadhaar 2345 6789 0123")), "government_id"
        )
        self.assertEqual(
            classify_parts(parts(body="uid 2345-6789-0123.")), "government_id"
        )
        self.assertEqual(classify_parts(parts(body="ssn 123-45-6789")), "government_id")
        self.assertEqual(
            classify_parts(parts(body="passport no. K1234567 expires 2030")),
            "government_id",
        )
        self.assertEqual(
            classify_parts(parts(body="IFSC HDFC0001234")), "financial_account"
        )

    def test_identifier_lookalikes_are_not_flagged(self) -> None:
        for body in (
            "PAN ABCDE12345",
            "order 1234 5678 9012",
            "year 2026 sale",
            "ssn 000-12-3456",
            "AB1234",
            "Invoice 123456789012",
        ):
            with self.subTest(body=body):
                self.assertIsNone(classify_parts(parts(body=body)))

    def test_one_time_codes(self) -> None:
        cases = [
            ("subject", parts(subject="Your verification code")),
            ("subject digits", parts(subject="483920 is your Acme code")),
            ("body otp", parts(body="Your OTP is 483920.")),
            ("body otp far", parts(body="OTP for txn of Rs 500 at ACME is 774411")),
            ("body code", parts(body="Your sign-in code: 482913")),
            ("body pin", parts(body="Your UPI PIN 4821 was changed")),
            ("reverse", parts(body="123456 is your login code")),
            ("2fa", parts(subject="2FA enabled on your account")),
        ]
        for label, case in cases:
            with self.subTest(label):
                self.assertEqual(classify_parts(case), "otp")

    def test_codes_in_shipping_addresses_and_promos_are_not_otps(self) -> None:
        for body in (
            "Deliver to Bengaluru, PIN Code: 560034",
            "Address: Pune PIN 411001",
            "zip code 94107",
            "Use code FLASH60 at checkout",
            "postal code 560034",
        ):
            with self.subTest(body=body):
                self.assertIsNone(classify_parts(parts(body=body)))
        self.assertIsNone(classify_parts(parts(subject="2026 is your year to shine")))

    def test_password_reset_links_in_html_source_count(self) -> None:
        html = '<a href="https://x.example/account/reset-password?token=abc">Go</a>'
        self.assertEqual(classify_parts(parts(body=html)), "password_reset")
        self.assertEqual(
            classify_parts(parts(subject="Reset your password")), "password_reset"
        )
        self.assertEqual(
            classify_parts(parts(subject="Your magic link")), "password_reset"
        )

    def test_senders_and_labels_are_signals(self) -> None:
        self.assertEqual(
            classify_parts(
                parts(sender="Statements <noreply@hdfcbank.example>", subject="Hello")
            ),
            "financial_account",
        )
        self.assertEqual(
            classify_parts(
                parts(sender="no-reply@accounts.google.com", subject="hello")
            ),
            "security_alert",
        )
        self.assertEqual(
            classify_parts(parts(labels="INBOX\nBanking")), "financial_account"
        )
        self.assertEqual(
            classify_parts(
                parts(sender="Apollo Pharmacy <orders@apollopharmacy.example>")
            ),
            "medical",
        )
        self.assertIsNone(
            classify_parts(parts(sender="Citizen Weekly <news@citizen.example>"))
        )

    def test_specific_categories_win_over_the_bank_catch_all(self) -> None:
        otp = parts(sender="HDFC <alerts@hdfcbank.example>", body="OTP is 774411")
        self.assertEqual(classify_parts(otp), "otp")
        self.assertEqual(
            classify_parts(
                parts(
                    sender="HDFC <alerts@hdfcbank.example>", subject="Your e-statement"
                )
            ),
            "bank_statement",
        )

    def test_utility_bills_and_newsletters_stay_readable(self) -> None:
        bill = parts(
            "City Power <billing@citypower.example>",
            "Your October electricity bill is ready",
            "Amount due: Rs 2,340.00 Due date: 20 October 2026",
        )
        self.assertIsNone(classify_parts(bill))
        news = parts(
            "Market Brief <hello@marketbrief.example>",
            "RBI holds rates, UPI volumes hit a record",
            "The repo rate stays at 5.50 percent.",
        )
        self.assertIsNone(classify_parts(news))

    def test_the_table_is_consistent(self) -> None:
        self.assertEqual(RULES[0].category, "otp", "one-time codes are checked first")
        self.assertEqual(
            {r.category for r in RULES}, set(CATEGORIES) - {"unclassified"}
        )
        self.assertTrue(set(ACTION_TITLES) <= set(CATEGORIES))
        self.assertEqual(
            set(ACTION_TITLES), {"bank_statement", "tax_document", "legal"}
        )
        for category in CATEGORIES:
            self.assertTrue(phrase(category) and noun(category))


def module_patterns() -> list[tuple[str, re.Pattern[str]]]:
    """Every compiled pattern iris-mail has: the rule fields and each module-level regex."""
    found = [
        (f"RULES[{rule.category}].{field}", pattern)
        for rule in RULES
        for field, pattern in rule._asdict().items()
        if isinstance(pattern, re.Pattern)
    ]
    for module in pkgutil.iter_modules(iris_mail.__path__):
        loaded = importlib.import_module(f"iris_mail.{module.name}")
        found += [
            (f"{module.name}.{name}", value)
            for name, value in vars(loaded).items()
            if isinstance(value, re.Pattern)
        ]
    return found


# An even run of backslashes (a literal backslash) followed by a letter that was meant as a class.
DOUBLED_CLASS = re.compile(r"(?<!\\)(?:\\\\)+[bBdDsSwW]")


TAX_ATTACHMENTS = (
    "TDS_Q2_2025.pdf",
    "ITR-V_2025.pdf",
    "itr2.pdf",
    "ITR_2025.pdf",
    "Form26AS.pdf",
)


class AttachmentRuleTests(unittest.TestCase):
    """The attachment pattern alone (no subject, body or sender signal) decides these."""

    @staticmethod
    def category(name: str) -> str | None:
        return classify_parts(
            make_parts("A <a@x.example>", "Hello", "hi", attachments=name)
        )

    def test_tax_file_names_are_caught_by_the_attachment_rule(self) -> None:
        for name in TAX_ATTACHMENTS:
            with self.subTest(name):
                self.assertEqual(self.category(name), "tax_document")

    def test_words_that_merely_contain_itr_or_tds_are_not(self) -> None:
        for name in ("altitude.pdf", "outdsource.pdf", "Fitrah_notes.pdf"):
            with self.subTest(name):
                self.assertIsNone(self.category(name))


class PatternHygieneTests(unittest.TestCase):
    def test_no_pattern_has_a_doubled_backslash_before_a_class_letter(self) -> None:
        patterns = module_patterns()
        self.assertGreater(len(patterns), len(RULES))
        for name, pattern in patterns:
            with self.subTest(name):
                self.assertIsNone(DOUBLED_CLASS.search(pattern.pattern), name)

    def test_the_hygiene_check_catches_the_mistake(self) -> None:
        self.assertTrue(DOUBLED_CLASS.search(r"\\bitr\\b"))
        self.assertIsNone(DOUBLED_CLASS.search(r"\bitr\b"))
        self.assertIsNone(DOUBLED_CLASS.search(r"[^\x00-\x1f\"\\]{1,200}"))


class GuardBehaviourTests(unittest.TestCase):
    def test_obfuscation_with_invisible_characters_does_not_help(self) -> None:
        zwsp = chr(0x200B)
        body = f"Your O{zwsp}T{zwsp}P is 4{zwsp}83920".replace(
            f"4{zwsp}83920", "483920"
        )
        raw = f"From: a@b.example\nSubject: hi\n\n{body}\n".encode()
        self.assertEqual(message_record(raw, msg_id="x")["category"], "otp")

    def test_code_split_across_html_tags_is_found(self) -> None:
        raw = b"From: a@b.example\nSubject: hello\nContent-Type: text/html\n\n<p>Your verification <b>code</b>: <i>123456</i></p>\n"
        self.assertEqual(message_record(raw, msg_id="x")["category"], "otp")

    def test_the_gmail_snippet_and_labels_are_judged_too(self) -> None:
        raw = b"From: a@b.example\nSubject: hello\n\nplease see below\n"
        self.assertTrue(
            message_record(raw, msg_id="x", snippet="Your OTP is 123456")["sensitive"]
        )
        self.assertTrue(
            message_record(raw, msg_id="x", labels=["Banking"])["sensitive"]
        )
        self.assertNotIn("sensitive", message_record(raw, msg_id="x", labels=["INBOX"]))

    def test_an_attachment_name_can_make_a_message_sensitive(self) -> None:
        self.assertEqual(
            message_record(sensitive_bytes("payslip"), msg_id="x")["category"],
            "salary_slip",
        )
        raw = (
            b"From: hr@acme.example\nSubject: Documents\nMIME-Version: 1.0\n"
            b'Content-Type: multipart/mixed; boundary="b"\n\n--b\nContent-Type: text/plain\n\nsee attached\n'
            b'--b\nContent-Type: application/pdf; name="payslip-oct.pdf"\nContent-Disposition: attachment; filename="payslip-oct.pdf"\n'
            b"Content-Transfer-Encoding: base64\n\nJVBERg==\n--b--\n"
        )
        self.assertEqual(message_record(raw, msg_id="x")["category"], "salary_slip")

    def test_the_guard_fails_closed(self) -> None:
        with mock.patch.object(
            mailparse, "classify_parts", side_effect=RuntimeError("ZQX-SENTINEL-BOOM")
        ):
            stub = message_record(eml_bytes("personal.eml"), msg_id="x")
        self.assertEqual(stub["category"], "unclassified")
        self.assertTrue(stub["sensitive"])
        self.assertNotIn("body", stub)

    def test_a_failing_check_logs_only_the_exception_type(self) -> None:
        with (
            mock.patch.object(
                mailparse,
                "classify_parts",
                side_effect=RuntimeError("ZQX-SENTINEL-BOOM"),
            ),
            self.assertLogs("iris_mail", level="DEBUG") as logs,
        ):
            message_record(eml_bytes("personal.eml"), msg_id="x")
        text = "\n".join(logs.output)
        self.assertIn("RuntimeError", text)
        self.assertNotIn("ZQX-SENTINEL", text)

    def test_messages_too_large_to_scan_completely_are_sensitive_not_half_scanned(
        self,
    ) -> None:
        huge = "filler " * 400_000
        stub = message_record(raw_mail(body=huge), msg_id="x")
        self.assertEqual((stub["category"], stub["sensitive"]), ("unclassified", True))
        self.assertNotIn("body", stub)

    def test_make_parts_itself_refuses_an_oversized_scan(self) -> None:
        with self.assertRaises(ScanLimitExceeded):
            make_parts("", "", "x" * (MAX_SCAN_CHARS + 1))
        with self.assertRaises(ScanLimitExceeded):
            make_parts("", "s" * (MAX_SCAN_CHARS + 1), "")
        make_parts("", "", "x" * 1000)

    def test_a_large_message_below_the_limit_is_scanned_to_the_end(self) -> None:
        body = "filler " * 150_000 + "Your OTP is 482913"
        self.assertEqual(
            message_record(raw_mail(body=body), msg_id="x")["category"], "otp"
        )

    def test_mentions_say_only_the_kind_and_the_sender(self) -> None:
        stub = {
            "id": "1",
            "from_name": "Acme Login",
            "category": "otp",
            "sensitive": True,
        }
        self.assertEqual(mention(stub), "a one-time code from Acme Login")
        self.assertEqual(
            mention({**stub, "category": "bank_statement", "from_name": "HDFC Bank"}),
            "a bank statement from HDFC Bank",
        )
        self.assertEqual(
            action_title(
                {**stub, "category": "bank_statement", "from_name": "HDFC Bank"}
            ),
            "Review statement from HDFC Bank",
        )
        self.assertIsNone(action_title(stub))
        self.assertIsNone(action_title({**stub, "category": "medical"}))


def raw_mail(
    subject: str = "Hello",
    body: str = "hi",
    sender: str = "Anika <anika@example.org>",
    html: bool = False,
    attach: str | None = None,
    headers: str = "",
) -> bytes:
    """A small RFC 822 message, optionally HTML and optionally with a named attachment."""
    kind = "text/html" if html else "text/plain"
    head = f"From: {sender}\nTo: owner@example.net\nSubject: {subject}\n{headers}MIME-Version: 1.0\n"
    if attach is None:
        return (head + f'Content-Type: {kind}; charset="utf-8"\n\n{body}\n').encode()
    parts = (
        f'Content-Type: multipart/mixed; boundary="b"\n\n--b\nContent-Type: {kind}; charset="utf-8"\n\n{body}\n'
        f'--b\nContent-Type: application/pdf; name="{attach}"\nContent-Disposition: attachment; filename="{attach}"\n'
        "Content-Transfer-Encoding: base64\n\nJVBERg==\n--b--\n"
    )
    return (head + parts).encode()


NBSP = chr(0xA0)
NEAR_MISSES: dict[str, tuple[dict[str, object], str]] = {
    "otp after a huge inline image": (
        {
            "html": True,
            "body": '<img src="data:image/png;base64,'
            + "A" * 210_000
            + '"><p>Your OTP is 482913</p>',
        },
        "otp",
    ),
    "otp after 205k spaces": ({"body": " " * 205_000 + "Your OTP is 482913"}, "otp"),
    "card with double spaces": (
        {"body": "my card 4111  1111  1111  1111"},
        "financial_account",
    ),
    "card with non-breaking spaces": (
        {"body": f"card 4111{NBSP}1111{NBSP}1111{NBSP}1111"},
        "financial_account",
    ),
    "card with tabs": ({"body": "card 4111\t1111\t1111\t1111"}, "financial_account"),
    "aadhaar with non-breaking spaces": (
        {"body": f"Aadhaar 2345{NBSP}6789{NBSP}0123"},
        "government_id",
    ),
    "aadhaar as 12 digits": ({"body": "Aadhaar: 234567890123"}, "government_id"),
    "ssn with spaces": ({"body": "SSN 123 45 6789"}, "government_id"),
    "code on its own line": (
        {"subject": "Sign in to Acme", "body": "Your one-time code:\n\n482913"},
        "otp",
    ),
    "code in its own table cell": (
        {
            "html": True,
            "body": '<table><tr><td style="font-size:20px">Your one-time code:</td></tr>'
            '<tr><td style="font-weight:bold">482913</td></tr></table>',
        },
        "otp",
    ),
    "alphanumeric code": ({"body": "Your verification code: K7Q-4ZP"}, "otp"),
    "spanish": ({"body": "Tu código de verificación es 482913"}, "otp"),
    "german": ({"body": "Ihr Bestätigungscode lautet 482913"}, "otp"),
    "hindi": ({"body": "आपका सत्यापन कोड 482913 है"}, "otp"),
    "use code to verify": ({"body": "Use 482913 to verify your account"}, "otp"),
    "code in the subject only": (
        {"subject": "Your Zoom code: 482913", "body": "see you soon"},
        "otp",
    ),
    "pan in the subject": (
        {"subject": "Your e-PAN ABCDE1234F is ready"},
        "government_id",
    ),
    "card in the subject": (
        {"subject": "Card 4111 1111 1111 1111 added to Apple Pay"},
        "financial_account",
    ),
    "card number in a header": (
        {"headers": "Message-ID: <4111111111111111@x.example>\n"},
        "financial_account",
    ),
    "payslip attachment with underscores": (
        {"attach": "Payslip_Oct2026.pdf"},
        "salary_slip",
    ),
    "form 16 attachment": ({"attach": "Form16_ABCDE1234F.pdf"}, "salary_slip"),
    "statement attachment, generic subject": (
        {"attach": "AcctStatement_XX1234_Sep2026.pdf"},
        "bank_statement",
    ),
    "magic link": (
        {
            "subject": "Sign in to Medium",
            "body": "Click below to sign in\nhttps://medium.example/m/callback/email?ref=abc",
        },
        "password_reset",
    ),
    "password changed": ({"subject": "Your password was changed"}, "security_alert"),
    "ssh key added": (
        {"subject": "A new SSH authentication public key was added to your account"},
        "security_alert",
    ),
    "wise transfer": ({"subject": "You sent 250 USD to Anna"}, "bank_transaction"),
    "card spend, unknown sender": (
        {
            "sender": "Cards <cards@issuer.example>",
            "body": "₹2,500.00 spent on your credit card ending 1234 at ACME",
        },
        "bank_transaction",
    ),
    "balance in pounds": ({"body": "Your balance is £1,234.56"}, "bank_transaction"),
    "pathlabs sender": (
        {"sender": "Dr Lal PathLabs <reports@lalpathlabs.example>"},
        "medical",
    ),
    "TDS attachment with underscores": ({"attach": "TDS_Q2_2025.pdf"}, "tax_document"),
    "ITR-V attachment": ({"attach": "ITR-V_2025.pdf"}, "tax_document"),
    "ITR attachment with a form number": ({"attach": "itr2.pdf"}, "tax_document"),
    "ITR attachment, plain": ({"attach": "ITR_2025.pdf"}, "tax_document"),
    "Form 26AS attachment": ({"attach": "Form26AS.pdf"}, "tax_document"),
}

STILL_READABLE: dict[str, dict[str, object]] = {
    "newsletter unsubscribe link with a token": {
        "body": "Read more online. Unsubscribe: https://news.example/unsubscribe?token=abc123def"
    },
    "promo code": {"body": "Use code SAVE20 at checkout, 20 percent off"},
    "code review": {
        "subject": "Code review notes",
        "body": "Please review the code in PR 4821 by Friday.",
    },
    "pin code in an address": {"body": "Ship to Bengaluru, PIN Code: 560034"},
    "a year and a count": {"body": "In 2026 we shipped 1,150 releases"},
    "meeting": {"subject": "Meeting at 4:30", "body": "Standup moved to room 4021."},
    "a signed in newsletter headline": {
        "subject": "Why most teams sign in the wrong way"
    },
    "attachment with itr inside a word": {"attach": "altitude.pdf"},
    "attachment with tds inside a word": {"attach": "outdsource.pdf"},
}


class NearMissTests(unittest.TestCase):
    """Realistic messages a first draft of the rules missed (found in review). Each stays caught."""

    def test_near_misses_become_stubs(self) -> None:
        for name, (kwargs, category) in NEAR_MISSES.items():
            with self.subTest(name):
                record = message_record(raw_mail(**kwargs), msg_id="x")
                self.assertEqual(record.get("category"), category, name)
                self.assertTrue(record.get("sensitive"))
                self.assertEqual(
                    set(record), {"id", "from_name", "category", "sensitive"}
                )

    def test_ordinary_mail_that_looks_a_little_similar_stays_readable(self) -> None:
        for name, kwargs in STILL_READABLE.items():
            with self.subTest(name):
                self.assertNotIn(
                    "sensitive", message_record(raw_mail(**kwargs), msg_id="x"), name
                )

    def test_a_display_name_that_carries_a_code_is_masked_in_the_stub(self) -> None:
        raw = raw_mail(
            sender='"OTP 482913 for txn Rs 5000" <alerts@x.example>',
            body="Your OTP is 777777",
        )
        stub = message_record(raw, msg_id="x")
        self.assertEqual(stub["from_name"], "OTP **** for txn Rs ****")
        self.assertNotIn("482913", json.dumps(stub))


class NoSwitchTests(unittest.TestCase):
    def test_there_is_no_flag_or_setting_to_include_sensitive_mail(self) -> None:
        flags: set[str] = set()
        pending = [build_parser()]
        while pending:
            parser = pending.pop()
            for action in parser._actions:
                flags.update(action.option_strings)
            pending += [
                child
                for action in parser._actions
                if isinstance(action, argparse._SubParsersAction)
                for child in action.choices.values()
            ]
        self.assertFalse(
            [
                f
                for f in flags
                if "sensitive" in f or "include" in f or "unsafe" in f or "raw" in f
            ],
            flags,
        )

    def test_no_source_file_offers_a_bypass(self) -> None:
        for path in (JOB_DIR / "iris_mail").glob("*.py"):
            text = path.read_text(encoding="utf-8").lower()
            for needle in (
                "include_sensitive",
                "include-sensitive",
                "allow_sensitive",
                "skip_guard",
                "disable_guard",
                "iris_mail_sensitive",
            ):
                self.assertNotIn(needle, text, path.name)


if __name__ == "__main__":
    unittest.main()
