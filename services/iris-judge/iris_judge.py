#!/usr/bin/env python3
"""iris-judge: decides with a local model whether talk the wake rule ignored was meant for Iris.

The listener writes every decoded utterance to ROOM_DIR/YYYY-MM-DD/ (UTC day of the speech;
`<ms>.wav`, then `<ms>.json`). The wake rule takes a name that stands first or last; this daemon looks at the rest ("route":
"ignored"), asks the local model whether the last utterance is addressed to Iris, and on a yes
spools it as a judged wake session for the relay (`origin` wake, `judged` true), which checks the
voice before anything runs.

Before the model is asked, a plain rule looks for a request that needs no judging (`plain_request`):
a whole lamp or timer command whose name was lost or misheard ("Turn off the lamp, Cyrus"), or a
request straight after her name inside a longer line. It works with no model at all.

  iris-judge run                      the daemon
  iris-judge bench --cases FILE       score the prompt on a case file, optionally beside the rule
  iris-judge report [--days N]        a markdown report of the judge's log and the relay's outcomes
  iris-judge prune                    free disk: oldest room days (only over the limits), trim the logs

A line said while he is in a conversation with Iris (an exchange in IRIS_DIALOG_FILE within IRIS_JUDGE_CONVO_S, or
a wake, bare or follow line of his, in the last IRIS_JUDGE_CONVO_ROOM_S seconds) goes to the model in
every mode but `off`, with that conversation in the prompt.

Standard library only. Settings and files: docs/voice/wake-free.md.
"""

import argparse
import collections
import contextlib
import datetime
import importlib.util
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

MODES = ("name", "all", "alternate", "off")
NAME = "iris"
NAME_WORDS = frozenset(
    {"irish", "friday"}
)  # mishearings that are further than one edit away
IT_IS = re.compile(r"\bit is\b")  # a slow "Iris" decodes as "it is"
ANSWERED_ROUTES = frozenset(
    {"wake", "bare", "follow"}
)  # the relay answers these itself
DIALOG_SHOWN = 4  # exchanges of the conversation shown to the model, the newest
DIALOG_SLACK_MS = 5000  # an exchange may end this long after the candidate was heard
DIALOG_REPLY_CHARS = 200  # characters of her reply shown
QUEUE_MAX = 3  # candidates waiting for the model; the oldest is shed beyond this
BACKOFF_S = 30.0  # quiet period after a connection error
UNPARSED_MAX = (
    5  # answers in a row that are neither YES nor NO before the model is left alone
)
UNPARSED_BACKOFF_S = 600.0  # and for how long
DIR_SETTLE_NS = 100_000_000  # a day directory changed this recently is listed again
DEFAULT_URL = "http://127.0.0.1:8099/v1/chat/completions"
DEFAULT_MODEL = "qwen3.8-27b"

SYSTEM_PROMPT = (
    "You are the ears of a home assistant named Iris. You see the output of a speech "
    "recogniser listening to a room, so the words can be garbled. Her name is often misheard: "
    'as "it is", "Eris", "Iri", "here it is" and the like.\n'
    "Decide whether the LAST utterance is addressed to Iris: a request, a greeting or a "
    "question to her (a thank-you or goodbye said to her counts, and 'that' or 'it' may "
    "refer to an earlier line). Her name may be anywhere in it, or be an obvious mishearing "
    "of it; use the earlier lines to judge. A sentence that only mentions her or talks about "
    "her, TV or film dialogue, song lyrics, and talk to another person are NOT for her. When "
    'unsure, it is not for her. A greeting or request that starts with an odd "it is" or '
    '"here it is" where a name would stand ("hey it is, play some music") is her name '
    'misheard: YES. "It is" inside an ordinary statement ("it is going to rain") is not.\n'
    "Answer with exactly one word: YES or NO."
)

# Added to SYSTEM_PROMPT, only for a line said while he has been talking with Iris.
CONVO_RULE = (
    "\nHe has been talking with Iris in the last few minutes (see his conversation with her). "
    "While that is so, a request, correction, change or question that continues that conversation "
    "is for her even without her name, and when it plausibly does, answer YES: after she started "
    'music, "play from the playlist X" or "something slower"; after a weather answer, "and '
    'tomorrow?"; after a timer, "make it ten". Song lyrics, TV dialogue, talk to another person, '
    'and talk ABOUT Iris ("I asked Iris to play music earlier") are still NO.'
)


# ---------------------------------------------------------------- settings


def warn(message):
    """One line on stderr (the journal)."""
    print(f"iris-judge: {message}", file=sys.stderr, flush=True)


def env_float(name, default):
    """The number in environment variable `name`; `default` (and a log line) when it is set but
    not a finite number above zero, `default` when it is unset."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        warn(f"{name}={raw!r} is not a number above zero, using {default}")
        return float(default)
    return value


def env_int(name, default, minimum=1):
    """The whole number in environment variable `name`, at least `minimum`; `default` (and a log
    line) when it is set but is not, `default` when it is unset."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return int(default)
    try:
        value = int(raw)
    except ValueError:
        value = minimum - 1
    if value < minimum:
        warn(
            f"{name}={raw!r} is not a whole number of at least {minimum}, using {default}"
        )
        return int(default)
    return value


def home_path(*parts):
    """A path under the home directory."""
    return os.path.join(os.path.expanduser("~"), *parts)


def room_dir():
    """The listener's room log directory."""
    return os.environ.get("ROOM_DIR") or home_path(".local/share/iris/room")


def spool_dir():
    """The spool directory the relay reads."""
    return os.environ.get("SPOOL_DIR") or home_path(".local/share/iris/voice-spool")


def judge_dir():
    """Where the judge keeps its log, and where the relay appends outcomes."""
    return os.environ.get("IRIS_JUDGE_DIR") or home_path(".local/share/iris/judge")


def cases_path():
    """The benchmark cases the install puts beside the data."""
    return home_path(".local/share/iris/judge-cases.jsonl")


def mode_file():
    """The file that sets the mode while the daemon runs."""
    return os.environ.get("IRIS_JUDGE_MODE_FILE") or home_path(
        ".config/iris/judge-mode"
    )


def dialog_path():
    """The conversation the relay exports (IRIS_DIALOG_FILE)."""
    return os.environ.get("IRIS_DIALOG_FILE") or os.path.join(
        judge_dir(), "dialog.json"
    )


def now_ms():
    """Unix milliseconds."""
    return int(time.time() * 1000)


