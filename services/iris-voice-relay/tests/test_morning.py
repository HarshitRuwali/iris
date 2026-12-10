"""Run: python3 -I services/iris-voice-relay/tests/test_morning.py (from the repo root).

The morning brief (iris_morning.py) and the shared weather module (iris_weather.py): the
date in words, the brief with and without a weather sentence, the announcement limit, the
announce file written through a temporary name, --dry-run writing nothing, and the two
renderings of one Open-Meteo answer. No network: the fetch is a fake.
"""

import datetime
import importlib.util
import io
import json
import os
import pathlib
import re
import sys
import tempfile
from typing import ClassVar

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # the brief writes only into a temporary spool here

HERE = pathlib.Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


morning = load("iris_morning.py")
weather = morning.iris_weather

ANSWER = {
    "current": {"temperature_2m": 23.7, "weather_code": 2},
    "daily": {
        "weather_code": [3, 61],
        "temperature_2m_max": [30.2, 27.0],
        "temperature_2m_min": [19.6, 18.1],
        "precipitation_probability_max": [40, None],
    },
}


class Fetched:
    """A fake urlopen answering Open-Meteo's shape."""

    calls: ClassVar[list] = []

    def __init__(self, url, timeout):
        Fetched.calls.append((url, timeout))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def read(self):
        return json.dumps(ANSWER).encode()


def failing(url, timeout):
    raise OSError("down")


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def test_date_words():
    want = {
        "2026-10-22": "Thursday, the 22nd of October",
        "2026-10-01": "Thursday, the 1st of October",
        "2026-10-02": "Friday, the 2nd of October",
        "2026-10-03": "Saturday, the 3rd of October",
        "2026-10-11": "Sunday, the 11th of October",
        "2026-10-12": "Monday, the 12th of October",
        "2026-10-13": "Tuesday, the 13th of October",
        "2026-10-21": "Wednesday, the 21st of October",
        "2026-10-23": "Friday, the 23rd of October",
        "2026-10-31": "Saturday, the 31st of October",
    }
    for iso, text in want.items():
        got = morning.date_words(datetime.date.fromisoformat(iso))
        check(got == text, f"{iso}: {got!r}")


def test_weather_renderings():
    os.environ["IRIS_WEATHER_LATLON"] = "51.48,0.0"
    os.environ["IRIS_PLACE"] = "Greenwich"
    Fetched.calls.clear()
    data = weather.forecast(fetch=Fetched)
    check(data is not None and "latitude=51.48" in Fetched.calls[0][0], "fetch")
    check(
        weather.spoken(data)
        == "In Greenwich it is 24 degrees and partly cloudy now, with a high of 30 and a 40 percent chance of rain.",
        weather.spoken(data),
    )
    check(
        weather.report(data)
        == "now 24 degrees, partly cloudy; today overcast, high 30, low 20, rain chance 40 percent; "
        "tomorrow rain, high 27, low 18, rain chance unknown percent (celsius)",
        weather.report(data),
    )
    # a small chance of rain is not mentioned
    dry = json.loads(json.dumps(ANSWER))
    dry["daily"]["precipitation_probability_max"][0] = 10
    check(
        weather.spoken(dry, "Greenwich").endswith("with a high of 30."),
        weather.spoken(dry, "Greenwich"),
    )
    # "an" before 8, 11, 18 and the eighties, "a" otherwise
    wet = json.loads(json.dumps(ANSWER))
    wet["daily"]["precipitation_probability_max"][0] = 82
    check(
        weather.spoken(wet, "Greenwich").endswith("an 82 percent chance of rain."),
        weather.spoken(wet, "Greenwich"),
    )
    check(
        [weather.article(n) for n in (8, 11, 18, 80, 89, 20, 90, 18.4)]
        == ["an", "an", "an", "an", "an", "a", "a", "an"],
        "articles",
    )
    check(weather.spoken(None) == "" and weather.report(None) == "", "no data")
    # the WMO codes in words, and a place that cannot be read
    check(
        [weather.desc(c) for c in (0, 2, 3, 61, 65, 95)]
        == ["clear", "partly cloudy", "overcast", "rain", "rain", "thunderstorms"],
        "codes",
    )
    os.environ["IRIS_WEATHER_LATLON"] = "not,numbers"
    check(weather.latlon() is None, "an unreadable place")
    os.environ["IRIS_WEATHER_LATLON"] = "51.48,0.0"
    check(weather.latlon() == (51.48, 0.0), "a readable place")
    logged = []
    check(weather.forecast(fetch=failing, log=logged.append) is None, "a failed fetch")
    check(logged == ["weather unavailable: OSError"], f"{logged}")
    os.environ.pop("IRIS_WEATHER_LATLON")
    check(weather.forecast(fetch=Fetched) is None, "no place")


