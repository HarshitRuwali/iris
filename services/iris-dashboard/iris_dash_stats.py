"""Counts and latency percentiles from the voice units' journals and the corpus index.

Only counts and numbers come out of here: no transcript is ever kept. Line formats are the
ones in docs/voice/operations.md and docs/voice/wake.md (the relay's `latency:` line, the listener's SHADOW and WAKE lines).
"""

import json
import math
import os
import re
from collections import Counter
from datetime import datetime, timedelta

from iris_dash_core import Cache, local_naive, now_local, run

JOURNAL_TIMEOUT_S = 40.0
CACHE_TTL_S = 60
SPAN_DAYS = 7
PATHS = ("local", "fast", "lookup", "hermes")
WINDOWS = {"24h": ("hour", 24), "7d": ("day", 7)}

_LINE = re.compile(r"^(\S+) \S+ [^\s\[:]+(?:\[\d+\])?: (.*)$")
_CLOCK = re.compile(r"^\d\d:\d\d:\d\d ")
_KV = re.compile(r"(\w+)=(\S+)")
_LOCAL = re.compile(r"^local (\w+) \((\d+) ms\)$")
_RUN = re.compile(r"^run run_\S+ \(\d+ in parallel\)")
_RETRY = re.compile(r"\bretry=([1-9]\d*)")
_ACTION = re.compile(r"^action ([a-z]+\.[a-z]+) (ok|failed)")


def _timestamp(text):
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def parse_journal(text):
    """Yield (datetime, message) from `journalctl -o short-iso` text; the relay's own
    HH:MM:SS prefix is dropped."""
    for raw in text.splitlines():
        m = _LINE.match(raw)
        ts = _timestamp(m.group(1)) if m else None
        if ts is not None:
            yield ts, _CLOCK.sub("", m.group(2), count=1)


def _answer(msg):
    """The `latency:` line as ("answer", {path, first_audio}), None when it has no path."""
    kv = dict(_KV.findall(msg))
    if "path" not in kv:
        return None
    try:
        first_audio = float(kv["first_audio"]) if "first_audio" in kv else None
    except ValueError:
        first_audio = None
    return "answer", {"path": kv["path"], "first_audio": first_audio}


RELAY_EXACT = {
    "ignored as background audio": "background_drop",
    "event run.failed": "run_failed",
}
RELAY_PREFIX = (
    ("heard session dropped", "heard_drop"),
    ("fast: keepalive failed", "keepalive_fail"),
    ("fast: off for", "fast_off"),
)


def classify_relay(msg):
    """(kind, data) for a relay line that counts, else None."""
    if msg.startswith("latency: "):
        return _answer(msg)
    m = _LOCAL.match(msg)
    if m:
        return "local", {"name": m.group(1)}
    if msg in RELAY_EXACT:
        return RELAY_EXACT[msg], {}
    for prefix, kind in RELAY_PREFIX:
        if msg.startswith(prefix):
            return kind, {}
    return ("run", {}) if _RUN.match(msg) else None


def classify_listener(msg):
    """(kind, data) for a listener line that counts, else None."""
    body = re.sub(r"^t=[\d.]+ ", "", msg)
    if body.startswith("SHADOW name wake"):
        return "wake_name", {}
    if body.startswith("SHADOW weak wake"):
        return "wake_weak", {}
    if body.startswith("WAKE "):
        return "wake", {}
    if body.startswith("MIC SILENT"):
        return "mic_silent", {}
    if body.startswith("MIC OK"):
        return "mic_ok", {}
    if _RETRY.search(body):
        return "asr_retry", {}
    return None


def classify_lamp(msg):
    m = re.sub(r"^iris-lamp: ", "", msg)
    if m == "connected":
        return "lamp_connect", {}
    if m == "connection dropped":
        return "lamp_drop", {}
    if m.startswith("connect failed"):
        return "lamp_fail", {}
    return None