def utc_day(ms):
    """The UTC calendar day of a unix-ms timestamp, YYYY-MM-DD: the room log's day directory."""
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.UTC).strftime("%Y-%m-%d")


def is_ms_stem(stem):
    """Whether `stem` is a millisecond stamp: ASCII digits only."""
    return stem.isascii() and stem.isdigit()


def list_dir(path):
    """The names in directory `path`; none when it is missing or unreadable."""
    try:
        return os.listdir(path)
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            warn(f"cannot list {path}: {exc}")
        return []


DAY_MS = 86_400_000
DAY_DIR = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


# ---------------------------------------------------------------- eligibility and mode


def edit_distance_within(a, b, limit=1):
    """Whether the Levenshtein distance of `a` and `b` is at most `limit` (1 is all it is used for)."""
    if abs(len(a) - len(b)) > limit:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] <= limit


def words_of(text):
    """The lower-case words of `text`."""
    return re.findall(r"[a-z']+", text.lower())


def name_like(text):
    """Whether `text` holds her name or a sound-alike: a word one edit from "iris", "irish",
    "friday", or the phrase "it is"."""
    lowered = text.lower()
    if IT_IS.search(lowered):
        return True
    for word in words_of(lowered):
        if word in NAME_WORDS or edit_distance_within(word, NAME, 1):
            return True
    return False


def eligible(mode, text):
    """Whether a candidate goes to the model in `mode` (`name` or `all`)."""
    if mode == "all":
        return True
    if mode == "name":
        return name_like(text)
    return False


def alternate_mode(ts=None):
    """`all` on odd local days of the year, `name` on even ones."""
    day = time.localtime(ts).tm_yday
    return "all" if day % 2 == 1 else "name"


def load_mode(ts=None):
    """The effective mode now: `name`, `all` or `off`. The first word of the mode file wins,
    then IRIS_JUDGE_MODE, then `alternate`; an unknown word is skipped."""
    try:
        with open(mode_file(), encoding="utf-8") as fh:
            from_file = fh.read()
    except OSError:
        from_file = ""
    sources = [from_file, os.environ.get("IRIS_JUDGE_MODE", "")]
    for raw in sources:
        words = raw.split()
        if words and words[0].lower() in MODES:
            chosen = words[0].lower()
            return alternate_mode(ts) if chosen == "alternate" else chosen
    return alternate_mode(ts)


