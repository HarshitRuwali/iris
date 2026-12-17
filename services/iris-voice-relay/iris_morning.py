#!/usr/bin/env python3
"""The morning brief: "Good morning. It is <day>, the <date>. <weather>. <schedule>"

Run by the iris-morning.timer user unit at 09:00 on weekdays. It
composes the brief and writes it as an announce file into the relay's spool
(IRIS_DATA_DIR/voice-spool/<ms>.json, {"announce": "<text>"}, published from a temporary
file with a hard link, which never replaces another writer's file), so the relay speaks it at
once and posts it to the voice notes room. No fillers: a part without details is left
out. The weather needs IRIS_WEATHER_LATLON and IRIS_PLACE (the units read them from
~/.config/iris/env, an example ships with the voice units); without a place, or when the
fetch fails (logged), there is no weather sentence. The schedule is for a calendar that
is not connected yet: brief() takes the day's entries and says nothing when there are
none. The text is kept under the relay's announcement limit: the schedule goes first,
then the weather.

While the owner is away (IRIS_DATA_DIR/presence.json, written by iris-presence, says
"away" and was checked in the last 6 hours) the brief is sent to the owner target
(IRIS_OWNER_TARGET, default matrix: the voice notes room, else the home room) through iris-matrix-send and nothing is written to the spool, so nothing is spoken to an empty
room. Home, unknown, no file or a stale file: unchanged.

Usage: iris-morning [--dry-run] [--date YYYY-MM-DD]
  --dry-run   print the brief instead of writing it to the spool
  --date      compose for that day (the weather is still today's)
"""

import argparse
import datetime
import importlib.util
import itertools
import json
import os
import pathlib
import re
import subprocess
import sys
import time

ANNOUNCE_MAX_CHARS = 300  # the relay's limit for an announcement (announce_problem)
PRESENCE_STALE_S = (
    6 * 3600
)  # an "away" older than this is not believed (the timer is dead)
TMP_IDS = itertools.count(1)  # makes the temporary names of one process different


def load_sibling(name):
    """A module installed next to this file, loaded by path (script, test or symlink)."""
    path = pathlib.Path(__file__).resolve().with_name(name)
    spec = importlib.util.spec_from_file_location(name[:-3], path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


iris_weather = load_sibling("iris_weather.py")


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)


def data_dir():
    return pathlib.Path(
        os.environ.get("IRIS_DATA_DIR", pathlib.Path.home() / ".local/share/iris")
    )


def spool_dir():
    return data_dir() / "voice-spool"


