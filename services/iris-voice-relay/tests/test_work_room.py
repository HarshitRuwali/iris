"""The work mark: a Hermes reply that starts with `=> work` holds content from the owner's
work. It is never spoken, posted or remembered, and its session ("You:" and "Iris:") is posted to
the work room, never to the voice notes room; with no work room it is posted nowhere. A
session with no such header still goes to the voice notes room, unless a backstop marks it:
a header near-miss (`=> work.`, `**=> work**`), a work term in his words or the reply
(work-terms.json), or a marker file the work-mark plugin wrote for the session.
Run: python3 -I services/iris-voice-relay/tests/test_work_room.py (from the repo root)."""

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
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
LOGS = []
m.log = LOGS.append
REAL_RUN = subprocess.run
NOTES_ID, WORK_ID = "!notes:example.org", "!work:example.org"
SENT = []  # (room id, message) of every iris-matrix-send the real poster would run
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-work-room-test-"))
# the owner's always-work terms, a made-up organisation (IRIS_SITE_WORK_TERMS)
SITE_TERMS = TMP / "site-work-terms"
SITE_TERMS.write_text("acmecorp\nacme corp\n")
os.environ["IRIS_SITE_WORK_TERMS"] = str(SITE_TERMS)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def fake_api(method, path, body=None, timeout=30):
    return {"run_id": "r1"}


class NoWatcher:
    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


REAL_WATCHER = m.RunWatcher
m.api, m.RunWatcher = fake_api, NoWatcher


def fake_run(cmd, **kwargs):
    """The poster's one subprocess: iris-matrix-send. Never the live gateway socket."""
    check(cmd[0] == m.IRIS_MATRIX_SEND, f"unexpected command {cmd}")
    check(cmd[1] == "-q" and cmd[2] == "--to", f"unexpected arguments {cmd}")
    # the text of a post is on stdin and marked text-only; only a recording is an argument
    if cmd[4:] == ["--text-only", "-"]:
        message = kwargs["input"]
    else:
        message = cmd[4]
        check(len(cmd) == 5 and message.startswith("MEDIA:"), f"text in argv: {cmd}")
    SENT.append((cmd[3].removeprefix("matrix:"), message))
    return subprocess.CompletedProcess(cmd, 0)


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


def setup(work_room=WORK_ID):
    """A relay whose Hermes run is registered by hand, the work-room file written (or not)
    and the notes room id fixed."""
    m.SPOOL = TMP / "spool"
    m.SPOOL.mkdir(exist_ok=True)
    m.FOLLOW, m.PENDING = m.SPOOL / ".follow", m.SPOOL / ".pending"
    m.room_id = lambda: NOTES_ID
    m.WORK_ROOM_FILE = TMP / "work-room"
    m.WORK_ROOM_FILE.unlink(missing_ok=True)
    m.WORK_TERMS_FILE = TMP / "context" / "work-terms.json"
    m.WORK_TERMS_FILE.unlink(missing_ok=True)
    m.WORK_RUNS = TMP / "work-runs"
    for old in m.WORK_RUNS.glob("*"):
        old.unlink()
    write_site(["acmecorp", "acme corp"])
    m._terms.update(mtime=False, regex=None)
    if work_room is not None:
        m.WORK_ROOM_FILE.write_text(work_room + "\n")
    del SENT[:], LOGS[:]
    r = m.Relay()
    r.local.runner = forbidden
    return r


def finish(r, reply, text="what is on my plate at work", wav=None, bare=False):
    """A Hermes run for `text` ends with `reply`, the real way (RunWatcher.finish_run's
    caller): his words and the recording are posted with it."""
    req = m.Utterance(text, wav=wav, bare=bare)
    with r.lock:
        seq = r.register_run("r1", "iris-voice-1", req)
    r.finish_run("r1", "iris-voice-1", reply, False, seq)


def drain(r):
    """Run the poster thread's body once per queued post, with iris-matrix-send faked."""
    subprocess.run = fake_run
    try:
        for _ in range(r.voice._posts.qsize()):
            r.voice._post_next()
    finally:
        subprocess.run = REAL_RUN
    return list(SENT)


