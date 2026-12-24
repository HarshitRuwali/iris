#!/usr/bin/env python3
"""A unit that pipes pw-record into a program must fail when that program dies.

systemd starts services with SIGPIPE ignored. pw-record inherits that and carries on when its
reader is gone, so the shell never ends, the unit stays "active" and Restart=on-failure never
applies. Every such unit therefore needs IgnoreSIGPIPE=no, pipefail and a Restart= setting.

Usage: python3 -I tests/mic-units-test.py
"""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PIPED = re.compile(r"^ExecStart=.*\bpw-record\b.*\|", re.MULTILINE)


def setting(text, name):
    """The last value of `name` in a unit file (systemd uses the last one), or None."""
    found = re.findall(rf"^{name}=(.*)$", text, re.MULTILINE)
    return found[-1].strip() if found else None


class MicUnits(unittest.TestCase):
    def test_a_dead_reader_fails_the_unit(self):
        units = {p.name: p.read_text() for p in (ROOT / "deploy").rglob("*.service")}
        piped = {n: t for n, t in units.items() if PIPED.search(t)}
        self.assertLessEqual({"iris-listen.service", "iris-corpus.service"}, set(piped))
        for name, text in piped.items():
            with self.subTest(unit=name):
                self.assertEqual(setting(text, "IgnoreSIGPIPE"), "no")
                self.assertIn(setting(text, "Restart"), ("on-failure", "always"))
                self.assertRegex(text, r"(?m)^ExecStart=.*set -o pipefail;")


if __name__ == "__main__":
    unittest.main()