def test_the_brief():
    day = datetime.date(2026, 10, 22)
    want = (
        "Good morning. It is Thursday, the 22nd of October. In Greenwich it is 24 degrees and "
        "partly cloudy now, with a high of 30 and a 40 percent chance of rain."
    )
    got = morning.brief(day, weather.spoken(ANSWER, "Greenwich"))
    check(got == want, got)
    check(len(got) <= morning.ANNOUNCE_MAX_CHARS, f"{len(got)} chars")
    # nothing extra: no weather means no weather sentence, no entries mean no schedule
    head = "Good morning. It is Thursday, the 22nd of October."
    check(morning.brief(day, "") == head, morning.brief(day, ""))
    check(morning.brief(day, "", entries=[]) == head, "empty schedule")
    check(morning.brief(day, "", entries=[("", "")]) == head, "blank entry")
    # a schedule, once there is one
    with_day = morning.brief(day, "", entries=[("10:00", "standup"), ("", "dentist")])
    check(with_day == head + " Today: 10:00 standup, dentist.", with_day)
    # over the limit: the schedule goes first, then the weather
    long_weather = "In " + "Thiruvananthapuram " * 12 + "it is 24 degrees."  # 248 chars
    trimmed = morning.brief(day, long_weather, entries=[("10:00", "standup")])
    check(trimmed == head + " " + long_weather, trimmed)
    trimmed = morning.brief(day, long_weather, limit=60)
    check(trimmed == head, trimmed)
    # compose() uses the fake fetch and the place from the environment
    os.environ["IRIS_WEATHER_LATLON"] = "51.48,0.0"
    os.environ["IRIS_PLACE"] = "Greenwich"
    check(morning.compose(day, fetch=Fetched) == want, "compose")
    check(
        morning.compose(day, fetch=failing) == morning.brief(day, ""),
        "compose without weather",
    )


def test_the_announce_file():
    with tempfile.TemporaryDirectory() as tmp:
        spool = pathlib.Path(tmp) / "voice-spool"
        path = morning.write_announce(spool, "Good morning.", now_ms=1700000000000)
        check(path == spool / "1700000000000.json", f"{path}")
        check(json.loads(path.read_text()) == {"announce": "Good morning."}, "json")
        check(
            sorted(p.name for p in spool.iterdir()) == ["1700000000000.json"],
            "no tmp left",
        )
        again = morning.write_announce(spool, "Again.", now_ms=1700000000000)
        check(again.name == "1700000000001.json", f"same millisecond: {again.name}")
        # --dry-run prints and writes nothing
        os.environ["IRIS_DATA_DIR"] = tmp
        os.environ["IRIS_WEATHER_LATLON"] = "51.48,0.0"
        out = io.StringIO()
        real_stdout, sys.stdout = sys.stdout, out
        try:
            morning.iris_weather.forecast = lambda **kw: ANSWER
            rc = morning.main(["--dry-run", "--date", "2026-10-22"])
        finally:
            sys.stdout = real_stdout
        check(
            rc == 0 and out.getvalue().startswith("Good morning. It is Thursday"),
            out.getvalue(),
        )
        check(
            sorted(p.name for p in spool.iterdir())
            == ["1700000000000.json", "1700000000001.json"],
            "dry run wrote",
        )
        rc = morning.main(["--date", "2026-10-22"])
        names = sorted(p.name for p in spool.iterdir())
        check(
            rc == 0 and len(names) == 3 and not any(n.startswith(".") for n in names),
            f"{names}",
        )
        written = json.loads((spool / names[-1]).read_text())["announce"]
        check(
            written.startswith(
                "Good morning. It is Thursday, the 22nd of October. In Greenwich"
            ),
            written,
        )