class FakeStream:
    """The fast tier's streamed answer: `chunks` of text, then [DONE]."""

    def __init__(self, chunks):
        self.status = 200
        self.lines = [
            f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n".encode()
            for c in chunks
        ] + [b"\n", b"data: [DONE]\n"]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def readline(self):
        return self.lines.pop(0) if self.lines else b""


def ask_fast_tier(r, text):
    """A session for the fast tier, which answers "=> hermes"; returns the messages it was
    sent (its model is faked, nothing is posted anywhere)."""
    bodies = []

    def post(url, body, timeout):
        bodies.append(body)
        return FakeStream(["=> hermes\n"])

    threads = []
    r.fast.post = post
    r.fast.weather = lambda: ""
    r.fast.spawn = lambda fn: (
        threads.append(threading.Thread(target=fn)),
        threads[-1].start(),
    )
    os.environ["IRIS_FAST_URL"] = "http://fast.test/v1/chat/completions"
    r.on_session(text, pathlib.Path("/nonexistent.wav"), test=False, origin="follow")
    for t in threads:
        t.join(5)
    check(len(bodies) == 1, f"the fast tier was asked {len(bodies)} times")
    return [x["content"] for x in bodies[0]["messages"]]


def spoken(r):
    return [item[1] for item in r.voice._q]


def test_the_work_header_is_read_like_a_header_and_is_not_a_route():
    for line in (
        "=> work",
        "=> Work",
        "  => work  ",
        '"=> work"',
        "`=> work`",
        "'=> WORK'",
        "=> work: T3 status",
        "=>work",
    ):
        check(m.iris_work.is_work_header(line), f"{line!r} is a work header")
    for line in (
        "work",
        "=> works",
        "=> network",
        "=> answer",
        "=> hermes: work",
        "Working on it => work",
        "",
    ):
        check(not m.iris_work.is_work_header(line), f"{line!r} is not a work header")
    check(m.is_work_reply("=> work\nTwo threads need a review."), "first line")
    check(m.is_work_reply("Two threads.\n`=> work`\nOne more."), "wherever it stands")
    check(m.is_work_reply("=> hermes\n=> work\nDone."), "beside another header")
    check(
        not m.is_work_reply("Your work playlist is playing."), "the word is not a mark"
    )
    check(not m.is_work_reply("=> answer\nIt is noon."), "another header")
    # it is not a route: the fast tier's parser still does not know it
    check(m.parse_header("=> work") == ("unknown", ""), m.parse_header("=> work"))
    check(m.without_headers("=> work\nTwo threads.\n") == "Two threads.", "stripped")
    check("=> work" in m.INSTRUCTIONS, "Hermes is not told the rule")
    check("work room" in m.INSTRUCTIONS, "the rule does not name the room")


def test_a_work_session_goes_to_the_work_room_only():
    wav = TMP / "work.wav"
    wav.write_bytes(b"RIFF")
    r = setup()
    finish(
        r, "=> work\nTwo T3 threads need a review. The deploy waits on you.", wav=wav
    )
    queued = list(r.voice._posts.queue)
    check([p[2] for p in queued] == [m.WORK_ROOM] * 2, f"rooms {queued}")
    check(queued[0][0].startswith("You: what is on my plate"), f"{queued}")
    check(queued[0][1] == str(wav), f"the recording rides with his words: {queued}")
    check(
        queued[1][0] == "Iris: Two T3 threads need a review. The deploy waits on you.",
        f"{queued}",
    )
    sent = drain(r)
    check(
        sent
        == [
            (WORK_ID, queued[0][0]),
            (WORK_ID, f"MEDIA:{wav}"),
            (WORK_ID, queued[1][0]),
        ],
        f"sent {sent}",
    )
    check(all(room != NOTES_ID for room, _ in sent), f"the notes room got {sent}")
    # spoken output is the reply without its header, and nothing remembers the header
    check(
        spoken(r) == ["Two T3 threads need a review. The deploy waits on you."],
        f"spoken {spoken(r)}",
    )
    check(
        r.history[-1][2] == "Two T3 threads need a review. The deploy waits on you.",
        f"history {r.history}",
    )
    everything = spoken(r) + [p[0] for p in queued] + [str(h) for h in r.history]
    check(not any("=>" in x for x in everything), f"a header leaked: {everything}")


