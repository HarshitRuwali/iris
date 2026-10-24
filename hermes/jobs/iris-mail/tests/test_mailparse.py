"""Newsletter detection, HTML-to-text, and the JSON record shape."""

from __future__ import annotations

import json
import unittest

from iris_mail.mailparse import (
    html_to_text,
    is_newsletter_headers,
    message_record,
    newsletter_flags,
    parse_raw,
    tidy_text,
)

from .helpers import EML_DIR, eml_bytes


class NewsletterDetectionTests(unittest.TestCase):
    def flags(self, name: str) -> dict:
        return newsletter_flags(parse_raw(eml_bytes(name)))

    def test_list_id_makes_a_newsletter(self) -> None:
        flags = self.flags("tech-weekly.eml")
        self.assertTrue(flags["is_newsletter"])
        self.assertEqual(
            flags["list_id"], '"The Systems Dispatch" <weekly.systems-dispatch.example>'
        )
        self.assertTrue(flags["has_list_unsubscribe"])

    def test_list_unsubscribe_alone_is_enough(self) -> None:
        flags = self.flags("markets-daily.eml")
        self.assertTrue(flags["is_newsletter"])
        self.assertIsNone(flags["list_id"])
        self.assertTrue(flags["has_list_unsubscribe"])

    def test_precedence_bulk_alone_is_enough(self) -> None:
        flags = self.flags("promo-bulk.eml")
        self.assertTrue(flags["is_newsletter"])
        self.assertIsNone(flags["list_id"])
        self.assertFalse(flags["has_list_unsubscribe"])
        self.assertEqual(flags["precedence"], "bulk")

    def test_personal_and_transactional_mail_is_not_a_newsletter(self) -> None:
        for name in ("personal.eml", "invoice.eml"):
            with self.subTest(name=name):
                flags = self.flags(name)
                self.assertFalse(flags["is_newsletter"])
                self.assertFalse(flags["has_list_unsubscribe"])

    def test_header_rule_directly(self) -> None:
        self.assertTrue(is_newsletter_headers("<x.example>", "", ""))
        self.assertTrue(is_newsletter_headers("", "<mailto:u@x>", ""))
        self.assertTrue(is_newsletter_headers("", "", "Bulk"))
        self.assertTrue(is_newsletter_headers("", "", " list "))
        self.assertFalse(is_newsletter_headers("", "", ""))
        self.assertFalse(is_newsletter_headers("", "", "first-class"))

    def test_every_fixture_has_a_verdict_matching_its_name(self) -> None:
        expected = {"tech-weekly", "markets-daily", "promo-bulk"}
        found = {
            p.stem
            for p in EML_DIR.glob("*.eml")
            if newsletter_flags(parse_raw(p.read_bytes()))["is_newsletter"]
        }
        self.assertEqual(found, expected)


