"""Properties of work-room routing: work content never reaches the personal room.
Run: python3 -I services/iris-voice-relay/tests/test_prop_work.py (from the repo root).

A reply, a request or a run is "work" by any of four signs (the `=> work` header in any
spelling, a work term in his words or the reply, a marker file the work-mark plugin wrote,
and for a background job the shared marker name). Generated scenarios are run through the
real relay (finish_run, a real RunWatcher's approval, a ReplyStream) with the poster's one
subprocess faked, and every message the poster would send is read:

  header spellings    any header line whose first word after => is work is a work header, and
                      every header line is removed from what is spoken or posted
  the signs only add  work_decision is the OR of the signs, whatever else is true
  rooms               a work exchange (reply, ignored reply, approval prompt) is posted to the
                      work room only, or nowhere when there is none; a personal one to the
                      voice notes room only; no work content in the voice notes room
  the rest notice     the notice a long reply ends with names the room the rest went to, is
                      absent when that is nowhere, and the speaker reads it as it is
  marker names        a session's marker file name is one safe name, the same in every caller
"""

import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import prop
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker or a room


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).resolve().parent.parent / (name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load("iris_voice_relay")
m.speaker_silent = lambda: (
    False
)  # the muted-speaker check has its own tests (test_speaker_muted.py)
work = m.iris_work
m.log = lambda msg: None
REAL_RUN = subprocess.run
NOTES_ID, WORK_ID = "!notes:example.org", "!work:example.org"
SENT = []
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-prop-work-"))
SESSION = "iris-voice-7"
TERM = "acme sync"  # a listed work term (the file below); "acmecorp" is the site term
SITE_TERMS = (
    TMP / "site-work-terms"
)  # the owner's always-work file, as IRIS_SITE_WORK_TERMS
SITE_TERMS.write_text("# made-up site terms\nacmecorp\nacme corp\n")
os.environ["IRIS_SITE_WORK_TERMS"] = str(SITE_TERMS)
NEUTRAL = [
    "the",
    "plan",
    "is",
    "ready",
    "today",
    "with",
    "notes",
    "for",
    "lunch",
    "and",
    "a",
    "long",
    "walk",
    "home",
    "soon",
]
STATS = {"sent": 0}
PAYLOAD = "zebra42"  # appears in the content of every generated exchange


def fake_api(method, path, body=None, timeout=30):
    return {"run_id": "r1"}


class NoWatcher:
    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


REAL_WATCHER = m.RunWatcher
m.api = fake_api


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


def fake_run(cmd, **kwargs):
    # the text of a post is on stdin (--text-only -); a recording is the last argument
    message = kwargs["input"] if cmd[-1] == "-" else cmd[4]
    SENT.append((cmd[3].removeprefix("matrix:"), message))
    return subprocess.CompletedProcess(cmd, 0)


def setup(work_room=True):
    """A relay with the rooms, the work terms and the marker folder fresh; the work room
    file exists only with `work_room`."""
    m.SPOOL = TMP / "spool"
    m.SPOOL.mkdir(exist_ok=True)
    m.FOLLOW, m.PENDING = m.SPOOL / ".follow", m.SPOOL / ".pending"
    m.room_id = lambda: NOTES_ID
    m.WORK_ROOM_FILE = TMP / "work-room"
    m.WORK_ROOM_FILE.unlink(missing_ok=True)
    m.WORK_TERMS_FILE = TMP / "work-terms.json"
    m.WORK_TERMS_FILE.write_text(json.dumps({"terms": [TERM]}))
    m.WORK_RUNS = TMP / "work-runs"
    m.WORK_RUNS.mkdir(exist_ok=True)
    for old in m.WORK_RUNS.glob("*"):
        old.unlink()
    m._terms.update(mtime=False, regex=None)
    if work_room:
        m.WORK_ROOM_FILE.write_text(WORK_ID + "\n")
    del SENT[:]
    r = m.Relay()
    r.local.runner = forbidden
    return r


def drain(r):
    """Send every queued post the way the poster thread does, with the command faked."""
    subprocess.run = fake_run
    try:
        for _ in range(r.voice._posts.qsize()):
            r.voice._post_next()
    finally:
        subprocess.run = REAL_RUN
    return list(SENT)


def write_marker(session=SESSION):
    path = m.marker_path(session)
    path.write_text("")
    return path


# ---- header spellings ---------------------------------------------------------------------
FRILLS = ["", "", " ", "**", "> ", "`", '"', "# ", "- ", "_"]
TAILS = ["", ".", ":", " The build failed.", ": T3 status", "**", "`"]
OTHER_WORDS = [
    "answer",
    "hermes",
    "lookup",
    "works",
    "network",
    "worker",
    "personal",
    "weather",
]


def work_header(rng):
    return (
        rng.choice(FRILLS)
        + "=>"
        + rng.choice(["", " ", "  "])
        + rng.choice(["work", "Work", "WORK"])
        + rng.choice(TAILS)
    )


def other_header(rng):
    return rng.choice(FRILLS) + "=> " + rng.choice(OTHER_WORDS) + rng.choice(TAILS)


def gen_reply_lines(rng):
    """(lines, which are work headers): body lines and header lines in any order."""
    lines = []
    for _ in range(rng.randint(1, 6)):
        kind = rng.choice(["body", "body", "work", "other"])
        lines.append(
            (
                kind,
                {
                    "body": prop.words(rng, NEUTRAL, 1, 5) + ".",
                    "work": None,
                    "other": None,
                }[kind],
            )
        )
    return [
        (
            kind,
            work_header(rng)
            if kind == "work"
            else other_header(rng)
            if kind == "other"
            else text,
        )
        for kind, text in lines
    ]


def headers_are_read_like_headers(lines):
    text = "\n".join(t for _, t in lines)
    has_work = any(k == "work" for k, _ in lines)
    if work.is_work_reply(text) != has_work:
        return f"is_work_reply {work.is_work_reply(text)}, a work header is there: {has_work}"
    kept = "\n".join(t for k, t in lines if k == "body").strip()
    if work.without_headers(text) != kept:
        return f"without_headers left {work.without_headers(text)!r}, want {kept!r}"
    no_work = "\n".join(t for k, t in lines if k != "work").strip()
    if work.without_work_headers(text) != no_work:
        return f"without_work_headers left {work.without_work_headers(text)!r}"
    return None


def test_a_header_whose_first_word_is_work_marks_the_reply_in_every_spelling():
    prop.forall(
        gen_reply_lines,
        headers_are_read_like_headers,
        cases=500,
        name="work headers are recognised in any spelling and headers are always removed",
    )


# ---- the signs only add -------------------------------------------------------------------
def gen_signs(rng):
    """(header, term in his words, term in the reply, term in extra, marker state): marker
    state is "none", "fresh", "stale" or "other" (another session's)."""
    return (
        rng.random() < 0.25,
        rng.random() < 0.25,
        rng.random() < 0.25,
        rng.random() < 0.15,
        rng.choice(["none", "none", "fresh", "stale", "other"]),
        rng.choice(["acme sync", "acmecorp", "Acme-Corp", "ACME_SYNC"]),
    )


def work_decision_is_the_or_of_the_signs(case):
    header, in_text, in_reply, in_extra, marker, term = case
    r = setup()
    path = None
    if marker in ("fresh", "stale"):
        path = write_marker()
    if marker == "stale":
        old = path.stat().st_mtime - m.WORK_MARKER_MAX_AGE_S - 60
        os.utime(path, (old, old))
    if marker == "other":
        write_marker("iris-voice-other")
    text = "tell me about " + (term if in_text else "the lunch plan")
    reply = (
        ("=> work\n" if header else "")
        + "It is "
        + (term if in_reply else "ready")
        + "."
    )
    extra = term if in_extra else ""
    got = r.work_decision("r1", SESSION, reply, text, extra)
    want = header or in_text or in_reply or in_extra or marker == "fresh"
    return got == want or f"work_decision {got}, signs say {want}: {case}"


def test_the_signs_only_add_the_mark():
    prop.forall(
        gen_signs,
        work_decision_is_the_or_of_the_signs,
        cases=250,
        name="work_decision is the OR of the header, the words and the marker",
        shrinks=False,
    )


# ---- rooms ---------------------------------------------------------------------------------
def gen_exchange(rng):
    """(sign, work room exists, shape): the sign is none, header, near-miss header, term in
    his words, term in the reply or marker; the shape is reply, ignored or approval."""
    return (
        rng.choice(
            ["none", "none", "header", "near-miss", "words", "reply-words", "marker"]
        ),
        rng.random() < 0.8,
        rng.choice(["reply", "ignored", "approval"]),
        rng.randint(1, 4),
    )


def run_exchange(case):
    sign, room, shape, n = case
    r = setup(work_room=room)
    body = " ".join(
        f"{PAYLOAD} {prop.words(prop.rng_for('b' + str(i)), NEUTRAL, 2, 4)}."
        for i in range(n)
    )
    text = f"ask {PAYLOAD} about " + ("acme sync" if sign == "words" else "lunch")
    reply = {"header": "=> work\n", "near-miss": "**=> work.**\n"}.get(sign, "")
    if shape == "ignored":
        reply += "[IGNORE]"
    else:
        reply += body + (" acmecorp." if sign == "reply-words" else "")
    if sign == "marker":
        write_marker()
    req = m.Utterance(text, bare=True)
    with r.lock:
        seq = r.register_run("r1", SESSION, req)
    if shape == "approval":
        watcher = REAL_WATCHER(r, "r1", SESSION, False, seq)
        if sign in ("header", "near-miss"):
            watcher.stream.feed(reply + " ")
        watcher.ask_approval(
            {
                "description": f"run {PAYLOAD} on "
                + ("acmecorp" if sign == "reply-words" else "the box")
            }
        )
    else:
        r.finish_run("r1", SESSION, reply, False, seq)
    return drain(r)


def exchange_goes_to_one_room(case):
    sign, room, shape, _ = case
    sent = run_exchange(case)
    STATS["sent"] += len(sent)
    is_work = sign != "none" and not (sign == "reply-words" and shape == "ignored")
    rooms = {r for r, _ in sent}
    if any("=>" in msg for _, msg in sent):
        return f"a header line was posted: {sent}"
    if is_work:
        if NOTES_ID in rooms:
            return f"work content reached the voice notes room: {sent}"
        if not room and sent:
            return f"posted with no work room: {sent}"
        return None
    if WORK_ID in rooms:
        return f"a personal exchange went to the work room: {sent}"
    return None


def test_a_work_exchange_is_posted_to_the_work_room_only_and_a_personal_one_never():
    prop.forall(
        gen_exchange,
        exchange_goes_to_one_room,
        cases=140,
        name="work content is posted to the work room or nowhere, never the personal room",
        shrinks=False,
    )


# ---- the rest notice ------------------------------------------------------------------------
def gen_long_reply(rng):
    """(sentences, work, work room exists, where the text comes: stream, final)."""
    return (
        rng.randint(1, 8),
        rng.random() < 0.5,
        rng.random() < 0.7,
        rng.choice(["stream", "final", "both"]),
        rng.choice([0, 0, 1, 12]),
    )


def spoken(r):
    return [item[1] for item in r.voice._q]


def notice_names_the_room_of_the_rest(case):
    count, is_work, room, how, pad = case
    r = setup(work_room=room)
    sentences = [
        f"Part {i} " + "goes on and on here " * pad + "end." for i in range(count)
    ]
    text = ("=> work\n" if is_work else "") + " ".join(sentences)
    with r.lock:
        r.register_run("r1", SESSION, m.Utterance("what is up"))
    stream = m.ReplyStream(r, "r1", 1)
    del r.voice._q[:]
    if how in ("stream", "both"):
        stream.feed(text)
        stream.boundary()
    if how in ("final", "both"):
        stream.finish(text, None)
    said = spoken(r)
    flat = " ".join(said)
    cut = count > m.MAX_SPOKEN_SENTENCES
    notices = [n for n in (m.REST_NOTICE, m.WORK_REST_NOTICE) if n in flat]
    if not cut:
        if notices:
            return f"nothing was cut, yet {notices} was said: {said}"
        if how != "stream" and len(m.squash(flat)) < len(m.squash(" ".join(sentences))):
            return f"something was lost from {count} sentences: {said}"
    else:
        want = m.WORK_REST_NOTICE if is_work else m.REST_NOTICE
        if is_work and not room:
            want = None
        if notices != ([want] if want else []):
            return f"cut at {count} sentences, work={is_work} room={room}: notices {notices}, want {want}: {said}"
    if [m.speech_text(x) for x in said] != said:
        return f"the speaker changed what the stream said: {said} became {[m.speech_text(x) for x in said]}"
    return None


def test_the_rest_notice_names_the_room_the_rest_is_posted_to_and_only_when_cut():
    prop.forall(
        gen_long_reply,
        notice_names_the_room_of_the_rest,
        cases=200,
        name="the rest notice is said only when a reply was cut, and names the right room",
        shrinks=False,
    )


# ---- speech_text never adds or removes anything of its own ---------------------------------
WORDS = NEUTRAL + [
    "Friday",
    "friday",
    "FRIDAY",
    "Fridays",
    "3.5",
    "p.m.",
    "ok?",
    "go!",
    "*bold*",
    "`code`",
    "#tag",
    "[x]",
]


def gen_speech(rng):
    text = " ".join(
        rng.choice(WORDS) + rng.choice(["", "", ".", "!", "?"])
        for _ in range(rng.randint(0, 130))
    )
    return text + rng.choice(["", " " + "word " * rng.choice([0, 130]) + "end."])


def model_speech_text(text):
    """The markup removed, and "On " before a sentence-initial Friday: the whole contract."""
    plain = re.sub(r"[*_`#>\[\]]", "", text).strip()
    out, start = [], True
    for word in plain.split(" "):
        if start and re.match(r"friday\b", word, re.IGNORECASE):
            out.append("On")
        out.append(word)
        start = bool(word) and word[-1] in ".!?"
    return " ".join(out)


def speech_text_only_strips_markup(text):
    got = m.speech_text(text)
    plain = re.sub(r"[*_`#>\[\]]", "", text).strip()
    if "rest is in" in got.lower() and "rest is in" not in text.lower():
        return "speech_text added a notice of its own"
    if len(got) < len(plain):
        return f"speech_text shortened {len(plain)} characters to {len(got)}"
    want = model_speech_text(text)
    return got == want or f"{got!r} is not {want!r}"


def test_speech_text_only_strips_markup_and_guards_the_wake_word():
    prop.forall(
        gen_speech,
        speech_text_only_strips_markup,
        cases=400,
        name="speech_text never shortens a text or adds a sentence",
    )


# ---- marker names ------------------------------------------------------------------------
def gen_session_id(rng):
    alphabet = list("abcXYZ019-_. /\\:*?é中") + [".."]
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))


def marker_name_is_one_safe_name(session):
    name = work.marker_name(session)
    path = m.marker_path(session)
    if not name:
        return path is None or f"an empty name gave the path {path}"
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", name) or name.startswith("."):
        return f"unsafe marker name {name!r}"
    if path != m.WORK_RUNS / name or path.parent != m.WORK_RUNS:
        return f"the relay's marker path {path} is not under WORK_RUNS/{name}"
    return (
        work.marker_name(name) == name or f"not idempotent: {work.marker_name(name)!r}"
    )


def test_a_marker_name_is_one_safe_file_name_shared_by_every_caller():
    setup()
    prop.forall(
        gen_session_id,
        marker_name_is_one_safe_name,
        cases=500,
        name="a work marker's file name is one safe name that every caller makes alike",
    )


prop.run_all(globals(), "test_prop_work")