def test_a_work_session_with_no_work_room_is_posted_nowhere():
    for missing in (None, "", "  \n"):
        r = setup(work_room=missing)
        finish(r, "=> work\nTwo T3 threads need a review.")
        check(drain(r) == [], f"posted to {SENT} with the work room {missing!r}")
        check(
            "work post dropped: no work room" in LOGS,
            f"not logged ({missing!r}): {LOGS}",
        )
        # she still says it
        check(spoken(r) == ["Two T3 threads need a review."], f"spoken {spoken(r)}")
    # a work-room file that names the voice notes room is as good as none
    r = setup(work_room=NOTES_ID)
    finish(r, "=> work\nTwo T3 threads need a review.")
    check(drain(r) == [], f"the notes room got work: {SENT}")
    # an unreadable work-room file (a directory) is none too
    r = setup(work_room=None)
    m.WORK_ROOM_FILE.mkdir()
    try:
        finish(r, "=> work\nTwo T3 threads need a review.")
        check(drain(r) == [], f"posted to {SENT}")
    finally:
        m.WORK_ROOM_FILE.rmdir()


def test_a_personal_session_still_goes_to_the_voice_notes_room():
    for with_work_room in (WORK_ID, None):
        r = setup(work_room=with_work_room)
        finish(r, "It is sunny and 24 degrees.", text="what is the weather")
        queued = list(r.voice._posts.queue)
        check([p[2] for p in queued] == [m.NOTES_ROOM] * 2, f"rooms {queued}")
        sent = drain(r)
        check(
            sent
            == [
                (NOTES_ID, "You: what is the weather"),
                (NOTES_ID, "Iris: It is sunny and 24 degrees."),
            ],
            f"sent {sent}",
        )
        check(spoken(r) == ["It is sunny and 24 degrees."], f"spoken {spoken(r)}")
    # a header that is not the work header changes nothing about the room
    r = setup()
    finish(r, "=> answer\nIt is sunny.", text="weather")
    check({p[2] for p in r.voice._posts.queue} == {m.NOTES_ROOM}, "answer header")
    # a reply that only mentions work is personal
    r = setup()
    finish(r, "Your work playlist is playing.", text="play my work playlist")
    check({p[2] for p in r.voice._posts.queue} == {m.NOTES_ROOM}, "the word work")


def test_every_other_post_keeps_going_to_the_voice_notes_room():
    r = setup()
    r.voice.post("Iris (interrupted)")
    r.voice.post("Iris: Paused.", media=None)
    check({p[2] for p in r.voice._posts.queue} == {m.NOTES_ROOM}, "default room")
    check(
        drain(r) == [(NOTES_ID, "Iris (interrupted)"), (NOTES_ID, "Iris: Paused.")], ""
    )


def test_an_ignored_work_reply_posts_nothing():
    r = setup()
    finish(r, "=> work\n[IGNORE]")
    check(drain(r) == [], f"posted {SENT}")


def test_the_header_is_never_spoken_while_the_reply_streams():
    r = setup()
    stream = m.ReplyStream(r, "x", 1)
    stream.feed("=> work\n")
    stream.feed("Two T3 threads need a review. ")
    stream.feed("The deploy waits on you.")
    stream.boundary()
    check(
        spoken(r) == ["Two T3 threads need a review.", "The deploy waits on you."],
        f"spoken {spoken(r)}",
    )
    stream = m.ReplyStream(r, "y", 2)
    del r.voice._q[:]
    stream.finish("=> work\nOne thread needs a review.", None)
    check(spoken(r) == ["One thread needs a review."], f"spoken {spoken(r)}")


def test_the_fast_tier_never_sees_a_work_exchange():
    r = setup()
    finish(r, "=> work\nTwo T3 threads need a review.", text="where are we on ledger")
    with r.lock:
        r.add_exchange("what is the weather", "It is sunny.")
    roles = [h["content"] for h in r.recent_history()]
    check(
        roles
        == [
            "where are we on ledger",
            "Two T3 threads need a review.",
            "what is the weather",
            "It is sunny.",
        ],
        f"Hermes loses the work exchange: {roles}",
    )
    fast = [h["content"] for h in r.recent_history(fast=True)]
    check(fast == ["what is the weather", "It is sunny."], f"fast history {fast}")
    # the model really is sent without it, and Hermes still gets it with the run
    sent = ask_fast_tier(r, "and the second thread")
    check(
        not any("T3 threads" in x or "ledger" in x for x in sent),
        f"the fast tier was sent work content: {sent}",
    )
    check("It is sunny." in sent, f"the personal exchange is kept: {sent}")
    # the work flag is dropped with the exchange it belongs to
    for i in range(m.HISTORY_MAX):
        with r.lock:
            r.add_exchange(f"q{i}", f"a{i}")
    check(r.work_at == set(), f"stale work marks: {r.work_at}")