def classify_dashboard(msg):
    m = _ACTION.match(msg)
    if m and m.group(1).startswith("lamp.") and m.group(2) == "ok":
        return "lamp_cmd", {}
    return None


CLASSIFIERS = {
    "iris-voice-relay": classify_relay,
    "iris-listen": classify_listener,
    "iris-lamp": classify_lamp,
    "iris-dashboard": classify_dashboard,
}


def events_from_text(text, classify):
    """Classified events [(local naive datetime, kind, data)] from journal text."""
    out = []
    for ts, msg in parse_journal(text):
        c = classify(msg)
        if c:
            out.append((ts.astimezone().replace(tzinfo=None), c[0], c[1]))
    return out


def percentile(values, q):
    """Linear-interpolated percentile (q 0 to 100) of a list of numbers; None when empty."""
    if not values:
        return None
    s = sorted(values)
    pos = (len(s) - 1) * q / 100.0
    lo, hi = math.floor(pos), math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def bucket_starts(now, window):
    """(list of naive local datetimes, step) for the window, the last bucket holding `now`."""
    unit, count = WINDOWS[window]
    if unit == "hour":
        last = now.replace(minute=0, second=0, microsecond=0)
        step = timedelta(hours=1)
    else:
        last = now.replace(hour=0, minute=0, second=0, microsecond=0)
        step = timedelta(days=1)
    return [last - step * (count - 1 - i) for i in range(count)], step


def bucket_label(start, window):
    return start.strftime("%H:00") if window == "24h" else start.strftime("%a %d")


class Window:
    """The buckets of one window and the events that fall into them."""

    def __init__(self, events, now, window):
        self.events = events
        self.window = window
        self.starts, self.step = bucket_starts(now, window)
        self.first = self.starts[0]
        self.end = self.starts[-1] + self.step

    def index(self, ts):
        if ts < self.first or ts >= self.end:
            return None
        return int((ts - self.first) / self.step)

    def series(self, unit, wanted):
        """Counts per bucket of the events of `unit` for which wanted(kind, data) holds."""
        out = [0] * len(self.starts)
        for ts, kind, data in self.events.get(unit, []):
            i = self.index(ts)
            if i is not None and wanted(kind, data):
                out[i] += 1
        return out

    def inside(self, unit):
        return [e for e in self.events.get(unit, []) if self.index(e[0]) is not None]


def _kind(name):
    return lambda kind, data: kind == name


def _wakes(w):
    name = w.series("iris-listen", _kind("wake_name"))
    weak = w.series("iris-listen", _kind("wake_weak"))
    total = w.series("iris-listen", _kind("wake"))
    other = [max(0, a - b - c) for a, b, c in zip(total, name, weak, strict=True)]
    return {"name": name, "weak": weak, "other": other}


def _latency(relay):
    values = {p: [] for p in PATHS}
    for _, kind, data in relay:
        if (
            kind == "answer"
            and data["path"] in values
            and data["first_audio"] is not None
        ):
            values[data["path"]].append(data["first_audio"])
    return {
        p: {"count": len(v), "p50": percentile(v, 50), "p95": percentile(v, 95)}
        for p, v in values.items()
    }


def _corpus(w, corpus):
    clips = [0] * len(w.starts)
    seconds = 0.0
    for ts, secs in corpus:
        i = w.index(ts)
        if i is not None:
            clips[i] += 1
            seconds += secs
    return {"clips": clips, "seconds": round(seconds, 1), "total": sum(clips)}


def _lamp(w):
    counts = Counter(k for _, k, _ in w.inside("iris-lamp"))
    return {
        "commands_from_dashboard": sum(
            1 for _, k, _ in w.inside("iris-dashboard") if k == "lamp_cmd"
        ),
        "connects": counts["lamp_connect"],
        "drops": counts["lamp_drop"],
        "connect_failures": counts["lamp_fail"],
    }