def load_dialog(path=None):
    """The relay's recent exchanges, oldest first, as (at_ms, said, reply). A missing, partial or
    invalid file, or an entry that is not `{"at": number, "said": text, "reply": text}`, counts as
    no conversation (the entry is skipped)."""
    try:
        with open(path or dialog_path(), encoding="utf-8") as fh:
            data = json.loads(fh.read())
        raw = data["exchanges"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if not isinstance(raw, list):
        return []
    found = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        at, said, reply = item.get("at"), item.get("said"), item.get("reply", "")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        if not math.isfinite(at) or not isinstance(said, str) or not said.strip():
            continue
        found.append((int(at * 1000), said, reply if isinstance(reply, str) else ""))
    return sorted(found, key=lambda e: e[0])


def squash(text, limit):
    """`text` on one line, at most `limit` characters."""
    return " ".join(str(text).split())[:limit]


# ---------------------------------------------------------------- the rule


def load_intents():
    """The relay's command matcher (iris_intents.py): beside this file when installed, in the
    relay's folder in a checkout. None, with a line in the journal, when there is none: the rule
    then finds nothing."""
    here = os.path.dirname(os.path.realpath(__file__))
    for folder in (here, os.path.join(here, "..", "iris-voice-relay")):
        path = os.path.join(folder, "iris_intents.py")
        if os.path.exists(path):
            spec = importlib.util.spec_from_file_location("iris_intents", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module  # its NamedTuples look their module up
            spec.loader.exec_module(module)
            return module
    warn("no iris_intents.py: commands without her name are not looked for")
    return None


INTENTS = load_intents()
HER_NAME = re.compile(r"\biris(?:'s)?\b", re.IGNORECASE)
# Words that open a request when they come straight after her name.
REQUEST_STARTS = frozenset(
    [
        "what",
        "what's",
        "whats",
        "when",
        "where",
        "who",
        "how",
        "why",
        "which",
        "play",
        "pause",
        "stop",
        "resume",
        "skip",
        "turn",
        "switch",
        "set",
        "tell",
        "remind",
        "add",
        "send",
        "give",
        "find",
        "search",
        "put",
        "mute",
        "unmute",
        "volume",
        "please",
        "lamp",
        "brighten",
        "make",
        "open",
        "start",
        "check",
        "show",
    ]
)
ONE_WORD_REQUESTS = frozenset({"stop", "pause", "resume", "skip", "mute", "unmute"})
# A word straight before her name that makes it talk about her ("I asked Iris what time it is").
ABOUT_HER = re.compile(
    r"\b(?:ask|asks|asked|asking|tell|tells|told|telling|let|lets|make|makes|made|have|had|got"
    r"|see|saw|hear|heard|show|showed|with|for|about|that|if|when|how|why|what|the|an?|my|your"
    r"|this|like|called|named|and)\W*$",
    re.IGNORECASE,
)
ASKS_YOU = re.compile(r"(?:can|could|will|would) you\b", re.IGNORECASE)
# "Turn off the lamp, Iris" loses its last two words together ("the ram service", "the vampire
# iris"). What is left is a switch and a name-like ending, and the lamp is all she can switch.
SWITCH = re.compile(r"(?:turn|switch|put) (on|off|of) (?:the |my )?([a-z ]+)")
SWITCHED_MAX_WORDS = 3
NAME_SOUND = re.compile(r"\b(?:irish|service|iras|eris|ires)$|(?:iris|irus|yrus)$")
# Things of their own that may stand before "service" and the like: never read as the lamp.
NOT_THE_LAMP = re.compile(
    r"\b(?:tv|television|music|songs?|volume|timers?|alarms?|fan|ac|wi ?fi|internet|computer"
    r"|laptop|pc|phone|screen|monitors?|mic|microphone|speakers?|camera|heater|geyser|servers?"
    r"|notifications?|bluetooth|vpn|proxy|engine|car|water|gas|oven|heating|customer|web)\b"
)


def own_command(text):
    """Whether `text` is, as a whole, a lamp or timer command of the relay: harmless, undone in a
    word, and not something said to another person. The relay runs music commands without her
    name by itself."""
    found = INTENTS.match(text) if INTENTS else None
    return found is not None and found.name.startswith(("lamp_", "timer_"))


def opens_request(text):
    """Whether `text`, what follows her name, starts like a request to her."""
    said = [w.strip(",.!?") for w in text.lower().replace("\u2019", "'").split()]
    if len(said) < 2:
        return bool(said) and said[0] in ONE_WORD_REQUESTS
    return said[0] in REQUEST_STARTS or ASKS_YOU.match(text) is not None


def misheard_switch(text):
    """ "turn on the lamp" or "turn off the lamp" when `text` is a switch whose object ends in
    something that sounds like her name, else None."""
    found = SWITCH.fullmatch(INTENTS.normalize(text)) if INTENTS else None
    if not found or len(found[2].split()) > SWITCHED_MAX_WORDS:
        return None
    if not NAME_SOUND.search(found[2]) or NOT_THE_LAMP.search(found[2]):
        return None
    return f"turn {'on' if found[1] == 'on' else 'off'} the lamp"


def plain_request(text):
    """(request, named) when `text`, a line the wake rule ignored, plainly holds a request to her,
    else None. `named` says her name stands right before it. Only his voice may run it: the
    relay scores every judged session and drops one without a score."""
    if own_command(text):
        return text, False
    names = list(HER_NAME.finditer(text))
    if names and not ABOUT_HER.search(text[: names[-1].start()]):
        after = text[names[-1].end() :].strip(" ,.!?;:-")
        if opens_request(after):
            return after, True
    switch = misheard_switch(text)
    return (switch, False) if switch else None


# ---------------------------------------------------------------- the model


class JudgeError(Exception):
    """The model could not be asked. `connection` is true when it looks down (back off), false
    for a slow or odd answer."""

    def __init__(self, message, connection=False):
        super().__init__(message)
        self.connection = connection


def build_user_prompt(context, text, dialog=None):
    """The user message: earlier lines with their age in seconds, oldest first, then the last
    utterance. `context` is a list of (seconds_ago, text). `dialog` is None outside a
    conversation with Iris (the message is then the same as it always was) and a list of
    (seconds_ago, said, reply) in one, which goes first as his conversation with her."""
    lines = []
    if dialog is not None:
        lines.append("His conversation with Iris, oldest first:")
        for age, said, reply in dialog:
            lines.append(f"[{age:.0f} s ago] He: {squash(said, 300)}")
            if reply.strip():
                lines.append(f"Iris: {squash(reply, DIALOG_REPLY_CHARS)}")
        if not dialog:
            lines.append("(nothing yet)")
        lines.append("")
    lines.append("Earlier in the room, oldest first:")
    if context:
        lines.extend(f"[{age:.0f} s ago] {line}" for age, line in context)
    else:
        lines.append("(nothing)")
    lines += [
        "",
        "LAST utterance:",
        "<<<",
        text,
        ">>>",
        "",
        "Is the LAST utterance for Iris? YES or NO.",
    ]
    return "\n".join(lines)


def system_prompt(dialog=None):
    """The system message: SYSTEM_PROMPT, plus CONVO_RULE in a conversation (`dialog` not None)."""
    return SYSTEM_PROMPT if dialog is None else SYSTEM_PROMPT + CONVO_RULE


def ask_model(url, model, context, text, timeout, dialog=None):
    """One chat completion; the model's reply text. `dialog` is as for build_user_prompt.
    Raises JudgeError."""
    body = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt(dialog)},
                {
                    "role": "user",
                    "content": build_user_prompt(context, text, dialog),
                },
            ],
            "temperature": 0,
            "max_tokens": 8,
            "chat_template_kwargs": {"enable_thinking": False},
        }
    ).encode()
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            payload = json.load(resp)
        return str(payload["choices"][0]["message"]["content"])
    except TimeoutError as exc:
        raise JudgeError(f"timeout: {exc}") from exc
    except urllib.error.HTTPError as exc:
        raise JudgeError(f"http {exc.code}", connection=exc.code >= 500) from exc
    except urllib.error.URLError as exc:
        slow = isinstance(exc.reason, TimeoutError)
        raise JudgeError(f"{exc.reason}", connection=not slow) from exc
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise JudgeError(
            f"bad answer: {exc}", connection=isinstance(exc, ConnectionError)
        ) from exc


def parse_verdict(reply):
    """`yes`, `no` or `unparsed` from the model's reply: its first word, upper-cased."""
    words = re.findall(r"[A-Za-z]+", reply or "")
    if not words:
        return "unparsed"
    first = words[0].upper()
    return {"YES": "yes", "NO": "no"}.get(first, "unparsed")


def is_late(heard_ms, answered_ms, max_age_s):
    """Whether an answer at `answered_ms` is too old to act on for speech that ended at `heard_ms`."""
    return heard_ms > 0 and (answered_ms - heard_ms) > max_age_s * 1000


# ---------------------------------------------------------------- spool


_tmp_counter = itertools.count()


def _private_opener(path, flags):
    """An `open` opener that creates the file with mode 0600."""
    return os.open(path, flags, 0o600)  # nosafe: SAFE401


def _write_temp(directory, ext, data):
    """Write `data` to a temp file of this process in `directory`; its path."""
    path = os.path.join(directory, f".{os.getpid()}-{next(_tmp_counter)}.{ext}.tmp")
    with open(path, "xb", opener=_private_opener) as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    return path


def _link_new(tmp, dest):
    """Give `tmp` the name `dest` without ever replacing a file: False when the name is taken."""
    try:
        os.link(tmp, dest)
    except FileExistsError:
        return False
    return True


def publish_session(spool, wav_src, text, heard_ms, mode, spooled_ms=None, extra=None):
    """Put one judged session into `spool`: `<ms>.wav`, then `<ms>.json`, each made under a temp
    name and linked to its final name, so a name that is taken moves the session to the next
    millisecond and nothing is replaced. The json comes last. `extra` holds more keys for it:
    "judge_reason" (`conversation` or `rule`) and "name_at" (where her name stood, as the listener
    writes it). Returns the ms used."""
    os.makedirs(spool, exist_ok=True)
    with open(wav_src, "rb") as fh:
        wav = fh.read()
    wav_tmp = _write_temp(spool, "wav", wav)
    spooled = now_ms() if spooled_ms is None else spooled_ms
    try:
        for ms in range(spooled, spooled + 1000):
            wav_dest = os.path.join(spool, f"{ms}.wav")
            json_dest = os.path.join(spool, f"{ms}.json")
            if os.path.exists(json_dest) or not _link_new(wav_tmp, wav_dest):
                continue
            body = json.dumps(
                {
                    "text": text,
                    "audio": f"{ms}.wav",
                    "origin": "wake",
                    "judged": True,
                    "judge_mode": mode,
                    **(extra or {}),
                    "heard_ms": heard_ms,
                    "spooled_ms": spooled,
                }
            ).encode()
            json_tmp = _write_temp(spool, "json", body + b"\n")
            try:
                if _link_new(json_tmp, json_dest):
                    return ms
            finally:
                os.unlink(json_tmp)
            os.unlink(
                wav_dest
            )  # the json name was taken: give the wav back and move on
    finally:
        os.unlink(wav_tmp)
    raise OSError("no free name in the spool after 1000 tries")