def test_the_work_room_id_is_read_on_each_post():
    r = setup(work_room=None)
    check(m.work_room_id() is None, "no file, no room")
    m.WORK_ROOM_FILE.write_text(WORK_ID + "\n")  # made while the relay runs
    check(m.work_room_id() == WORK_ID, f"{m.work_room_id()}")
    finish(r, "=> work\nTwo T3 threads need a review.")
    check({room for room, _ in drain(r)} == {WORK_ID}, f"sent {SENT}")


def rooms(r):
    return [p[2] for p in r.voice._posts.queue]


def marker(session="iris-voice-1"):
    """Make the marker the work-mark plugin writes for `session`; returns its path."""
    m.WORK_RUNS.mkdir(exist_ok=True)
    path = m.marker_path(session)
    path.touch()
    return path


def test_a_header_near_miss_still_marks_the_reply_as_work():
    for line in (
        "=> work.",
        "=> work The build failed.",
        "=> work, two threads",
        "=> Work!",
        "**=> work**",
        "**=> work.**",
        "__=> work__",
        "*=> work*",
        "**=> work: T3 status**",
        '"=> work."',
        '"=> work The build failed."',
        "'=> work The build failed.'",
        "`=> work.`",
        "“=> work”",
        "‘=> work.’",
        "> => work",
        "- => work",
        "=> **work**",
        "=> work-room",
        "=>\twork",
    ):
        check(m.iris_work.is_work_header(line), f"{line!r} is a work header")
        check(m.is_header_line(line), f"{line!r} is a header line")
        check(m.is_work_reply(f"{line}\nTwo threads."), f"{line!r} marks the reply")
    for line in (
        "=> worker",
        "=> works",
        "=> answer: work",
        "=> hermes work",
        "**=> answer**",
        "=> ",
        "work =>",
        "Two threads => work",
    ):
        check(not m.iris_work.is_work_header(line), f"{line!r} is not a work header")
    # each near-miss routes to the work room and is never spoken or posted
    for line in ("=> work.", "=> work The build failed.", "**=> work**", '"=> work."'):
        r = setup()
        finish(r, f"{line}\nTwo T3 threads need a review.")
        check(rooms(r) == [m.WORK_ROOM] * 2, f"{line!r}: rooms {rooms(r)}")
        check(
            not any(room == NOTES_ID for room, _ in drain(r)),
            f"{line!r}: the notes room got {SENT}",
        )
        check(spoken(r) == ["Two T3 threads need a review."], f"{line!r}: {spoken(r)}")
        check(not any("=>" in str(h) for h in r.history), f"{line!r}: {r.history}")
    # the fast tier's own route parsing did not change
    check(m.parse_header("**=> hermes**") == ("unknown", ""), "parse_header")
    check(m.parse_header('"=> hermes"') == ("hermes", ""), "parse_header quoted")


