"""Lure stripping: links, domains and phone numbers never reach an output; ordinary numbers do."""

from __future__ import annotations

import unittest

from iris_mail.glance import strip_contact_details

# Lures in shapes a fixed TLD list and US-style phone patterns missed.
LURES = {
    "new gTLD domain with a path": "hdfc-kyc.support/login",
    "new gTLD domain, no path": "sbi-refund.help",
    "domain with a scheme": "ftp://files.bank-kyc.support/x",
    "uncommon country TLD": "update-now.pk/verify",
    "toll-free with spaces": "1800 266 4332",
    "toll-free, no separators": "18002664332",
    "Indian mobile with +91": "+91 98765 43210",
    "Indian mobile with a trunk zero": "098765 43210",
    "US number in parentheses": "(415) 555-0199",
    "US number with dots": "415.555.0199",
    "US number with +1": "+1 800 555 0100",
    "dashes": "98765-43210",
}

# Text that must come through unchanged.
SURVIVORS = {
    "time": "Standup at 10:30 today",
    "time range": "Open 10:30 - 11:30",
    "ISO date": "Due 2026-11-28 for review",
    "ISO date then a count": "Due 2026-11-28 15 invoices",
    "day first date": "Due 28/11/2026 for review",
    "day first date with dashes": "Due 28-11-2026 for review",
    "dotted date": "Due 28.11.2026 for review",
    "rupee amount": "Paid Rs 12,500.00 on time",
    "dollar amount": "Total $1,299.99 with tax",
    "amount with many digits": "Total Rs 1234567.89 due",
    "indian grouping": "Total Rs 12,50,000 due",
    "sentence then capitalised word": "We shipped it. Next week we ship more.",
    "version numbers": "Upgrade from v4.8.2 to 22.1 soon",
    "identifier with digits": "Fixes CVE-2026-31877 as announced",
    "year and count": "In 2026 we shipped 1,150 releases",
    "short number": "Call us on 555-0199 later",
    "abbreviations": "Use e.g. a form, i.e. this one, at 5 p.m. sharp",
}


class StripContactDetailsTests(unittest.TestCase):
    def test_lures_are_removed(self) -> None:
        for name, lure in LURES.items():
            with self.subTest(name):
                out = strip_contact_details(f"Please act now: {lure} to continue.")
                self.assertEqual(" ".join(out.split()), "Please act now: to continue.")

    def test_a_lure_at_the_end_or_start_of_text_is_removed(self) -> None:
        for name, lure in LURES.items():
            with self.subTest(name):
                self.assertEqual(strip_contact_details(lure).strip(), "")
                self.assertEqual(strip_contact_details(f"call {lure}").strip(), "call")

    def test_ordinary_text_survives_untouched(self) -> None:
        for name, text in SURVIVORS.items():
            with self.subTest(name):
                self.assertEqual(strip_contact_details(text), text)

    def test_dotted_words_are_stripped_on_the_safe_side(self) -> None:
        # Any `label.label` counts as a domain, so a file name or `Node.js` goes too.
        for text in ("Node.js", "report.pdf", "end.Next"):
            with self.subTest(text):
                self.assertEqual(strip_contact_details(text), "")

    def test_links_and_addresses_are_still_removed(self) -> None:
        out = strip_contact_details(
            "See https://evil.example/a?b=1, www.evil.example or bob@evil.example now"
        )
        self.assertEqual(" ".join(out.split()), "See or now")

    def test_em_dashes_become_hyphens(self) -> None:
        self.assertEqual(strip_contact_details("a" + chr(0x2014) + "b"), "a - b")


if __name__ == "__main__":
    unittest.main()