# ---------------------------------------------------------------- the log


def append_jsonl(path, obj):
    """Append one JSON line to `path`, in a private directory; never raises."""
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path, "a", encoding="utf-8", opener=_private_opener) as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"iris-judge: cannot write {path}: {exc}", file=sys.stderr, flush=True)


def read_jsonl(path):
    """The objects of a JSON lines file; lines that do not parse are skipped, a missing file is empty."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    return [obj for obj in map(_parse_line, lines) if obj is not None]


def _parse_line(line):
    """The dict a JSON line holds, None for anything else."""
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


# ---------------------------------------------------------------- the daemon


class Config:
    """Settings read from the environment once, when the daemon starts."""

    def __init__(self):
        self.url = os.environ.get("IRIS_JUDGE_URL", DEFAULT_URL).strip()
        self.model = (
            os.environ.get("IRIS_JUDGE_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
        )
        self.context_n = env_int("IRIS_JUDGE_CONTEXT_N", 6, minimum=0)
        self.context_s = env_float("IRIS_JUDGE_CONTEXT_S", 120.0)
        self.timeout_s = env_float("IRIS_JUDGE_TIMEOUT_S", 4.0)
        self.max_age_s = env_float("IRIS_JUDGE_MAX_AGE_S", 6.0)
        self.convo_s = env_float("IRIS_JUDGE_CONVO_S", 180.0)
        self.convo_room_s = env_float("IRIS_JUDGE_CONVO_ROOM_S", 45.0)
        self.max_per_min = env_int("IRIS_JUDGE_MAX_PER_MIN", 20)
        self.log_days = env_int("IRIS_JUDGE_LOG_DAYS", 30)


class Job:
    """One candidate waiting for the model."""

    def __init__(self, entry, mode, context, dialog=None):
        self.entry = entry
        self.mode = mode
        self.context = context  # [(seconds_ago, text)]
        self.dialog = (
            dialog  # [(seconds_ago, said, reply)] in a conversation, else None
        )


class Judge:
    """The poller's and the worker's shared state. `poll_once` reads new room files and queues
    candidates; `work_one` takes the oldest and settles it. `ask` is the model call, replaceable."""

    def __init__(self, config, room, spool, jdir, ask=None, start_ms=None):
        self.config = config
        self.room = room
        self.spool = spool
        self.log_path = os.path.join(jdir, "log.jsonl")
        self.ask = ask or ask_model
        self.last_ms = now_ms() if start_ms is None else start_ms
        self.history = collections.deque()  # (heard_ms, text), any route
        self.answered = collections.deque(
            maxlen=64
        )  # heard_ms of wake, bare and follow talk
        self.recent = (
            collections.deque()
        )  # clock() of candidates accepted in the last minute
        self.clock = time.monotonic  # replaceable, for the rate cap
        self.jobs = collections.deque()
        self.cond = threading.Condition()
        self.backoff_until = 0.0
        self.unparsed = 0  # answers in a row that were neither YES nor NO
        self.first_failure = {}
        self.listed = {}  # day directory -> its mtime when it was last listed

    # -- poller side

    def poll_once(self):
        """Read the room files newer than the last one handled, oldest first, from today's and
        yesterday's day directories (UTC) only. A json that does not parse yet is retried for
        2 s (it may be mid-write), then skipped. A directory is listed only when its mtime says a
        name may have been added: a busy day holds thousands of files."""
        now = now_ms()
        stamped, listed = [], {}
        for day in (utc_day(now - DAY_MS), utc_day(now)):
            folder = os.path.join(self.room, day)
            try:
                mtime = os.stat(folder).st_mtime_ns
            except OSError:
                mtime = None
            if mtime is not None:
                if mtime == self.listed.get(folder):
                    continue
                # Timestamps are coarse: a name added in the same tick as the last one would
                # not move the mtime, so only a directory that has been still is remembered.
                if time.time_ns() - mtime > DIR_SETTLE_NS:
                    listed[folder] = mtime
            for n in list_dir(folder):
                if n.endswith(".json") and not n.startswith(".") and is_ms_stem(n[:-5]):
                    ms = int(n[:-5])
                    if ms > self.last_ms:
                        stamped.append((ms, folder, n))
        stamped.sort()
        handled = 0
        for ms, folder, name in stamped:
            entry = self.read_entry(folder, name, ms)
            if entry is False:
                listed = {}  # look again: the file may be finished without a new name
                break  # not readable yet: keep the order, try again next poll
            self.last_ms = ms
            handled += 1
            if entry:
                self.consider(entry)
        self.listed.update(listed)
        return handled

    def read_entry(self, folder, name, ms):
        """The room json as a dict, None when it is given up on, False when it may still appear whole."""
        path = os.path.join(folder, name)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.loads(fh.read())
        except (OSError, ValueError) as exc:
            first = self.first_failure.setdefault(path, time.monotonic())
            if time.monotonic() - first < 2.0:
                return False
            del self.first_failure[path]
            warn(f"skipping {name}: {exc}")
            return None
        if not isinstance(data, dict):
            warn(f"skipping {name}: not an object")
            return None
        self.first_failure.pop(path, None)
        data["_ms"] = ms
        data["_dir"] = folder
        return data

    def context_for(self, heard_ms, mark=False):
        """The earlier utterances inside the window, oldest first, as (seconds ago, text). With
        `mark` (a conversation) the ones said to her (route wake, bare or follow) start with
        "(to Iris) "."""
        limit = self.config.context_s * 1000
        recent = [
            (heard_ms - h, f"(to Iris) {t}" if mark and h in self.answered else t)
            for h, t in self.history
            if 0 <= heard_ms - h <= limit
        ]
        recent = recent[-self.config.context_n :] if self.config.context_n else []
        return [(age / 1000.0, t) for age, t in recent]

    def conversation(self, heard_ms):
        """The conversation with Iris that an utterance heard at `heard_ms` is part of: None when
        he has not been talking with her, else a list of (seconds ago, said, reply), the newest
        DIALOG_SHOWN exchanges the relay exported, oldest first (empty when only a line of his
        to her in the room log shows it, the relay not having finished that exchange). He has
        when an exchange ended at most IRIS_JUDGE_CONVO_S seconds before (and at most
        DIALOG_SLACK_MS after: older and newer ones are never shown), or a wake, bare or follow
        line of his was heard at most IRIS_JUDGE_CONVO_ROOM_S seconds before."""
        window = self.config.convo_s * 1000
        room = self.config.convo_room_s * 1000
        dialog = [
            e for e in load_dialog() if -DIALOG_SLACK_MS <= heard_ms - e[0] <= window
        ]
        said_to_her = any(0 <= heard_ms - h <= room for h in tuple(self.answered))
        if not dialog and not said_to_her:
            return None
        return [
            (max(0, heard_ms - at) / 1000.0, said, reply)
            for at, said, reply in dialog[-DIALOG_SHOWN:]
        ]

    def consider(self, entry):
        """One utterance: queue it when it is a candidate, then remember it as context. Her own
        speech (`speaking`) is neither."""
        if entry.get("speaking") is True:
            return
        text = str(entry.get("text") or "").strip()
        heard_ms = entry.get("heard_ms")
        heard_ms = (
            heard_ms if isinstance(heard_ms, int) and heard_ms > 0 else entry["_ms"]
        )
        entry["heard_ms"] = heard_ms
        entry["text"] = text
        if not text:
            return
        if entry.get("route") in ANSWERED_ROUTES:
            self.answered.append(heard_ms)
        try:
            if entry.get("route") == "ignored":
                self.judge_candidate(entry, text, heard_ms)
        finally:
            self.history.append((heard_ms, text))
            while len(self.history) > 64:
                self.history.popleft()

    def judge_candidate(self, entry, text, heard_ms):
        """Queue a candidate (a line the rule ignored) when the mode or a conversation with Iris
        says it goes to the model; log the others. The history does not hold it yet."""
        mode = load_mode()
        if mode == "off":
            return
        request = plain_request(text)
        if request is not None:
            self.take_plain(entry, mode, *request)
            return
        dialog = self.conversation(heard_ms)
        convo = dialog is not None
        context = self.context_for(heard_ms, mark=convo)
        like = name_like(text)
        if not (convo or eligible(mode, text)):
            self.record(entry, mode, sent=False, verdict="skipped")
            return
        if self.over_cap(like):
            self.record(entry, mode, sent=False, verdict="shed", convo=convo)
            return
        self.enqueue(Job(entry, mode, context, dialog))

    def take_plain(self, entry, mode, request, named):
        """Spool `request`, found by the rule in `entry`, without asking the model."""
        verdict, spooled = "rule", False
        if is_late(entry["heard_ms"], now_ms(), self.config.max_age_s):
            verdict = "late"
        else:
            spooled = self.spool_yes(
                entry, mode, "rule", request, "first" if named else None
            )
        self.record(entry, mode, sent=False, verdict=verdict, spooled=spooled)
        print(f"judge rule verdict={verdict} spooled={int(spooled)}", flush=True)

    def over_cap(self, like):
        """Whether a candidate goes over the rate cap (IRIS_JUDGE_MAX_PER_MIN accepted in the last
        minute; a name-like one may go on up to twice that, a conversation one has no priority). One
        that is let through is counted."""
        now, cap = self.clock(), self.config.max_per_min
        while self.recent and now - self.recent[0] > 60.0:
            self.recent.popleft()
        if len(self.recent) < cap or (like and len(self.recent) < 2 * cap):
            self.recent.append(now)
            return False
        return True

    def superseded(self, entry):
        """Whether wake, bare or follow talk arrived after `entry` (within IRIS_JUDGE_MAX_AGE_S of
        it): the relay already has that, so a spooled yes would answer twice."""
        heard = entry["heard_ms"]
        limit = heard + int(self.config.max_age_s * 1000)
        return any(heard < h <= limit for h in tuple(self.answered))

    def enqueue(self, job):
        """Add a job; beyond QUEUE_MAX waiting, the oldest is shed."""
        shed = None
        with self.cond:
            self.jobs.append(job)
            if len(self.jobs) > QUEUE_MAX:
                shed = self.jobs.popleft()
            self.cond.notify()
        if shed is not None:
            self.record(
                shed.entry,
                shed.mode,
                sent=False,
                verdict="shed",
                convo=shed.dialog is not None,
            )

    # -- worker side

    def record(
        self, entry, mode, sent, verdict, latency=None, spooled=False, convo=False
    ):
        """One log line for a candidate, with its text only when it was sent to the model; a short
        line without the text for the journal when it was sent. `convo` (he was in a conversation
        with Iris) adds "convo": true to the line and `convo=1` to the journal's."""
        text = entry["text"]
        like = name_like(text)
        words = len(text.split())
        append_jsonl(
            self.log_path,
            {
                "heard_ms": entry["heard_ms"],
                "mode": mode,
                "sent": sent,
                "verdict": verdict,
                "latency_s": None if latency is None else round(latency, 3),
                "words": words,
                "name_like": like,
                "spooled": spooled,
                **({"convo": True} if convo else {}),
                **({"text": text} if sent else {}),
            },
        )
        if sent:
            lat = "-" if latency is None else f"{latency:.2f}s"
            print(
                f"judge mode={mode} verdict={verdict} latency={lat} words={words} "
                f"spooled={int(spooled)}" + (" convo=1" if convo else ""),
                flush=True,
            )

    def work_one(self, wait_s=0.0):
        """Settle the oldest queued candidate; False when none arrived within `wait_s`."""
        with self.cond:
            if not self.jobs and wait_s:
                self.cond.wait(wait_s)
            if not self.jobs:
                return False
            job = self.jobs.popleft()
        try:
            self.settle(job)
        except Exception as exc:  # noqa: BLE001 (one bad candidate must not stop the daemon)
            warn(f"candidate failed: {exc!r}")
        return True

    def settle(self, job):
        """Ask the model about `job` and spool it on a timely yes."""
        entry, cfg = job.entry, self.config
        convo = job.dialog is not None
        if is_late(entry["heard_ms"], now_ms(), cfg.max_age_s):
            self.record(entry, job.mode, sent=False, verdict="late", convo=convo)
            return
        if not cfg.url or time.monotonic() < self.backoff_until:
            self.record(entry, job.mode, sent=False, verdict="error", convo=convo)
            return
        started = time.monotonic()
        extra = {"dialog": job.dialog} if convo else {}
        try:
            reply = self.ask(
                cfg.url, cfg.model, job.context, entry["text"], cfg.timeout_s, **extra
            )
        except JudgeError as exc:
            latency = time.monotonic() - started
            if exc.connection:
                self.backoff_until = time.monotonic() + BACKOFF_S
            warn(f"model error: {exc}")
            self.record(
                entry,
                job.mode,
                sent=True,
                verdict="error",
                latency=latency,
                convo=convo,
            )
            return
        latency = time.monotonic() - started
        verdict = parse_verdict(reply)
        self.count_unparsed(verdict)
        if verdict == "yes" and is_late(entry["heard_ms"], now_ms(), cfg.max_age_s):
            verdict = "late"
        if verdict == "yes" and self.superseded(entry):
            verdict = "superseded"
        spooled = False
        if verdict == "yes":
            spooled = self.spool_yes(entry, job.mode, "conversation" if convo else None)
        self.record(
            entry,
            job.mode,
            sent=True,
            verdict=verdict,
            latency=latency,
            spooled=spooled,
            convo=convo,
        )

    def count_unparsed(self, verdict):
        """Leave the model alone for UNPARSED_BACKOFF_S, with a line in the journal, after
        UNPARSED_MAX answers in a row that were neither YES nor NO: the server runs a model that
        cannot do this job (one that thinks first, say), and asking on only loads it."""
        self.unparsed = self.unparsed + 1 if verdict == "unparsed" else 0
        if self.unparsed >= UNPARSED_MAX:
            self.unparsed = 0
            self.backoff_until = time.monotonic() + UNPARSED_BACKOFF_S
            warn(
                f"{UNPARSED_MAX} answers in a row were neither YES nor NO: is "
                f"{self.config.model} what the server runs? Not asking for "
                f"{UNPARSED_BACKOFF_S:.0f} s"
            )

    def spool_yes(self, entry, mode, reason=None, text=None, name_at=None):
        """Spool a yes (`reason`: "conversation" for one said in a conversation with Iris, "rule"
        for one of plain_request, whose request is `text`); False (and a line on stderr) when
        the recording or the spool is not usable."""
        extra = {
            **({"judge_reason": reason} if reason else {}),
            **({"name_at": name_at} if name_at else {}),
        }
        wav = os.path.join(
            entry.get("_dir") or self.room,
            str(entry.get("wav") or f"{entry['_ms']}.wav"),
        )
        try:
            publish_session(
                self.spool,
                wav,
                text or entry["text"],
                entry["heard_ms"],
                mode,
                extra=extra,
            )
        except OSError as exc:
            warn(f"cannot spool: {exc}")
            return False
        return True