def test_work_words_in_his_request_or_the_reply_mark_the_session():
    for text, reply in (
        ("how is acmecorp doing", "Fine."),
        ("how is Acme Corp doing", "Fine."),
        ("how is Acme-Corp doing", "Fine."),
        ("what is up", "The acmecorp deploy is green."),
        ("what is up", "ACME_CORP is quiet."),
        ("what is up", "Acmecorp."),
    ):
        r = setup()
        finish(r, reply, text=text)
        check(rooms(r) == [m.WORK_ROOM] * 2, f"{text!r} / {reply!r}: {rooms(r)}")
        sent = drain(r)
        check(
            all(room == WORK_ID for room, _ in sent) and len(sent) == 2,
            f"{text!r}: sent {sent}",
        )
    # the same words with no work room: nowhere, never the notes room
    r = setup(work_room=None)
    finish(r, "Fine.", text="how is acmecorp doing")
    check(drain(r) == [], f"posted {SENT}")
    # the listed terms come from work-terms.json, the file is read again when it changes
    r = setup()
    check(rooms_for(r, "the billing api is slow") == [m.NOTES_ROOM] * 2, "no file")
    check(
        any("work terms file missing" in x for x in LOGS), f"missing not logged {LOGS}"
    )
    write_terms(["Billing API", "ledger", "tmux-config"])
    check(rooms_for(r, "the billing api is slow") == [m.WORK_ROOM] * 2, "listed term")
    check(rooms_for(r, "the billing-api is slow") == [m.WORK_ROOM] * 2, "hyphen")
    check(rooms_for(r, "the BILLING_API is slow") == [m.WORK_ROOM] * 2, "underscore")
    check(rooms_for(r, "my tmux config is odd") == [m.WORK_ROOM] * 2, "hyphen term")
    check(rooms_for(r, "acmecorp is up") == [m.WORK_ROOM] * 2, "site terms stay")
    # a term of fewer than five characters never matches, a part of a word does not either
    write_terms(["api", "ledger"])
    check(rooms_for(r, "the api is slow") == [m.NOTES_ROOM] * 2, "short term")
    check(rooms_for(r, "my ledgerx project") == [m.NOTES_ROOM] * 2, "part of a word")
    check(rooms_for(r, "an ledger thread") == [m.WORK_ROOM] * 2, "a whole word")
    check(rooms_for(r, "acmecorpx") == [m.NOTES_ROOM] * 2, "site term whole word")
    # a broken file is logged once and the site terms apply
    del LOGS[:]
    m.WORK_TERMS_FILE.write_text("{not json")
    for _ in range(3):
        check(rooms_for(r, "acme corp") == [m.WORK_ROOM] * 2, "bad file")
    check(rooms_for(r, "ledger") == [m.NOTES_ROOM] * 2, "bad file lists nothing")
    check(
        sum("work terms file bad" in x for x in LOGS) == 1,
        f"logged {[x for x in LOGS if 'terms' in x]}",
    )
    # a term only the site file lists is caught while work-terms.json is missing
    m.WORK_TERMS_FILE.unlink()
    write_site(["Initech Ltd"])
    check(rooms_for(r, "the initech ltd audit") == [m.WORK_ROOM] * 2, "site-only term")
    check(rooms_for(r, "acmecorp is up") == [m.NOTES_ROOM] * 2, "file replaced")
    # comments, blank lines and padding are ignored, a short term never matches
    write_site(["# acmecorp", "", "   ", "  Zeta Works  ", "# hidden term", "abc"])
    check(rooms_for(r, "zeta works") == [m.WORK_ROOM] * 2, "padded term")
    check(rooms_for(r, "acmecorp") == [m.NOTES_ROOM] * 2, "comment line")
    check(rooms_for(r, "# hidden term") == [m.NOTES_ROOM] * 2, "comment is no term")
    check(rooms_for(r, "abc") == [m.NOTES_ROOM] * 2, "short site term")
    check(rooms_for(r, "a # b") == [m.NOTES_ROOM] * 2, "no empty term matches all")
    # a missing site file (or none at all) means no always-terms: nothing is work
    SITE_TERMS.unlink()
    check(rooms_for(r, "acmecorp zeta works") == [m.NOTES_ROOM] * 2, "no site file")
    check(rooms_for(r, "") == [m.NOTES_ROOM] * 2, "empty text, no terms")
    # an unreadable site file counts as missing and is logged once
    del LOGS[:]
    SITE_TERMS.mkdir()
    for _ in range(3):
        check(rooms_for(r, "acmecorp") == [m.NOTES_ROOM] * 2, "unreadable site file")
    SITE_TERMS.rmdir()
    check(
        sum("site work terms file unreadable" in x for x in LOGS) == 1,
        f"logged {LOGS}",
    )
    # the path comes from IRIS_SITE_WORK_TERMS, else the config folder of the owner
    keep = dict(os.environ)
    try:
        os.environ.pop("IRIS_SITE_WORK_TERMS")
        os.environ["XDG_CONFIG_HOME"] = str(TMP / "xdg")
        check(
            m.iris_work.site_terms_path() == TMP / "xdg" / "iris" / "work-terms",
            f"{m.iris_work.site_terms_path()}",
        )
        os.environ.pop("XDG_CONFIG_HOME")
        os.environ["HOME"] = str(TMP / "home")
        check(
            m.iris_work.site_terms_path()
            == TMP / "home" / ".config" / "iris" / "work-terms",
            f"{m.iris_work.site_terms_path()}",
        )
    finally:
        os.environ.clear()
        os.environ.update(keep)
    write_site(["acmecorp", "acme corp"])
    # the log never holds the owner's words
    check(not any("acme" in x for x in LOGS), f"words in the journal: {LOGS}")