def presence_state(now=None):
    """ "home", "away" or "unknown" from presence.json. An "away" that was not re-checked
    in the last PRESENCE_STALE_S is "unknown": a dead timer must not silence the brief."""
    now = time.time() if now is None else now
    try:
        data = json.loads((data_dir() / "presence.json").read_text(encoding="utf-8"))
        state, checked = data["state"], float(data["checked"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"
    if state == "away" and now - checked > PRESENCE_STALE_S:
        log(
            "presence.json says away but was not checked for hours; treating as unknown"
        )
        return "unknown"
    return state if state in ("home", "away") else "unknown"


def post_matrix(text, run=subprocess.run):
    """Send `text` to the owner target (IRIS_OWNER_TARGET, default `matrix`: the voice notes
    room, else the home room; `push`, another gateway platform or a chat of one is used as
    is, an invalid value is `matrix`) through iris-matrix-send, never `hermes send`. True when it was sent, or queued by the gateway for a retry (the
    homeserver is unreachable: the client exits 0 and prints `queued:` on stderr)."""
    send = os.environ.get(
        "IRIS_MATRIX_SEND", str(pathlib.Path.home() / ".local/bin/iris-matrix-send")
    )
    target = os.environ.get("IRIS_OWNER_TARGET", "").strip() or "matrix"
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}(:[^\s\x00-\x1f\x7f]+)?", target):
        log("IRIS_OWNER_TARGET is not a valid target, using matrix")
        target = "matrix"
    if target == "matrix":
        try:
            room = (data_dir() / "voice-notes-room").read_text(encoding="utf-8").strip()
        except OSError:
            room = ""
        target = f"matrix:{room}" if room else "matrix"
    try:
        # The text goes on stdin, never in argv, so it cannot be read as an option, and it
        # is posted as it is: a MEDIA: tag inside it uploads nothing (--text-only).
        done = run(
            [send, "-q", "--to", target, "--text-only", "-"],
            input=text,
            text=True,
            timeout=130,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        log(f"matrix post failed: {err}")
        return False
    return done.returncode == 0


def ordinal(n):
    """1st, 2nd, 3rd, 4th, 11th, 12th, 13th, 21st, 22nd, 23rd, 31st."""
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def date_words(day):
    """ "Wednesday, the 22nd of October" for a date."""
    return f"{day.strftime('%A')}, the {ordinal(day.day)} of {day.strftime('%B')}"


def schedule_words(entries):
    """ "Today: 10:00 standup, 14:30 dentist." for the day's calendar entries, "" for none.
    Each entry is (time as "HH:MM" or "", title)."""
    items = [f"{t} {title}".strip() for t, title in entries if title]
    return f"Today: {', '.join(items)}." if items else ""


def brief(day, weather="", entries=(), limit=ANNOUNCE_MAX_CHARS):
    """The brief for `day`: the greeting and the date, then the weather sentence and the
    day's schedule, each only when there is one. Trimmed to `limit` characters by dropping
    the schedule first, then the weather."""
    head = f"Good morning. It is {date_words(day)}."
    weather = weather.strip()
    schedule = schedule_words(entries)
    for parts in ((head, weather, schedule), (head, weather), (head,)):
        text = " ".join(p for p in parts if p)
        if len(text) <= limit:
            return text
    return head


def write_announce(spool, text, now_ms=None):
    """Write the announce file the relay takes: <ms>.json, published with a hard link from
    a temporary file of this process (.<pid>-<n>.json.tmp), so the relay never reads half a
    file and a name another writer has taken (the listener and other programs write into the
    same directory, even in the same millisecond) is never replaced: on FileExistsError the
    next millisecond is tried. The temporary file is removed. Returns the path."""
    spool = pathlib.Path(spool)
    spool.mkdir(parents=True, exist_ok=True)
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    tmp = spool / f".{os.getpid()}-{next(TMP_IDS)}.json.tmp"
    try:
        tmp.write_text(json.dumps({"announce": text}))
        while True:
            final = spool / f"{ms}.json"
            try:
                os.link(tmp, final)
            except FileExistsError:
                ms += 1
                continue
            return final
    finally:
        tmp.unlink(missing_ok=True)


def compose(day, fetch=None):
    """The brief for `day` with the weather fetched now (no place or a failure: none)."""
    kwargs = {} if fetch is None else {"fetch": fetch}
    data = iris_weather.forecast(log=log, **kwargs)
    return brief(day, iris_weather.spoken(data))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="iris-morning", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the brief, write nothing"
    )
    parser.add_argument(
        "--date", help="compose for this day, YYYY-MM-DD (default: today)"
    )
    args = parser.parse_args(argv)
    day = (
        datetime.date.fromisoformat(args.date)
        if args.date
        else datetime.datetime.now().astimezone().date()
    )
    text = compose(day)
    away = presence_state() == "away"
    if args.dry_run:
        print(text)
        if away:
            log("away: this would be sent to the owner target and not spoken")
        return 0
    if away:
        if not post_matrix(text):
            log("away: the send failed; nothing was spoken either")
            return 1
        log(
            f"away: morning brief sent to the owner target, not spoken ({len(text)} chars)"
        )
        return 0
    path = write_announce(spool_dir(), text)
    log(f"morning brief written: {path.name} ({len(text)} chars)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
