"""The sensitive-text guard and the way every writer uses it."""

import sys
import unittest
from pathlib import Path

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory import SensitiveText, guard
from support import MemoryCase

SENSITIVE = {
    "secret": [
        "my key is sk-ant-api03-abcdefghijklmnop",
        "token: ghp_abcdefghijklmnopqrstuvwxyz0123",
        "the password is hunter2hunter2",
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345",
        "AKIA" + "ABCDEFGHIJKLMNOP",
        "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0a1b2c3",
    ],
    "otp": [
        "your verification code is 482913",
        "482913 is your login code",
        "noted: code is 123456",
    ],
    "card": ["card 4111 1111 1111 1111 expires soon"],
    "bank": ["pay to GB82 WEST 1234 5698 7654 32"],
    "government_id": ["pan ABCDE1234F", "aadhaar 2345 6789 0123", "ssn 123-45-6789"],
}
CLEAN = [
    "The floor lamp's default look is warm: R255 G126 B30, brightness 100",
    "Installing anything needs the owner's yes in Matrix first",
    "slug-names-with-dashes-and-2026-11-26-digits-are-fine-even-when-they-are-long",
    "Meet at 4111 Main Street at 5 pm",
    "the postal code is 560001 for the old flat",
    "The call is at 10:30 and lasts 45 minutes",
]


class GuardTest(unittest.TestCase):
    def test_sensitive_samples(self):
        for category, samples in SENSITIVE.items():
            for text in samples:
                self.assertEqual(guard.check(text), category, text)

    def test_clean_samples(self):
        for text in CLEAN:
            self.assertIsNone(guard.check(text), text)

    def test_too_large_is_refused(self):
        self.assertEqual(guard.check("a " * guard.MAX_SCAN_CHARS), "unscannable")

    def test_redact_names_the_category_not_the_text(self):
        out = guard.redact("my password is hunter2hunter2")
        self.assertEqual(out, "[withheld: secret]")
        self.assertNotIn("hunter2", out)

    def test_private_origin(self):
        self.assertTrue(guard.private_origin("skill:mail"))
        self.assertTrue(guard.private_origin("calendar"))
        self.assertTrue(guard.private_origin("voice", [{"skill": "gmail-important"}]))
        self.assertFalse(guard.private_origin("voice", [{"skill": "lamp"}]))
        self.assertFalse(guard.private_origin("matrix"))


class WritersRefuseTest(MemoryCase):
    def test_remember_refuses_every_field(self):
        secret = "the password is hunter2hunter2"
        for args in (
            ("user", "ok", "ok", secret),
            ("user", "ok", secret, "ok"),
            ("user", "ok", "ok", "ok sk-ant-api03-abcdefghijklmnop"),
        ):
            with self.assertRaises(SensitiveText):
                self.memory.remember(*args)
        self.assertEqual(self.store.list_facts(), [])
        self.assertEqual(self.semantic.upserts, [])

    def test_episode_is_stored_redacted(self):
        self.memory.log_episode(
            "voice", "my otp is 123456 ok", "noted: code is 123456", ["x"]
        )
        episode = self.memory.recent(1)[0]
        self.assertIn("withheld", episode.said)
        self.assertNotIn("123456", episode.said + episode.reply)

    def test_episode_actions_are_redacted(self):
        self.memory.log_episode(
            "voice",
            "x",
            "y",
            [{"skill": "note", "text": "the password is hunter2hunter2"}],
        )
        self.assertNotIn("hunter2", str(self.memory.recent(1)[0].actions))


if __name__ == "__main__":
    unittest.main()