def _relay_counts(w, relay):
    counts = Counter(k for _, k, _ in relay)
    intents = Counter(d["name"] for _, k, d in relay if k == "local")
    return {
        "local_intents": sorted(intents.items(), key=lambda kv: (-kv[1], kv[0])),
        "hermes": {"runs": counts["run"], "failed": counts["run_failed"]},
        "fast": {
            "keepalive_failures": counts["keepalive_fail"],
            "keepalive_failure_series": w.series(
                "iris-voice-relay", _kind("keepalive_fail")
            ),
            "breaker_trips": counts["fast_off"],
        },
    }


def compute(events, corpus, now, window):
    """The numbers of the Stats tab for one window. `events` maps unit to event lists,
    `corpus` is [(datetime, seconds)]."""
    w = Window(events, now, window)
    relay = w.inside("iris-voice-relay")
    listener = Counter(k for _, k, _ in w.inside("iris-listen"))
    relay_series = "iris-voice-relay"
    return {
        "window": window,
        "labels": [bucket_label(s, window) for s in w.starts],
        "titles": [s.strftime("%Y-%m-%d %H:%M") for s in w.starts],
        "wakes": _wakes(w),
        "sessions_by_path": {
            p: w.series(
                relay_series, lambda k, d, p=p: k == "answer" and d["path"] == p
            )
            for p in PATHS
        },
        "dropped": {
            "background": w.series(relay_series, _kind("background_drop")),
            "heard": w.series(relay_series, _kind("heard_drop")),
        },
        "latency": _latency(relay),
        "asr_retries": listener["asr_retry"],
        "mic_silent": listener["mic_silent"],
        "lamp": _lamp(w),
        "corpus": _corpus(w, corpus),
        **_relay_counts(w, relay),
    }


# ---- sources -------------------------------------------------------------------------------

_cache = Cache(CACHE_TTL_S)


def fetch_unit_events(unit):
    """Seven days of one unit's journal, classified. Empty when journalctl is unavailable."""
    r = run(
        [
            "journalctl",
            "--user",
            "-u",
            unit,
            "--since",
            f"{SPAN_DAYS} days ago",
            "-o",
            "short-iso",
            "--no-pager",
        ],
        timeout=JOURNAL_TIMEOUT_S,
    )
    if not r.ok:
        return []
    return events_from_text(r.out, CLASSIFIERS[unit])


def corpus_index_path():
    base = os.environ.get("IRIS_DASH_CORPUS_DIR") or "~/.local/share/iris/corpus"
    return os.path.join(os.path.expanduser(base), "index.jsonl")


def _corpus_row(line):
    """(naive local datetime, seconds) of one index line, None when it does not parse."""
    try:
        row = json.loads(line)
        return local_naive(row["ms"] / 1000.0), float(row.get("s", 0))
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        return None


def read_corpus(path=None):
    """[(naive local datetime, seconds)] from index.jsonl; only the time and length are read."""
    try:
        with open(
            path or corpus_index_path(), encoding="utf-8", errors="replace"
        ) as fh:
            return [row for row in map(_corpus_row, fh) if row is not None]
    except OSError:
        return []


def cached_events(unit):
    return _cache.get(("events", unit), lambda: fetch_unit_events(unit))


def cached_corpus():
    return _cache.get(("corpus",), read_corpus)


def stats(window):
    """The Stats tab data for `window` ("24h" or "7d")."""
    if window not in WINDOWS:
        raise ValueError("window must be 24h or 7d")
    events = {unit: cached_events(unit) for unit in CLASSIFIERS}
    return compute(events, cached_corpus(), now_local(), window)


def corpus_today():
    """(clips, seconds) kept since local midnight."""
    midnight = now_local().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [s for ts, s in cached_corpus() if ts >= midnight]
    return len(rows), round(sum(rows), 1)


def reset_caches():
    _cache.clear()
