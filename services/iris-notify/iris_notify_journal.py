"""Counts from the listener's and the relay's journals, for the end-of-day wrap and the
weekly summary. Only counts and numbers come out: no transcript is read or kept.

The line formats are the ones in docs/voice-loop.md: the listener's `WAKE` lines and
`retry=` marks, the relay's `latency:` line (its `path=` word), `ignored as background audio`,
`event run.failed` and `run run_<id> (<n> in parallel)`. The latency percentiles come from
iris_latency.py (installed beside this program as the relay's iris-latency), so they are
computed by the code that already owns them.
"""

import datetime
import importlib.util
import pathlib
import re
from collections import Counter

LISTEN_UNIT = "iris-listen"
RELAY_UNIT = "iris-voice-relay"
LISTEN_GREP = r"WAKE |retry=[1-9]"
RELAY_GREP = r"latency:|ignored as background audio|run\.failed|run run_"

_LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\S+) \S+ [^\s:]+: (.*)$")
_CLOCK = re.compile(r"^\d\d:\d\d:\d\d ")
_T = re.compile(r"^t=[\d.]+ ")
_RETRY = re.compile(r"\bretry=[1-9]")
_RUN = re.compile(r"^run run_\S+ \(\d+ in parallel\)")
_PATH = re.compile(r"\bpath=(\w+)")


def stamp_of(text, tz):
    """The ISO time of a journal line in `tz`, None when it does not parse."""
    try:
        return datetime.datetime.fromisoformat(text).astimezone(tz)
    except ValueError:
        return None


def parse(text, tz):
    """Yield (datetime in `tz`, line, message) for each journal line in short-iso text; the
    relay's own HH:MM:SS prefix is dropped from the message."""
    for line in text.splitlines():
        found = _LINE.match(line)
        stamp = stamp_of(found.group(1), tz) if found else None
        if stamp is not None:
            yield stamp, line, _CLOCK.sub("", found.group(2), count=1)


def load_latency(latency_dir=""):
    """The iris_latency module, from the import path or from `latency_dir`; None when it is
    not there (the report then leaves the latency line out)."""
    path = pathlib.Path(latency_dir) / "iris_latency.py" if latency_dir else None
    if path is not None and path.is_file():
        spec = importlib.util.spec_from_file_location("iris_latency", path)
    else:
        spec = importlib.util.find_spec("iris_latency")
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def tally(listen_text, relay_text, tz):
    """The counts of two journal texts: wake times, answers per path, the latency lines
    (for iris-latency's parser), background drops, Hermes runs, failed runs, ASR retries."""
    wakes, retries = [], 0
    for stamp, _, msg in parse(listen_text, tz):
        body = _T.sub("", msg)
        if body.startswith("WAKE "):
            wakes.append(stamp)
        elif _RETRY.search(body):
            retries += 1
    answers, latency_lines = Counter(), []
    counts = Counter()
    for _, line, msg in parse(relay_text, tz):
        if msg.startswith("latency: "):
            found = _PATH.search(msg)
            answers[found.group(1) if found else "local"] += 1
            latency_lines.append(line)
        elif msg == "ignored as background audio":
            counts["background_drops"] += 1
        elif msg == "event run.failed":
            counts["run_failed"] += 1
        elif _RUN.match(msg):
            counts["runs"] += 1
    return {
        "wakes": wakes,
        "answers": answers,
        "latency_lines": latency_lines,
        "background_drops": counts["background_drops"],
        "runs": counts["runs"],
        "run_failed": counts["run_failed"],
        "asr_retries": retries,
    }


def collect(deps, since):
    """tally() of the journals since `since` (a local "YYYY-MM-DD HH:MM:SS"); None when
    either journal cannot be read."""
    listen = deps.journal(LISTEN_UNIT, since, LISTEN_GREP)
    relay = deps.journal(RELAY_UNIT, since, RELAY_GREP)
    if listen is None or relay is None:
        return None
    return tally(listen, relay, deps.clock.local().tzinfo)


def latency_by_path(latency_lines, latency):
    """{path: (count, p50, p95)} of first_audio from the relay's latency lines, using the
    iris_latency module `latency`; {} when it is missing or no line has a value."""
    if latency is None:
        return {}
    rows = [row for row in map(latency.parse_line, latency_lines) if row]
    out = {}
    for path, count, by_field in latency.summarize(rows):
        p50, p95 = by_field["first_audio"]
        if path != "all" and p50 is not None:
            out[path] = (count, p50, p95)
    return out
