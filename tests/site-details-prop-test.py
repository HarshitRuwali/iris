#!/usr/bin/env python3
"""Property of tests/site-details-test.py: its linear scan finds what finditer finds.

The check runs the shapes that start with a run of one class through `scan`, which tries a
match only where such a run starts. Over generated lines (runs of letters, digits, dots,
hyphens, @, the reserved names and long runs of one letter) every shape gives the same
matches, spans and groups through `scan` as through `finditer`, and a 70,000 letter token is
read in well under a second. Run: python3 -I tests/site-details-prop-test.py
"""

import importlib.util
import pathlib
import sys
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tests")]
from prop import forall

spec = importlib.util.spec_from_file_location(
    "site_details", ROOT / "tests/site-details-test.py"
)
site_details = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site_details)

PIECES = (
    "a",
    "b",
    "z",
    "0",
    "9",
    "-",
    ".",
    "_",
    "%",
    "+",
    "@",
    "!",
    ":",
    " ",
    "/",
    "ts",
    ".ts",
    ".net",
    ".ts.net",
    "net",
    "example",
    "tailnet",
    "com",
    ".com",
    "@example.com",
    "@b.org",
    "user@",
    "100.",
    "64.",
    "100.101.",
    "aa:",
    "alsa_input.usb-",
    "/home/",
    "com.example.",
    "development_team = ",
)


def line(rng):
    parts = []
    for _ in range(rng.randrange(1, 30)):
        if rng.random() < 0.05:
            parts.append(rng.choice("ax9-") * rng.randrange(20, 200))
        else:
            parts.append(rng.choice(PIECES))
    return "".join(parts)


def same(text):
    for what, shape, _allowed in site_details.SHAPES:
        want = [(m.span(), m.groups()) for m in shape.finditer(text)]
        got = [(m.span(), m.groups()) for m in site_details.scan(shape, text)]
        assert got == want, f"{what}: scan {got} != finditer {want}"


class ScanProperty(unittest.TestCase):
    def test_bounded_shapes_exist(self):
        # The two shapes that start with a class run are the ones scan bounds.
        self.assertEqual(len(site_details.BOUNDED), 2)

    def test_scan_matches_finditer(self):
        forall(line, same, cases=3000)

    def test_long_run_is_linear(self):
        text = '{"token": "' + "a" * 70000 + '"}'
        start = time.monotonic()
        for _what, shape, _allowed in site_details.SHAPES:
            list(site_details.scan(shape, text))
        self.assertLess(time.monotonic() - start, 1.0)


if __name__ == "__main__":
    unittest.main()