class RecordTests(unittest.TestCase):
    def test_record_has_the_documented_fields(self) -> None:
        record = message_record(
            eml_bytes("tech-weekly.eml"), msg_id="x1", thread_id="t1", labels=["INBOX"]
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
            self.assertIn(key, record)
        self.assertEqual(record["id"], "x1")
        self.assertEqual(record["threadId"], "t1")
        self.assertEqual(record["labels"], ["INBOX"])
        self.assertEqual(record["date"], "2026-10-12T02:30:00+00:00")
        self.assertTrue(record["subject"].startswith("The Systems Dispatch #212"))
        json.dumps(record)

    def test_html_only_newsletter_body_is_converted_and_trimmed_of_noise(self) -> None:
        body = message_record(eml_bytes("tech-weekly.eml"), msg_id="x")["body"]
        self.assertIn("Postgres 19 is generally available", body)
        self.assertIn("CVE-2026-31877", body)
        self.assertIn("- Version 14 reaches end of life on 12 November 2026", body)
        for noise in (
            "font-family",
            "td.card",
            "https://",
            "<p>",
            "track.systems-dispatch",
            "&nbsp;",
            "&amp;",
        ):
            self.assertNotIn(noise, body)

    def test_plain_text_body_is_used_as_is(self) -> None:
        body = message_record(eml_bytes("markets-daily.eml"), msg_id="x")["body"]
        self.assertIn("The Reserve Bank of India kept the repo rate unchanged", body)

    def test_encoded_headers_and_quoted_printable_are_decoded(self) -> None:
        record = message_record(eml_bytes("personal.eml"), msg_id="x")
        self.assertEqual(record["from"], "Anika Réddy <anika@example.org>")
        self.assertEqual(record["subject"], "Dinner Saturday? 🍝")
        self.assertIn("Café Lumi", record["body"])

    def test_attachments_are_listed_by_name(self) -> None:
        self.assertEqual(
            message_record(eml_bytes("invoice.eml"), msg_id="x")["attachments"],
            ["bill-2026-10.pdf"],
        )

    def test_long_bodies_are_truncated_and_flagged(self) -> None:
        record = message_record(
            eml_bytes("tech-weekly.eml"), msg_id="x", body_chars=300
        )
        self.assertTrue(record["body_truncated"])
        self.assertTrue(record["body"].endswith("[truncated]"))
        self.assertLessEqual(len(record["body"]), 300 + len(" [truncated]"))
        self.assertFalse(
            message_record(eml_bytes("promo-bulk.eml"), msg_id="x")["body_truncated"]
        )

    def test_snippet_defaults_to_the_start_of_the_body(self) -> None:
        record = message_record(eml_bytes("promo-bulk.eml"), msg_id="x")
        self.assertTrue(record["snippet"].startswith("BIG SALE."))
        self.assertEqual(
            message_record(eml_bytes("promo-bulk.eml"), msg_id="x", snippet="given")[
                "snippet"
            ],
            "given",
        )

    def test_garbage_does_not_crash(self) -> None:
        record = message_record(b"\x00\xff not an email at all", msg_id="bad")
        self.assertEqual(record["id"], "bad")
        self.assertIsInstance(record["body"], str)
        empty = message_record(b"", msg_id="empty")
        self.assertEqual(empty["subject"], "")


class HtmlToTextTests(unittest.TestCase):
    def test_scripts_styles_and_head_are_dropped(self) -> None:
        html = "<html><head><title>T</title><style>p{color:red}</style></head><body><script>alert(1)</script><p>Hello</p></body></html>"
        self.assertEqual(html_to_text(html), "Hello")

    def test_structure_survives(self) -> None:
        html = "<h1>Title</h1><p>One</p><ul><li>a</li><li>b</li></ul><table><tr><td>x</td><td>y</td></tr></table>"
        text = html_to_text(html)
        self.assertEqual(text, "Title\n\nOne\n\n- a\n- b\n\nx y")

    def test_entities_and_links(self) -> None:
        text = html_to_text(
            '<p>R&amp;D &ndash; see <a href="https://example.com/x?utm=1">the report</a>&nbsp;now</p>'
        )
        self.assertEqual(text, "R&D " + chr(0x2013) + " see the report now")

    def test_invisible_padding_and_separators_are_removed(self) -> None:
        text = html_to_text(
            "<div>&zwnj;&nbsp;&zwnj;&nbsp;</div><p>Real text</p><p>----------</p><p>* * *</p>"
        )
        self.assertEqual(text, "Real text")

    def test_unclosed_head_does_not_swallow_the_body(self) -> None:
        self.assertEqual(
            html_to_text("<head><title>x</title><body><p>kept</p></body>"), "kept"
        )

    def test_unbalanced_markup_is_tolerated(self) -> None:
        self.assertEqual(html_to_text("<p>one<p>two</b></div>"), "one\ntwo")

    def test_tidy_text_collapses_blank_runs(self) -> None:
        self.assertEqual(tidy_text("a\n\n\n\nb   c\t d\n\n"), "a\n\nb c d")


if __name__ == "__main__":
    unittest.main()
