#!/usr/bin/env python3
"""No tracked file names a particular owner's machines, accounts or organisation.

Two kinds of check over every tracked text file:

- Shapes. A tailnet address outside 100.64.0.0/24, a tailnet name that is not a placeholder,
  a hardware address outside the placeholder ranges, an Apple team id other than the
  placeholder, a bundle id (com.<owner>.<app>) outside com.example and Apple's own, an audio
  device name that carries a serial number, a home directory of a real-looking account, a Matrix id or a mail address on a domain that is not reserved for examples.
- Words. Each word (and each hyphenated compound) of every file is hashed and compared with
  FORBIDDEN, the hashes of names that were once written into this repo. The names are kept
  as hashes so that this file does not hold them.

SITE_DETAILS_ROOT points the check at another directory (every file under it is read), which
is how the check is tested: see tests/README.md. A site value belongs in a setting, see
docs/site-settings.md.
"""

import hashlib
import os
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

FORBIDDEN = frozenset(
    {
        "2c661188dafe3aeb11f7d65d5439101b853727d9147d66a4ae97f9598e3cf825",
        "a04313a6d9030b838d2505c5c91933a480656551de37256a5d51b1a3aab10409",
        "925e2b1a37e8212265f53faaeff8f154ddc9d1e20e0cc021ec206d0a65cc5e4e",
        "1184a521b52dad080bb5b643d09234fe24d5503a8ca9b557d379252dea4c43c9",
        "27e9e92bf74045733d248cfe6bd465a59636083587449cc4f7d79ad76fa2afea",
        "dcfab0f055cf64b0f744bc3eacae4d34e6dfd363f9f8b4a4ace9e48742ec40ed",
        "b6ab15560d356ae20c7e307e494dc07087afe894da42afccb76e7a424e335c68",
        "3e2e2a07763cbf82f3a38b88e8a515c6b26ad86c6d8dc0faa87852d91d03c10f",
        "d0ce9d6345f24f12241dc3fa7b560b21954541ed227301d70d46c399f1972231",
        "bce6ae968c17e56fccf0e29f2515bd120c3ec13822481b9b05efbccb1f9aff29",
        "94ef396b69c7de15c9f91c955d09538a4cf6db733d7a23a31ca492512b382939",
        "1d26fe6518928de27c23726a4f3dbd9c34ce42f2f6e374c570853407ca92e026",
        "62dabcde478dc58760ebbe71ef6047299144a5f63990c6c3d826ebf30175adfc",
        "1d94cdb20c4d840ace630ab93b4d23fd40f1e3ae497376acb571164ca8f4c566",
        "80fad8166fa912e7ef4f7b789231a4ce9cdf31da7881851971660e69d464471d",
        "3ce97da342f9734f2a589a6d26b559917214a9beb399763b43def01ad6dc4c51",
        "7f63b04d570bba859f1ce29919be88a8e67ecb2269f0c1ba33d709ebf8501180",
    }
)

EXAMPLE_DOMAIN = re.compile(
    r"(^|\.)(example(\.(com|org|net))?|[a-z0-9-]+\.example|test|invalid|localhost)$"
)
# Domains of public services that an example address may sit on, and names that only look
# like mail addresses (a systemd template unit; user@address and a package at a version are
# let through by their shape).
OTHER_DOMAINS = frozenset(
    {
        "group.calendar.google.com",
        "accounts.google.com",
        "gmail.com",
        "proton.me",
        "worker.service",
        "box.service",
        "example.com.evil",
    }
)
HOME_NAMES = frozenset({"owner", "someone", "test", "u", "user", "x", "runner", "you"})
MAC_PREFIXES = ("aa:bb:cc:", "02:00:5e:", "e2:00:5e:", "11:22:33:", "ba:11:22:")
TS_NAMES = re.compile(r"(^|\.)(example|tailnet|tail1234|x)\.ts\.net$")