def write_site(lines):
    """Write the site terms file (IRIS_SITE_WORK_TERMS) with a new mtime."""
    SITE_TERMS.write_text("\n".join(lines) + "\n")
    stamp = max(os.stat(SITE_TERMS).st_mtime_ns, 1) + 7 * 10**9 + len(lines) * 10**9
    os.utime(SITE_TERMS, ns=(stamp, stamp))


def write_terms(terms):
    """Write work-terms.json with a new mtime, so the cache reads it again."""
    m.WORK_TERMS_FILE.parent.mkdir(exist_ok=True)
    m.WORK_TERMS_FILE.write_text(json.dumps({"generated_at": "now", "terms": terms}))
    stamp = max(os.stat(m.WORK_TERMS_FILE).st_mtime_ns, 1) + len(terms) * 10**9
    os.utime(m.WORK_TERMS_FILE, ns=(stamp, stamp))


def rooms_for(r, text):
    """The rooms a reply to `text` that carries no header is posted to."""
    r.voice._posts.queue.clear()
    finish(r, "Fine.", text=text)
    return rooms(r)


def test_a_tool_marker_marks_the_session_and_is_consumed():
    r = setup()
    path = marker()
    finish(r, "Two threads need a review.", text="where are we")
    check(rooms(r) == [m.WORK_ROOM] * 2, f"rooms {rooms(r)}")
    check(not path.exists(), "the marker is deleted when the run finishes")
    check(spoken(r) == ["Two threads need a review."], f"spoken {spoken(r)}")
    check(r.work_at, "the exchange is a work exchange")
    # the next run of the same session is personal again
    finish(r, "It is sunny.", text="weather")
    check(rooms(r)[-2:] == [m.NOTES_ROOM] * 2, f"the next run: {rooms(r)}")
    # no work room: nowhere
    r = setup(work_room=None)
    marker()
    finish(r, "Two threads need a review.")
    check(drain(r) == [], f"posted {SENT}")
    # another session's marker, or none, changes nothing
    r = setup()
    other = marker("iris-voice-2")
    finish(r, "It is sunny.", text="weather")
    check(rooms(r) == [m.NOTES_ROOM] * 2, f"another session's marker: {rooms(r)}")
    check(other.exists(), "another session's marker is left alone")
    # a marker nobody touched for an hour is a dead run's: ignored and removed
    r = setup()
    path = marker()
    old = path.stat().st_mtime - m.WORK_MARKER_MAX_AGE_S - 60
    os.utime(path, (old, old))
    finish(r, "It is sunny.", text="weather")
    check(rooms(r) == [m.NOTES_ROOM] * 2, f"a stale marker: {rooms(r)}")
    check(not path.exists(), "a stale marker is deleted")
    # a session whose other run is still in flight keeps the marker for it
    r = setup()
    path = marker()
    with r.lock:
        r.register_run("r2", "iris-voice-1", m.Utterance("and the second"))
    finish(r, "Two threads.", text="where are we")
    check(rooms(r) == [m.WORK_ROOM] * 2, f"rooms {rooms(r)}")
    check(path.exists(), "the marker stays for the run still in flight")
    r.finish_run("r2", "iris-voice-1", "One more.", False, 99)
    check(not path.exists(), "and goes with the last run of the session")
    check(rooms(r)[-2:] == [m.WORK_ROOM] * 2, f"the second run: {rooms(r)}")


