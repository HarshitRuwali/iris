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
import sys
import time

ANNOUNCE_MAX_CHARS = 300  # the relay's limit for an announcement (announce_problem)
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


def spool_dir():
    data = pathlib.Path(
        os.environ.get("IRIS_DATA_DIR", pathlib.Path.home() / ".local/share/iris")
    )
    return data / "voice-spool"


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
    if args.dry_run:
        print(text)
        return 0
    path = write_announce(spool_dir(), text)
    log(f"morning brief written: {path.name} ({len(text)} chars)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