def run_daemon():
    """`iris-judge run`: poll the room log forever, judge in one worker thread."""
    judge = Judge(Config(), room_dir(), spool_dir(), judge_dir())
    if not judge.config.url:
        print(
            "iris-judge: IRIS_JUDGE_URL is empty: no model, nothing is judged",
            flush=True,
        )
    print(
        f"iris-judge up: room {judge.room}, spool {judge.spool}, model {judge.config.model}, "
        f"mode now {load_mode()}",
        flush=True,
    )

    def worker():
        while True:
            judge.work_one(wait_s=1.0)

    threading.Thread(target=worker, daemon=True).start()
    while True:
        judge.poll_once()
        time.sleep(0.1)


# ---------------------------------------------------------------- bench


def percentile(values, p):
    """Nearest-rank percentile `p` (0 to 100) of `values`; None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * p // 100))
    return ordered[int(rank) - 1]


def fmt_num(value, digits=2):
    """A number for a table cell; `-` when there is none."""
    return "-" if value is None else f"{value:.{digits}f}"


def valid_dialog(dialog):
    """Whether a case's "dialog" is a list of {"ago": seconds, "said": text, "reply": text}."""
    return isinstance(dialog, list) and all(
        isinstance(d, dict)
        and isinstance(d.get("ago"), (int, float))
        and not isinstance(d.get("ago"), bool)
        and isinstance(d.get("said"), str)
        and isinstance(d.get("reply", ""), str)
        for d in dialog
    )