def other_writer_first(real):
    """`real` (os.link or os.replace) wrapped so that, on its first call, another program
    writing into the same spool takes the destination name just before it (the race an
    exists() check cannot close). Records (source, destination) of each call and stops a
    loop that never ends."""
    calls = []

    def racing(src, dst, *args, **kwargs):
        calls.append((pathlib.Path(src), pathlib.Path(dst)))
        check(len(calls) <= 5, "the publish keeps retrying")
        if len(calls) == 1:
            pathlib.Path(dst).write_text('{"announce": "the other writer\'s"}')
        return real(src, dst, *args, **kwargs)

    return racing, calls


def test_the_announce_file_never_replaces_another_writers_file():
    """The spool is shared with the listener and others: a name taken by another writer, even
    one that appeared after the check, is never replaced. The file is published with a hard
    link, which cannot replace, from a temporary name of this process; the temporary file is
    always removed."""
    other = '{"announce": "the other writer\'s"}'
    with tempfile.TemporaryDirectory() as tmp:
        spool = pathlib.Path(tmp) / "voice-spool"
        spool.mkdir()
        # a name that is taken already: the next millisecond
        (spool / "1700000000000.json").write_text(other)
        path = morning.write_announce(spool, "Good morning.", now_ms=1700000000000)
        check(path.name == "1700000000001.json", f"{path.name}")
        check((spool / "1700000000000.json").read_text() == other, "replaced a file")
        # a name another writer takes between the check and the publish
        real_link, real_replace = os.link, os.replace
        racing_link, links = other_writer_first(real_link)
        racing_replace, replaces = other_writer_first(real_replace)
        os.link, os.replace = racing_link, racing_replace
        try:
            path = morning.write_announce(spool, "Second.", now_ms=1700000000010)
            raced = (spool / "1700000000010.json").read_text()
        finally:
            os.link, os.replace = real_link, real_replace
        check(raced == other, f"another writer's file was replaced: {raced}")
        check(path.name == "1700000000011.json", f"{path.name}")
        check(json.loads(path.read_text()) == {"announce": "Second."}, "json")
        # the temporary name is unique to the process and the call, and is gone
        sources = {src.name for src, _ in links + replaces}
        pattern = re.compile(rf"^\.{os.getpid()}-\d+\.json\.tmp$")
        check(
            sources and all(pattern.match(n) for n in sources), f"tmp names {sources}"
        )
        again = morning.write_announce(spool, "Third.", now_ms=1700000000020)
        check(again.exists(), "third")
        names = sorted(p.name for p in spool.iterdir())
        check(not any(n.startswith(".") for n in names), f"a tmp file is left: {names}")

        # a publish that fails still removes its temporary file
        def broken(src, dst, *args, **kwargs):
            raise PermissionError("no link here")

        os.link = broken
        try:
            try:
                morning.write_announce(spool, "Fourth.", now_ms=1700000000030)
                failed = False
            except PermissionError:
                failed = True
        finally:
            os.link = real_link
        left = sorted(p.name for p in spool.iterdir() if p.name.startswith("."))
        check(failed and left == [], f"failed={failed}, left {left}")


test_date_words()
test_weather_renderings()
test_the_brief()
test_the_announce_file()
test_the_announce_file_never_replaces_another_writers_file()
print(
    "ok: the morning brief (date words, weather sentence and report, limits, announce file)"
)
