"""Source: a new firing infrastructure alert.

Reads `alerts.jsonl` in the data directory, one JSON object per line:
{"ts": <epoch>, "room": "<room name>", "title": "<alert title>", "status": "firing" or
"resolved"}. The file is written by the alerts-log Hermes plugin (hermes/plugins/alerts-log,
installed by hand: it needs a gateway restart), which appends each new message of the
"Homelab Alerts" room. No secret and no message body is in it, only the title and the status.

An alert is open from its `firing` line until a later `resolved` line with the same title.
Each tick reads the lines added since the last one (by byte offset) and makes one notice
per newly firing alert; a title that is already open does not announce again. On the first
read of an existing file nothing is announced: it only learns what is open. Alerts are
speakable (home: spoken, away: Matrix) and are infrastructure, never work content.
"""

import json
import pathlib

from iris_notify_core import Notice

MAX_LINES = 500  # per tick: a runaway file cannot flood
TITLE_MAX = 120


def read_lines(path, offset):
    """(records, new offset) for the complete lines of `path` after byte `offset`. A file
    that shrank (rotated) is read from its start. A half-written last line is left."""
    try:
        size = pathlib.Path(path).stat().st_size
        if size < offset:
            offset = 0
        with open(path, "rb") as handle:
            handle.seek(offset)
            data = handle.read(size - offset)
    except OSError:
        return [], offset
    end = data.rfind(b"\n") + 1
    records = list(filter(None, map(parse_line, data[:end].splitlines()[:MAX_LINES])))
    return records, offset + end


def parse_line(raw):
    """(title, status) of one line, None when it is not a usable alert record."""
    try:
        item = json.loads(raw)
        title = str(item["title"]).strip()[:TITLE_MAX]
        status = item["status"]
    except (ValueError, KeyError, TypeError):
        return None
    return (title, status) if title and status in ("firing", "resolved") else None


def open_alerts(path):
    """The titles that are firing now, oldest first."""
    found = {}
    records, _ = read_lines(path, 0)
    for title, status in records:
        found.pop(title, None)
        if status == "firing":
            found[title] = True
    return list(found)


def apply(firing, title, status):
    """Update the open list for one record; True when `title` just started firing."""
    if status == "resolved":
        if title in firing:
            firing.remove(title)
        return False
    if title in firing:
        return False
    firing.append(title)
    return True


def collect(cfg, deps, state):
    st = state.section("alerts")
    path = cfg.alerts_file
    if not path.exists():
        return []
    first = "offset" not in st
    records, st["offset"] = read_lines(path, st.get("offset", 0))
    firing = st.setdefault("open", [])
    fresh = [t for t, s in records if apply(firing, t, s)]
    return [] if first else [Notice("alert", f"Alert: {t}", key=t) for t in fresh]
