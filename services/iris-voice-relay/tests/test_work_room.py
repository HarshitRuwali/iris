"""The work header: a Hermes reply that starts with `=> work` holds content from his work.
It is never spoken, posted or remembered, and its session ("You:" and "Iris:") is posted to
the work room, never to the voice notes room; with no work room it is posted nowhere. A
session with no such header still goes to the voice notes room.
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
LOGS = []
m.log = LOGS.append
REAL_RUN = subprocess.run
NOTES_ID, WORK_ID = "!notes:example.org", "!work:example.org"
SENT = []  # (room id, message) of every iris-matrix-send the real poster would run
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-work-room-test-"))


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


m.api, m.RunWatcher = fake_api, NoWatcher


def fake_run(cmd, **kwargs):
    """The poster's one subprocess: iris-matrix-send. Never the live gateway socket."""
    check(cmd[0] == m.IRIS_MATRIX_SEND, f"unexpected command {cmd}")
    check(cmd[1] == "-q" and cmd[2] == "--to", f"unexpected arguments {cmd}")
    SENT.append((cmd[3].removeprefix("matrix:"), cmd[4]))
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
    if work_room is not None:
        m.WORK_ROOM_FILE.write_text(work_room + "\n")
    del SENT[:], LOGS[:]
    r = m.Relay()
    r.local.runner = forbidden
    return r


def finish(r, reply, text="what is on my plate at work", wav=None):
    """A Hermes run for `text` ends with `reply`, the real way (RunWatcher.finish_run's
    caller): his words and the recording are posted with it."""
    req = m.Utterance(text, wav=wav)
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
        check(m.is_work_header(line), f"{line!r} is a work header")
    for line in (
        "work",
        "=> works",
        "=> network",
        "=> answer",
        "=> hermes: work",
        "Working on it => work",
        "",
    ):
        check(not m.is_work_header(line), f"{line!r} is not a work header")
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
    finish(r, "=> work\nTwo T3 threads need a review.", text="where are we on ardia")
    with r.lock:
        r.add_exchange("what is the weather", "It is sunny.")
    roles = [h["content"] for h in r.recent_history()]
    check(
        roles
        == [
            "where are we on ardia",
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
        not any("T3 threads" in x or "ardia" in x for x in sent),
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
test_the_environment_is_the_guards_not_the_live_one()
print("ok: the work header (parsing, stripping, work room routing, no room, personal)")