def test_the_backstops_only_add_the_mark():
    r = setup()
    marker()
    finish(r, "=> work\nTwo threads.", text="acmecorp status")
    check(rooms(r) == [m.WORK_ROOM] * 2, f"every sign at once: {rooms(r)}")
    check(spoken(r) == ["Two threads."], f"spoken {spoken(r)}")
    # no sign: personal, with or without a work room and a terms file
    write_terms(["billing api"])
    for with_room in (WORK_ID, None):
        r = setup(work_room=with_room)
        write_terms(["billing api"])
        finish(r, "It is sunny.", text="weather")
        check(rooms(r) == [m.NOTES_ROOM] * 2, f"personal: {rooms(r)}")


def test_an_ignored_reply_is_posted_to_the_room_its_session_belongs_to():
    for reply, text, has_marker in (
        ("=> work\n[IGNORE]", "play something", False),
        ("[IGNORE]", "how is acmecorp", False),
        ("[IGNORE]", "play something", True),
        ("**=> work**\n[IGNORE]", "play something", False),
    ):
        r = setup()
        if has_marker:
            marker()
        finish(r, reply, text=text, bare=True)
        check(rooms(r) == [m.WORK_ROOM] * 2, f"{reply!r} {text!r}: {rooms(r)}")
        sent = drain(r)
        check(
            [room for room, _ in sent] == [WORK_ID] * 2
            and sent[1][1] == f"Iris: {m.NOT_CAUGHT}",
            f"{reply!r}: sent {sent}",
        )
    r = setup(work_room=None)
    finish(r, "[IGNORE]", text="how is acmecorp", bare=True)
    check(drain(r) == [], f"posted {SENT}")
    r = setup()
    finish(r, "[IGNORE]", text="play something", bare=True)
    check(rooms(r) == [m.NOTES_ROOM] * 2, f"a personal ignore: {rooms(r)}")
    r = setup()
    finish(r, "[IGNORE]", text="how is acmecorp", bare=False)
    check(drain(r) == [], f"nothing without a bare wake or a clip: {SENT}")


def approve(r, what, feed=None, marked=False):
    """A real RunWatcher raises an approval for `what`; returns the rooms posted."""
    text = "deploy it"
    req = m.Utterance(text)
    with r.lock:
        seq = r.register_run("r1", "iris-voice-1", req)
    if marked:
        marker()
    watcher = REAL_WATCHER(r, "r1", "iris-voice-1", False, seq)
    if feed:
        watcher.stream.feed(feed)
    watcher.ask_approval({"description": what})
    return [p for p in r.voice._posts.queue]


def test_an_approval_prompt_goes_to_the_room_its_session_belongs_to():
    r = setup()
    posts = approve(r, "run git push on the build branch")
    check(
        [(p[0], p[2]) for p in posts]
        == [
            (
                "Iris (approval needed): run git push on the build branch. Yes or no?",
                m.NOTES_ROOM,
            )
        ],
        f"personal: {posts}",
    )
    for what, feed, marked in (
        ("run git push on the acmecorp repo", None, False),
        ("run git push", "=> work\nTwo threads need a review. ", False),
        ("run git push", "**=> work.**\nThe build failed. ", False),
        ("run git push", None, True),
    ):
        r = setup()
        posts = approve(r, what, feed=feed, marked=marked)
        check([p[2] for p in posts] == [m.WORK_ROOM], f"{what!r}: {posts}")
        check(drain(r) == [(WORK_ID, posts[0][0])], f"{what!r}: sent {SENT}")
    r = setup(work_room=None)
    approve(r, "run git push on the acmecorp repo")
    check(drain(r) == [], f"no work room: {SENT}")


def say_long(r, rid, feed, final=None, session="iris-voice-1", text="what is up"):
    """A stream for a long reply (past the sentence cap); returns what was spoken."""
    with r.lock:
        r.register_run(rid, session, m.Utterance(text))
    stream = m.ReplyStream(r, rid, 1)
    del r.voice._q[:]
    stream.feed(feed)
    stream.boundary()
    if final is not None:
        stream.finish(final, None)
    return spoken(r)


LONG = "One thing. Two things. Three things. Four things. Five things."


