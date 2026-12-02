"""The Logs tab: the last lines of a voice unit's journal, transcripts hidden.

A line that holds speech is sent with the speech replaced by a block; the words stay on the
server until the owner reveals that one line, which is itself logged. Secrets are redacted in
both views.
"""

import json
import re

from iris_dash_core import clean_line, local_naive, mask_speech, run

UNITS = (
    "iris-listen",
    "iris-voice-relay",
    "iris-tts",
    "iris-lamp",
    "iris-corpus",
    "soloist",
    "hermes-gateway",
    "iris-dashboard",
)
LINES = 200
CURSOR_RE = re.compile(r"^[A-Za-z0-9_=;.:-]{8,300}$")
TIMEOUT_S = 15.0


class LogError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def check_unit(unit):
    if unit not in UNITS:
        raise LogError("unknown unit", 404)
    return unit


def _message(entry):
    msg = entry.get("MESSAGE", "")
    if isinstance(msg, list):  # journald gives bytes as a list of numbers
        msg = bytes(b for b in msg if isinstance(b, int) and 0 <= b < 256).decode(
            errors="replace"
        )
    return msg if isinstance(msg, str) else str(msg)


def _stamp(entry):
    try:
        return local_naive(int(entry["__REALTIME_TIMESTAMP"]) / 1e6).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (KeyError, ValueError, OSError):
        return ""


def _json_object(line):
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def parse_entries(text):
    """journalctl -o json lines to dicts, skipping anything that is not an object."""
    return [obj for obj in map(_json_object, text.splitlines()) if obj is not None]


def view_line(entry):
    """One line for the page: masked text, a flag, and the cursor that reveals it."""
    text, hidden = mask_speech(clean_line(_message(entry)))
    return {
        "ts": _stamp(entry),
        "cursor": entry.get("__CURSOR", ""),
        "text": text[:600],
        "masked": hidden,
    }


def tail(unit):
    """The last LINES lines of `unit`, newest first."""
    check_unit(unit)
    r = run(
        [
            "journalctl",
            "--user",
            "-u",
            unit,
            "-n",
            str(LINES),
            "-r",
            "-o",
            "json",
            "--no-pager",
        ],
        timeout=TIMEOUT_S,
    )
    if not r.ok:
        return {"unit": unit, "available": False, "lines": []}
    return {
        "unit": unit,
        "available": True,
        "lines": [view_line(e) for e in parse_entries(r.out)],
    }


def reveal(unit, cursor):
    """The unmasked text of one line (secrets still redacted). Raises LogError."""
    check_unit(unit)
    if not isinstance(cursor, str) or not CURSOR_RE.fullmatch(cursor):
        raise LogError("bad cursor")
    r = run(
        [
            "journalctl",
            "--user",
            "-u",
            unit,
            f"--cursor={cursor}",
            "-n",
            "1",
            "-o",
            "json",
            "--no-pager",
        ],
        timeout=TIMEOUT_S,
    )
    entries = parse_entries(r.out) if r.ok else []
    if not entries or entries[0].get("__CURSOR") != cursor:
        raise LogError("line not found", 404)
    return {"text": clean_line(_message(entries[0]))[:600]}