def load_cases(path):
    """The cases of a jsonl file."""
    cases = []
    with open(path, encoding="utf-8") as fh:
        for number, line in enumerate(fh, 1):
            if not line.strip():
                continue
            case = json.loads(line)
            if not isinstance(case.get("text"), str) or not isinstance(
                case.get("for_iris"), bool
            ):
                raise TypeError(f"{path}:{number}: a case needs text and for_iris")
            case.setdefault("context", [])
            if "dialog" in case and not valid_dialog(case["dialog"]):
                raise TypeError(
                    f"{path}:{number}: dialog is a list of {{ago, said, reply}}"
                )
            cases.append(case)
    return cases


def rule_verdicts(binary, cases):
    """The wake rule's verdict per case (True when it wakes), from `iris-listen --match`."""
    lines = "".join(" ".join(c["text"].split()) + "\n" for c in cases)
    out = subprocess.run(
        [binary, "--match"],
        input=lines,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    verdicts = [row.split("\t", 1)[0] == "wake" for row in out.stdout.splitlines()]
    if len(verdicts) != len(cases):
        raise ValueError(
            f"{binary} --match answered {len(verdicts)} lines for {len(cases)} cases"
        )
    return verdicts


def bench_context(case):
    """A case's context lines with invented ages, 6 s apart, the newest 6 s before the text."""
    lines = case["context"]
    return [(6.0 * (len(lines) - i), t) for i, t in enumerate(lines)]


def bench_dialog(case):
    """A case's conversation with Iris as build_user_prompt takes it, oldest first (the case
    lists "ago" seconds before the text); None for a case with none."""
    if "dialog" not in case:
        return None
    ordered = sorted(case["dialog"], key=lambda d: -d["ago"])
    return [(float(d["ago"]), d["said"], d.get("reply", "")) for d in ordered]


def tally(pairs, calls, latencies, label, errors):
    """One table row from (predicted, expected) pairs."""
    tp = sum(1 for p, e in pairs if p and e)
    fp = sum(1 for p, e in pairs if p and not e)
    fn = sum(1 for p, e in pairs if not p and e)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    row = [
        label,
        str(len(pairs)),
        str(tp),
        str(fp),
        str(fn),
        fmt_num(precision),
        fmt_num(recall),
        fmt_num(percentile(latencies, 50)),
        fmt_num(percentile(latencies, 95)),
        str(calls),
    ]
    return row, errors


def bench_mode(mode, cases, cfg, repeat, ask, use_dialog=True):
    """Run one mode over the cases: (row, wrong cases). A case with a "dialog" is one said in a
    conversation with Iris: it goes to the model in either mode, with that conversation."""
    pairs, wrong, latencies, calls = [], [], [], 0
    for _ in range(repeat):
        for case in cases:
            predicted = False
            dialog = bench_dialog(case) if use_dialog else None
            if dialog is not None or eligible(mode, case["text"]):
                calls += 1
                started = time.monotonic()
                try:
                    reply = ask(
                        cfg.url,
                        cfg.model,
                        bench_context(case),
                        case["text"],
                        cfg.timeout_s,
                        **({"dialog": dialog} if dialog is not None else {}),
                    )
                except JudgeError as exc:
                    print(f"bench: model error: {exc}", file=sys.stderr)
                    reply = ""
                latencies.append(time.monotonic() - started)
                predicted = parse_verdict(reply) == "yes"
            pairs.append((predicted, case["for_iris"]))
            if predicted != case["for_iris"]:
                wrong.append((mode, "FP" if predicted else "FN", case))
    return tally(pairs, calls, latencies, f"llm {mode}", wrong)


HEADER = [
    "method",
    "cases",
    "TP",
    "FP",
    "FN",
    "precision",
    "recall",
    "p50 s",
    "p95 s",
    "LLM calls",
]


def markdown_table(header, rows):
    """A markdown table."""
    out = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    out += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(out)


def run_bench(args):
    """`iris-judge bench`: print the table; returns the exit code."""
    try:
        cases = load_cases(args.cases)
    except OSError as exc:
        print(f"bench: cannot read the cases: {exc}", file=sys.stderr)
        return 2
    cfg = Config()
    if not cfg.url:
        print("bench: IRIS_JUDGE_URL is empty", file=sys.stderr)
        return 2
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    if any(m not in ("name", "all") for m in modes):
        print("bench: --modes takes name and all", file=sys.stderr)
        return 2
    rows, wrong = [], []
    if args.rule:
        verdicts = rule_verdicts(args.rule, cases)
        pairs = [(v, c["for_iris"]) for v, c in zip(verdicts, cases)]
        rows.append(
            tally(pairs * args.repeat, 0, [], "rule (iris-listen --match)", [])[0]
        )
    for mode in modes:
        row, bad = bench_mode(
            mode, cases, cfg, args.repeat, ask_model, use_dialog=not args.ignore_dialog
        )
        rows.append(row)
        wrong += bad
    positives = sum(1 for c in cases if c["for_iris"])
    print(
        f"{len(cases)} cases ({positives} for Iris), repeat {args.repeat}, model {cfg.model}\n"
    )
    print(markdown_table(HEADER, rows))
    if args.show_errors and wrong:
        print()
        for mode, kind, case in wrong:
            print(f"- {mode} {kind}: {case['text']!r} ({case.get('note', '')})")
    return 0


# ---------------------------------------------------------------- report


def local_day(ms):
    """The local calendar day of a unix-ms timestamp, as YYYY-MM-DD."""
    return time.strftime("%Y-%m-%d", time.localtime(ms / 1000))


def summarise(rows, outcomes):
    """Counters per (day, mode) from log rows and the relay's outcomes."""
    by_heard = {}
    for o in outcomes:
        by_heard.setdefault(o.get("heard_ms"), []).append(o.get("outcome"))
    stats = {}
    for r in rows:
        heard = r.get("heard_ms")
        if not isinstance(heard, int):
            continue
        key = (local_day(heard), str(r.get("mode")))
        s = stats.setdefault(
            key,
            collections.Counter(),
        )
        s["candidates"] += 1
        s["sent"] += bool(r.get("sent"))
        verdict = r.get("verdict")
        s[verdict] += 1
        s["spooled"] += bool(r.get("spooled"))
        s["convo"] += r.get("convo") is True
        if isinstance(r.get("latency_s"), (int, float)) and r.get("sent"):
            s.setdefault("_lat", [])
            s["_lat"].append(r["latency_s"])
        if r.get("spooled"):
            found = by_heard.get(heard) or []
            for name in ("voiceprint-dropped", "ignored", "handled"):
                s["out-" + name] += name in found
            s["out-none"] += not found
    return stats


REPORT_HEADER = [
    "day",
    "mode",
    "candidates",
    "rule",
    "sent",
    "yes",
    "spooled",
    "late",
    "errors",
    "shed",
    "superseded",
    "convo",
    "p50 s",
    "p95 s",
    "voiceprint-dropped",
    "ignored",
    "handled",
    "no outcome yet",
]


def report_row(label_a, label_b, s):
    """One report table row."""
    lat = s.get("_lat", [])
    return [
        label_a,
        label_b,
        str(s["candidates"]),
        str(s["rule"]),
        str(s["sent"]),
        str(s["yes"]),
        str(s["spooled"]),
        str(s["late"]),
        str(s["error"]),
        str(s["shed"]),
        str(s["superseded"]),
        str(s["convo"]),
        fmt_num(percentile(lat, 50)),
        fmt_num(percentile(lat, 95)),
        str(s["out-voiceprint-dropped"]),
        str(s["out-ignored"]),
        str(s["out-handled"]),
        str(s["out-none"]),
    ]


def build_report(rows, outcomes, days=14, today=None):
    """The markdown report, with no transcripts in it."""
    stats = summarise(rows, outcomes)
    today = today or datetime.date(*time.localtime()[:3])
    oldest = (today - datetime.timedelta(days=max(days, 1) - 1)).isoformat()
    keys = sorted(k for k in stats if k[0] >= oldest)
    totals = {}
    for (_day, mode), s in ((k, stats[k]) for k in keys):
        total = totals.setdefault(mode, collections.Counter())
        for name, value in s.items():
            if name == "_lat":
                total.setdefault("_lat", [])
                total["_lat"].extend(value)
            else:
                total[name] += value
    out = [f"# iris-judge report, {oldest} to {today.isoformat()}", ""]
    out += [
        "`candidates` are utterances the wake rule ignored; `rule` held a plain request and were spooled without the model; `sent` went to the model; `late` is a yes that came too late; `shed` was over the rate cap or the queue; `superseded` was a yes the relay no longer needed; `convo` counts the candidates said while he was talking with Iris (they are sent in every mode but `off`);"
    ]
    out += ["the outcomes are what the relay did with the spooled ones.", ""]
    out += ["## By day", ""]
    out += [
        markdown_table(
            REPORT_HEADER, [report_row(d, m, stats[(d, m)]) for d, m in keys]
        )
        if keys
        else "No data."
    ]
    out += ["", "## Totals by mode", ""]
    if totals:
        rows = [report_row(m, "", t) for m, t in sorted(totals.items())]
        out += [markdown_table(REPORT_HEADER[1:], [[r[0]] + r[2:] for r in rows])]
    else:
        out += ["No data."]
    return "\n".join(out) + "\n"


def run_report(args):
    """`iris-judge report`: write the report to --out or stdout."""
    jdir = judge_dir()
    text = build_report(
        read_jsonl(os.path.join(jdir, "log.jsonl")),
        read_jsonl(os.path.join(jdir, "outcomes.jsonl")),
        days=args.days,
    )
    if args.out:
        tmp = f"{args.out}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        shutil.move(tmp, args.out)
    else:
        sys.stdout.write(text)
    return 0


# ---------------------------------------------------------------- prune

GB = 1024**3


def tree_stats(path):
    """(files, bytes) under `path`, symlinks not followed."""
    files = size = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            with contextlib.suppress(OSError):
                size += os.lstat(os.path.join(root, name)).st_size
                files += 1
    return files, size


def prune_room(room, max_bytes, min_free_bytes, today=None, free=None):
    """Delete the oldest whole day directories of `room` while it holds more than `max_bytes` or
    the filesystem has less than `min_free_bytes` free; never `today`'s (UTC, YYYY-MM-DD).
    `free` is a function returning the free bytes. Returns [(day, files, bytes)] removed."""
    today = today or utc_day(now_ms())
    free = free or (lambda: shutil.disk_usage(room).free)
    try:
        with os.scandir(room) as it:
            days = sorted(
                e.name
                for e in it
                if DAY_DIR.fullmatch(e.name) and e.is_dir(follow_symlinks=False)
            )
    except OSError:
        return []
    stats = {d: tree_stats(os.path.join(room, d)) for d in days}
    total = sum(size for _files, size in stats.values())
    removed = []
    for day in days:
        if total <= max_bytes and free() >= min_free_bytes:
            break
        if day >= today:
            break  # the days are sorted: nothing after this one may go either
        shutil.rmtree(os.path.join(room, day), ignore_errors=True)
        files, size = stats[day]
        total -= size
        removed.append((day, files, size))
    return removed


def trim_jsonl(path, keep_days, now=None):
    """Rewrite the JSON lines file `path` without the rows older than `keep_days` days (by `at`,
    else `heard_ms`; a row with neither is kept), atomically. Returns the rows dropped."""
    cutoff = (now_ms() if now is None else now) - keep_days * DAY_MS
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return 0
    kept = []
    for line in lines:
        obj = _parse_line(line)
        if obj is None:
            continue
        stamp = obj.get("at") if isinstance(obj.get("at"), int) else obj.get("heard_ms")
        if not isinstance(stamp, int) or stamp >= cutoff:
            kept.append(line)
    if len(kept) == len(lines):
        return 0
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", opener=_private_opener) as fh:
        fh.write("".join(line + "\n" for line in kept))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return len(lines) - len(kept)


def run_prune():
    """`iris-judge prune`: disk safety for the room log, then trim the judge's logs. Counts and
    sizes only are printed, never text."""
    cfg = Config()
    max_gb = env_float("IRIS_ROOM_MAX_GB", 60.0)
    min_free_gb = env_float("IRIS_ROOM_MIN_FREE_GB", 30.0)
    room = room_dir()
    if os.path.isdir(room):
        removed = prune_room(room, int(max_gb * GB), int(min_free_gb * GB))
        for day, files, size in removed:
            print(f"prune: removed room day {day}: {files} files, {size / 1e6:.1f} MB")
        used = sum(
            tree_stats(os.path.join(room, d))[1]
            for d in sorted(os.listdir(room))
            if DAY_DIR.fullmatch(d)
        )
        free = shutil.disk_usage(room).free
        print(
            f"prune: room {used / GB:.2f} GB (limit {max_gb:g}), free {free / GB:.1f} GB "
            f"(minimum {min_free_gb:g}), removed {len(removed)} days"
        )
        if free < min_free_gb * GB:
            warn("still below the free-space minimum with only today's day left")
    jdir = judge_dir()
    for name in ("log.jsonl", "outcomes.jsonl"):
        dropped = trim_jsonl(os.path.join(jdir, name), cfg.log_days)
        print(f"prune: {name}: {dropped} rows older than {cfg.log_days} days dropped")
    return 0


# ---------------------------------------------------------------- main


def build_parser():
    """The command line."""
    parser = argparse.ArgumentParser(
        prog="iris-judge", description=__doc__.split("\n")[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="the daemon")
    bench = sub.add_parser("bench", help="score the prompt on a case file")
    bench.add_argument(
        "--cases",
        default=cases_path(),
        help="jsonl of {context, text, for_iris, note, dialog?} (default: the installed copy)",
    )
    bench.add_argument("--modes", default="name,all", help="comma list of name, all")
    bench.add_argument(
        "--rule",
        default="",
        help="an iris-listen binary: add the wake rule as a baseline row",
    )
    bench.add_argument(
        "--repeat", type=int, default=1, help="run every case this many times"
    )
    bench.add_argument(
        "--ignore-dialog",
        action="store_true",
        help="leave the cases' conversations out: the prompt and the filter as before them",
    )
    bench.add_argument(
        "--show-errors", action="store_true", help="list the cases that were wrong"
    )
    sub.add_parser(
        "prune", help="free disk: the oldest room days over the limits, trim the logs"
    )
    report = sub.add_parser(
        "report", help="markdown report of the log and the relay's outcomes"
    )
    report.add_argument(
        "--days", type=int, default=14, help="local days to cover, today included"
    )
    report.add_argument("--out", default="", help="write here instead of stdout")
    return parser


def main(argv=None):
    """Entry point; the exit code."""
    args = build_parser().parse_args(argv)
    if args.command == "run":
        run_daemon()
        return 0
    if args.command == "bench":
        return run_bench(args)
    if args.command == "prune":
        return run_prune()
    return run_report(args)


if __name__ == "__main__":
    sys.exit(main())