def test_the_rest_notice_names_the_room_the_rest_is_posted_to():
    r = setup()
    said = say_long(r, "r1", LONG)
    check(said[-1] == m.REST_NOTICE, f"personal: {said}")
    r = setup()
    said = say_long(r, "r1", "=> work\n" + LONG)
    check(said[-1] == m.WORK_REST_NOTICE, f"marked: {said}")
    check(m.WORK_REST_NOTICE == "The rest is in the work room.", m.WORK_REST_NOTICE)
    r = setup()
    said = say_long(r, "r1", LONG, text="how is acmecorp")
    check(said[-1] == m.WORK_REST_NOTICE, f"words: {said}")
    r = setup()
    marker()
    said = say_long(r, "r1", LONG)
    check(said[-1] == m.WORK_REST_NOTICE, f"marker: {said}")
    # the final reply carries the mark the stream did not see
    r = setup()
    said = say_long(r, "r1", "One thing. ", final="=> work\n" + LONG)
    check(said[-1].endswith(m.WORK_REST_NOTICE), f"final reply: {said}")
    # a work reply with no work room: the rest is posted nowhere, so nothing says it is
    r = setup(work_room=None)
    said = say_long(r, "r1", "=> work\n" + LONG)
    check(
        said == ["One thing.", "Two things.", "Three things."],
        f"no room, streaming: {said}",
    )
    r = setup(work_room=None)
    said = say_long(r, "r1", "One thing. ", final="=> work\n" + LONG)
    check(not any("room" in x for x in said), f"no room, final reply: {said}")
    check(said[-1].endswith("Three things."), f"no room, final reply: {said}")


def test_the_speaker_keeps_the_rest_notice_of_the_room_the_reply_went_to():
    """The reply stream caps a reply at three sentences and says where the rest is. What the
    speaker then says (speech_text) must be that item as it is: a long final reply is one
    item of three sentences and the notice, and it once came out with the voice notes
    room's notice, whatever room the reply was posted to."""
    sentences = " ".join(
        f"Part {n} " + "goes on and on here " * 12 + "end." for n in "ABCD"
    )
    for feed, notice in (("", m.REST_NOTICE), ("=> work\n", m.WORK_REST_NOTICE)):
        r = setup()
        said = say_long(r, "r1", "", final=feed + sentences)
        check(len(said) == 1 and said[0].endswith(notice), f"{feed!r}: {said}")
        check(len(said[0]) > 600, "the item must be long enough to hit the old cap")
        out = [m.speech_text(x) for x in said]
        check(out == said, f"{feed!r}: the speaker changed {said} into {out}")
    r = setup(work_room=None)
    said = say_long(r, "r1", "", final="=> work\n" + sentences)
    out = [m.speech_text(x) for x in said]
    check(out == said and "room" not in out[0], f"no work room: {out}")


def test_the_environment_is_the_guards_not_the_live_one():
    check(m.WORK_ROOM_FILE.parent == TMP, f"WORK_ROOM_FILE {m.WORK_ROOM_FILE}")
    stub = pathlib.Path(m.IRIS_MATRIX_SEND)
    check(stub.name == "iris-matrix-send", f"{stub}")
    check(
        stub.parent == pathlib.Path(os.environ["PATH"].split(os.pathsep)[0]),
        f"{stub} is not the guard's stub",
    )


test_the_work_header_is_read_like_a_header_and_is_not_a_route()
test_a_work_session_goes_to_the_work_room_only()
test_a_work_session_with_no_work_room_is_posted_nowhere()
test_a_personal_session_still_goes_to_the_voice_notes_room()
test_every_other_post_keeps_going_to_the_voice_notes_room()
test_an_ignored_work_reply_posts_nothing()
test_the_header_is_never_spoken_while_the_reply_streams()
test_the_fast_tier_never_sees_a_work_exchange()
test_the_work_room_id_is_read_on_each_post()
test_a_header_near_miss_still_marks_the_reply_as_work()
test_work_words_in_his_request_or_the_reply_mark_the_session()
test_a_tool_marker_marks_the_session_and_is_consumed()
test_the_backstops_only_add_the_mark()
test_an_ignored_reply_is_posted_to_the_room_its_session_belongs_to()
test_an_approval_prompt_goes_to_the_room_its_session_belongs_to()
test_the_rest_notice_names_the_room_the_rest_is_posted_to()
test_the_speaker_keeps_the_rest_notice_of_the_room_the_reply_went_to()
test_the_environment_is_the_guards_not_the_live_one()
print("ok: the work mark (header, words, tool marker, approvals, notice, rooms)")