SHAPES = (
    (
        "a tailnet address outside 100.64.0.0/24",
        re.compile(
            r"(?<![\d.])100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+(?![\d.])"
        ),
        lambda m: m.group().startswith("100.64.0."),
    ),
    (
        "a tailnet name that is not a placeholder",
        re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net"),
        lambda m: TS_NAMES.search(m.group()) is not None,
    ),
    (
        "a hardware address outside the placeholder ranges",
        re.compile(r"(?<![0-9a-f:])([0-9a-f]{2}:){5}[0-9a-f]{2}(?![0-9a-f:])"),
        lambda m: m.group().startswith(MAC_PREFIXES),
    ),
    (
        "an audio device name with a serial number",
        re.compile(r"alsa_(?:input|output)\.usb-[a-z0-9_.-]+"),
        lambda m: re.search(r"[0-9a-f]{12,}", m.group()) is None,
    ),
    (
        "a home directory of a real-looking account",
        re.compile(r"/home/([a-z0-9._-]+)"),
        lambda m: m.group(1) in HOME_NAMES,
    ),
    (
        "an Apple team id",
        re.compile(r"development_team\s*=\s*\"?([a-z0-9]{10})\b"),
        lambda m: m.group(1) == "abcde12345",
    ),
    (
        "a bundle id outside com.example",
        re.compile(r"(?<![a-z0-9.-])com\.([a-z0-9-]+)\.[a-z0-9.-]+"),
        lambda m: m.group(1) in ("example", "apple"),
    ),
    (
        "a Matrix id on a domain that is not reserved for examples",
        re.compile(r"(?<![a-z0-9])[@!][a-z0-9._=-]+:([a-z0-9-]+(\.[a-z0-9-]+)+)"),
        lambda m: EXAMPLE_DOMAIN.search(m.group(1)) is not None,
    ),
    (
        "a mail address on a domain that is not reserved for examples",
        re.compile(r"[a-z0-9._%+-]+@([a-z0-9-]+(\.[a-z0-9-]+)+)"),
        lambda m: (
            EXAMPLE_DOMAIN.search(m.group(1)) is not None
            or m.group(1) in OTHER_DOMAINS
            or re.fullmatch(r"v?[\d.]+", m.group(1)) is not None
        ),
    ),
)
WORD = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

# A shape that starts with a run of one class (`[a-z0-9-]+...`) is tried again at every
# character of a long run of that class, which takes time quadratic in the run's length:
# a 70,000 letter token in a scenario file took over a minute. The same shape with
# `(?<![class])` in front only starts where a run starts.
BOUNDED = {}
for _what, _shape, _allowed in SHAPES:
    _lead = re.match(r"\[[^\]]+\]\+", _shape.pattern)
    if _lead:
        BOUNDED[_shape] = re.compile(f"(?<!{_lead.group()[:-1]})" + _shape.pattern)


def scan(shape, line):
    """The matches of `shape.finditer(line)`, in linear time for a shape in BOUNDED.

    finditer's next match starts at the end of the last one or at a character not preceded
    by one of the leading class (else it would have started one character earlier), so a
    match tried at that end and then a search of the bounded shape find the same matches.
    """
    bounded = BOUNDED.get(shape)
    if bounded is None:
        yield from shape.finditer(line)
        return
    pos = 0
    while pos < len(line):
        match = shape.match(line, pos) or bounded.search(line, pos + 1)
        if match is None:
            return
        yield match
        pos = match.end()


def files(root):
    """The files to read: git's tracked files of this repo, or every file under `root`."""
    if root == ROOT:
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True
        ).stdout
        return [root / name for name in out.decode().split("\0") if name]
    return [p for p in sorted(root.rglob("*")) if p.is_file()]


def words(line):
    """Every word of `line`, and each part of a hyphenated one."""
    for compound in WORD.findall(line):
        yield compound
        if "-" in compound:
            yield from compound.split("-")


def findings(path):
    """(line number, what) for each site detail in the file at `path`."""
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.lower()
        for what, shape, allowed in SHAPES:
            for match in scan(shape, line):
                if not allowed(match):
                    yield number, f"{what}: {match.group()}"
        for word in set(words(line)):
            if hashlib.sha256(word.encode()).hexdigest() in FORBIDDEN:
                yield number, "a name that is kept out of the repo (its hash is listed)"


def main():
    root = pathlib.Path(os.environ.get("SITE_DETAILS_ROOT") or ROOT).resolve()
    paths = files(root)
    bad = 0
    for path in paths:
        for number, what in findings(path):
            print(f"{path.relative_to(root)}:{number}: {what}")
            bad += 1
    if bad:
        print(f"site-details: {bad} finding(s); a site value belongs in a setting")
        return 1
    if not paths:
        print("site-details: no file was read")
        return 1
    print(f"site-details: ok ({len(paths)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
