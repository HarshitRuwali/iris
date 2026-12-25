"""Run: python3 -I services/iris-voice-relay/tests/test_streaming.py (from the repo root).

Checks the relay's latency work: a reply is spoken sentence by sentence while Hermes still
streams it (message.delta), with the same guarantees as before (order by request number,
HOLD_S, barge-in, the Friday guard, the yes/no question, "[IGNORE]" never spoken or
posted, at most three sentences out loud); the resident synthesiser's socket is used when
it is there and IRIS_TTS_BIN is spawned when it is not; the next sentence is synthesised
while the one before plays; the history only grows at its end until it is cut back; a run
with no text for RUN_DEADLINE_S makes her say so once, and a reply that comes too late is
only posted; one "latency:" line per answered request. Everything is stubbed: the event
streams are in-memory SSE frames, the synthesiser is a fake (or a thread on a Unix socket in
a temporary directory), the player is a fake, and no file outside a temporary directory is
touched.
"""

import contextlib
import importlib.util
import itertools
import json
import os
import pathlib
import re
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker


spec = importlib.util.spec_from_file_location(
    "iris_voice_relay",
    pathlib.Path(__file__).resolve().parent.parent / "iris_voice_relay.py",
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.speaker_silent = lambda: (
    False
)  # the muted-speaker check has its own tests (test_speaker_muted.py)

REAL_RUN, REAL_POPEN, REAL_API = subprocess.run, subprocess.Popen, m.api
REAL_READ_EVENTS = m.read_events
LOGS = []
m.log = LOGS.append
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-streaming-test-"))
WAV_TEXT = {}  # wav path -> the text it was made from
SPAWNED = []  # the text of every IRIS_TTS_BIN spawn
EVENTS = []  # ("synth" | "play" | "end", text, time.monotonic()) in the order they happened
COUNTER = [0]
NO_SOCKET = str(TMP / "no-tts.sock")  # nothing listens there


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)
    for sub in ("spool", "notes"):
        (TMP / sub).mkdir()
    m.SPOOL, m.NOTES = TMP / "spool", TMP / "notes"
    m.ARM, m.SPEAKING, m.BARGE, m.MIC_SILENT, m.FOLLOW, m.DUCK, m.PENDING = (
        m.SPOOL / n
        for n in (
            ".arm",
            ".speaking",
            ".barge",
            ".mic-silent",
            ".follow",
            ".duck",
            ".pending",
        )
    )
    os.environ["IRIS_BG_DIR"] = str(TMP / "background")  # never the real one
    os.environ["SOLOIST_DEVICE_ID_FILE"] = str(TMP / "device_id")
    os.environ["IRIS_TTS_SOCKET"] = NO_SOCKET


# ---- stand-ins -----------------------------------------------------------------------------


def fake_tts(*args, **kwargs):
    """The spawned synthesiser: remembers which text each wav holds."""
    cmd = args[0]
    SPAWNED.append(cmd[-1])
    WAV_TEXT[cmd[-4]] = cmd[-1]
    EVENTS.append(("synth", cmd[-1], time.monotonic()))
    time.sleep(Pace.synth_s)
    return subprocess.CompletedProcess(cmd, 0)


class Pace:
    """How long the fake player plays and the fake synthesiser takes, in seconds."""

    play_s = 0.0
    synth_s = 0.0


class FakePlayer:
    """A pw-play that plays for Pace.play_s seconds (and stops when terminated)."""

    def __init__(self, cmd, **kwargs):
        self.text = WAV_TEXT.get(cmd[-1])
        self.end = time.monotonic() + Pace.play_s
        self.over = False
        EVENTS.append(("play", self.text, time.monotonic()))

    def poll(self):
        if not self.over and time.monotonic() < self.end:
            return None
        self.stop()
        return 0

    def stop(self):
        if not self.over:
            self.over = True
            EVENTS.append(("end", self.text, time.monotonic()))

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        self.stop()

    def kill(self):
        self.stop()


class Audio:
    """While in use: the spawned synthesiser and the player are fakes, taking `synth_s`
    and `play_s` seconds."""

    def __init__(self, play_s=0.0, synth_s=0.0):
        self.play_s, self.synth_s = play_s, synth_s

    def __enter__(self):
        subprocess.run, subprocess.Popen = fake_tts, FakePlayer
        Pace.play_s, Pace.synth_s = self.play_s, self.synth_s
        del EVENTS[:], SPAWNED[:]
        return self

    def __exit__(self, *exc):
        subprocess.run, subprocess.Popen = REAL_RUN, REAL_POPEN
        Pace.play_s = Pace.synth_s = 0.0


@contextlib.contextmanager
def listening(path):
    """A listening Unix socket at `path`."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(path)
        sock.listen(4)
        yield sock


class TtsServer:
    """A resident synthesiser on a Unix socket, which IRIS_TTS_SOCKET points at while it
    runs: `mode` is "ok", "error" (answers {"ok": false}), "close" (hangs up without a
    word) or "hang" (never answers)."""

    def __init__(self, mode="ok"):
        COUNTER[0] += 1
        self.path = str(TMP / f"tts{COUNTER[0]}.sock")
        self.mode = mode
        self.requests = []
        self.stop = threading.Event()
        self.stack = contextlib.ExitStack()
        self.thread = None

    def __enter__(self):
        listener = self.stack.enter_context(listening(self.path))
        os.environ["IRIS_TTS_SOCKET"] = self.path
        self.thread = threading.Thread(target=self.serve, args=(listener,), daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        os.environ["IRIS_TTS_SOCKET"] = NO_SOCKET
        self.stop.set()
        self.thread.join(3)
        self.stack.close()

    def serve(self, listener):
        while not self.stop.is_set():
            ready, _, _ = select.select([listener], [], [], 0.05)
            if ready:
                self.handle(listener)

    def handle(self, listener):
        conn, _ = listener.accept()
        with conn:
            self.answer(conn)

    def answer(self, conn):
        conn.settimeout(2)
        line = b""
        while not line.endswith(b"\n"):
            line += conn.recv(4096)
        request = json.loads(line)
        self.requests.append(request)
        if self.mode == "ok":
            pathlib.Path(request["out"]).write_bytes(b"RIFF")
            WAV_TEXT[request["out"]] = request["text"]
            conn.sendall(b'{"ok": true, "audio_s": 1.5, "synth_s": 0.2}\n')
        elif self.mode == "error":
            conn.sendall(b'{"ok": false, "error": "model not loaded"}\n')
        elif self.mode == "hang":
            self.stop.wait(1)


class GatedStream:
    """An event stream (SSE frames, as Hermes writes them) that blocks after `before`
    frames until `go` is set, like a run that is still thinking."""

    def __init__(self, frames, before):
        self.lines = []
        for i, event in enumerate(frames):
            event = {"run_id": "r1", "timestamp": 1.0, **event, "seq": i}
            self.lines += [f"id: {i}\n", f"data: {json.dumps(event)}\n", "\n"]
        self.gate = before * 3
        self.pos = 0
        self.go = threading.Event()

    def readline(self):
        if self.pos == self.gate:
            self.go.wait(5)
        if self.pos >= len(self.lines):
            return b""
        self.pos += 1
        return self.lines[self.pos - 1].encode()


# ---- helpers -------------------------------------------------------------------------------


def new_relay():
    return m.Relay()


def files():
    COUNTER[0] += 1
    wav, note = m.NOTES / f"{COUNTER[0]}.wav", m.NOTES / f"{COUNTER[0]}.json"
    wav.write_bytes(b"RIFF")
    note.write_text("{}")
    return wav, note


def start(
    r, rid, text="what is the weather", age=0.0, test=False, bare=False, origin="wake"
):
    """Register a request that came `age` seconds ago (`bare`: it followed an acknowledged
    bare wake phrase; `origin`: "wake" or "follow"); returns its real watcher."""
    wav, note = files()
    req = m.Utterance(text, origin, wav, note, time.time() - age, bare)
    seq = 0 if test else r.register_run(rid, "s" + rid, req, True)
    return m.RunWatcher(r, rid, "s" + rid, test, seq), wav


def delta(w, *parts):
    for part in parts:
        w.handle({"event": "message.delta", "run_id": w.rid, "delta": part})


def tool(w):
    w.handle({"event": "tool.started", "run_id": w.rid, "tool": "web_search"})


def done(r, w, reply):
    """The run ended with `reply`: what the watcher does after run.completed."""
    r.finish_run(
        w.rid,
        w.session,
        reply,
        w.test,
        w.seq,
        w.stream,
        spoke=w.said_working,
    )


def queued(r):
    return [item[1] for item in r.voice._q]


def posts(r):
    # (text, media): the room a post goes to is checked in test_work_room.py
    return [r.voice._posts.get_nowait()[:2] for _ in range(r.voice._posts.qsize())]


def say_all(r):
    """Speak everything queued, the way the speaker thread would; returns the texts the
    synthesiser was asked for, in order."""
    with Audio():
        while r.voice._q:
            r.voice._speak_next()
        return list(SPAWNED)


def wait_for(condition, seconds=5.0):
    """Poll until `condition()` holds or `seconds` pass; returns its last value."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not condition():
        time.sleep(0.02)
    return condition()


def latency_lines():
    return [x for x in LOGS if x.startswith("latency:")]


# ---- tests ---------------------------------------------------------------------------------


def test_sentence_one_is_spoken_before_the_run_ends():
    """The real path: SSE frames -> pump_events -> RunWatcher.run. The stream is held open
    after the third fragment; sentence 1 must be queued while the run has not ended."""
    r = new_relay()
    w, _ = start(r, "r1")
    frames = [{"event": "run.started"}]
    for part in ("It’s five", " o’clock in", " Pune right now. The ", "sky is clear"):
        frames.append({"event": "message.delta", "delta": part})
    frames.append({"event": "message.delta", "delta": " and warm. "})
    frames.append({"event": "run.completed", "output": "x"})
    stream = GatedStream(frames, before=4)  # held after run.started and 3 deltas
    m.read_events = lambda rid, events: (
        m.pump_events(stream, events),
        events.put({"event": "relay.stream_closed"}),
    )
    reply = "It’s five o’clock in Pune right now. The sky is clear and warm."
    m.api = lambda method, path, body=None, timeout=30: {
        "status": "completed",
        "output": reply,
    }
    thread = threading.Thread(target=w.run, daemon=True)
    thread.start()
    for _ in range(100):
        if r.voice._q:
            break
        time.sleep(0.05)
    try:
        check(
            queued(r) == ["It’s five o’clock in Pune right now."],
            f"sentence 1 not queued before the run ended: {queued(r)}",
        )
        check("r1" in r.runs and thread.is_alive(), "the run had already ended")
    finally:
        stream.go.set()
        thread.join(10)
        m.read_events, m.api = REAL_READ_EVENTS, REAL_API
    check(not thread.is_alive() and r.runs == {}, "the run did not finish")
    check(
        queued(r)
        == [
            "It’s five o’clock in Pune right now.",
            "The sky is clear and warm.",
        ],
        f"spoken: {queued(r)}",
    )
    got = posts(r)
    check(
        [x[0] for x in got] == ["You: what is the weather", f"Iris: {reply}"],
        f"the room did not get one You and one Iris post: {got}",
    )
    say_all(r)


def test_the_speaker_gets_pieces_in_order_and_each_once():
    r = new_relay()
    w, _ = start(r, "r1")
    text = "First sentence here. Second one follows, with a comma. Third and last."
    for i in range(0, len(text), 7):  # arbitrary 7-character fragments
        delta(w, text[i : i + 7])
    check(
        queued(r) == ["First sentence here.", "Second one follows, with a comma."],
        f"{queued(r)}",
    )
    done(r, w, text)
    check(
        queued(r)
        == [
            "First sentence here.",
            "Second one follows, with a comma.",
            "Third and last.",
        ],
        f"{queued(r)}",
    )


def test_ignore_streamed_in_pieces_is_never_spoken_or_posted():
    for pieces, reply in (
        (["[IGN", "ORE", "]"], "[IGNORE]"),
        (["[ig", "nore].", " "], "[ignore]."),
        (["[IGNORE]", "\n"], "[IGNORE]"),
    ):
        r = new_relay()
        w, wav = start(r, "r1", text="She was supposed to talk about the box")
        for piece in pieces:
            delta(w, piece)
            check(queued(r) == [], f"{pieces}: spoke a piece of [IGNORE]: {queued(r)}")
        done(r, w, reply)
        check(queued(r) == [], f"{pieces}: [IGNORE] was spoken: {queued(r)}")
        check(posts(r) == [], f"{pieces}: [IGNORE] was posted")
        check(not wav.exists(), f"{pieces}: the recording was kept")
        check(r.history == [], f"{pieces}: [IGNORE] was remembered")
    r = new_relay()  # text that starts like [IGNORE] is held back however long it gets
    w, _ = start(r, "r1")
    delta(w, "[IGNORE] this is only the television talking. And more talk. ")
    delta(w, "\n\nStill more. ")
    check(queued(r) == [], f"streamed text that starts with [IGNORE]: {queued(r)}")
    r = new_relay()  # a short reply is held until the run ends, then spoken whole
    w, _ = start(r, "r1")
    delta(w, "It's nine. ")
    check(queued(r) == [], "spoke before 12 characters were in")
    done(r, w, "It's nine.")
    check(queued(r) == ["It's nine."], f"{queued(r)}")


def test_a_bare_done_is_posted_and_remembered_but_not_spoken():
    """A music action Hermes ran itself ends with "Done.": the music changing is the answer."""
    for pieces, reply in (
        (["Done."], "Done."),
        (["do", "ne"], "done"),
        ([], " Done! "),
    ):
        r = new_relay()
        w, wav = start(r, "r1", text="Iris, play Bohemian Rhapsody.")
        tool(w)
        for piece in pieces:
            delta(w, piece)
        done(r, w, reply)
        check(queued(r) == [], f"{reply!r} was spoken: {queued(r)}")
        got = posts(r)
        check(("Iris: " + reply) in [p[0] for p in got], f"not posted: {got}")
        check(wav.exists(), f"{reply!r}: the recording was deleted")
        check(r.history != [], f"{reply!r} was not remembered")
    r = new_relay()  # "Done" inside a longer reply is spoken as usual
    w, _ = start(r, "r1")
    done(r, w, "Done. It is playing on the kitchen speaker.")
    check(queued(r) != [], "a reply that starts with Done. was not spoken")


def test_ignore_after_a_reason_is_still_ignored():
    """A weaker model was seen answering with a reason before the token; that reply is
    background audio too: nothing more is spoken, nothing posted, nothing remembered."""
    r = new_relay()
    w, wav = start(r, "r1", text="She was supposed to talk about the box")
    reply = "This is not addressed to Iris, it is the TV. [IGNORE]"
    delta(w, "This is not addressed to Iris, it is the TV. ")
    delta(w, "[IGNORE]")
    done(r, w, reply)
    check(
        not any("[IGNORE" in q.upper() for q in queued(r)),
        f"spoke the token: {queued(r)}",
    )
    check(posts(r) == [], f"a reason plus [IGNORE] was posted: {posts(r)}")
    check(not wav.exists(), "the recording of a reason plus [IGNORE] was kept")
    check(r.history == [], "a reason plus [IGNORE] was remembered")
    check(m.is_ignore("Not for me. [ignore]"), "lower-case token after a reason")
    check(not m.is_ignore("Ignore the noise, it is nothing."), "the word ignore alone")


def test_text_before_a_tool_call_never_repeats_a_sentence():
    # the final reply holds only what came after the tool
    r = new_relay()
    w, _ = start(r, "r1")
    delta(w, "Let me check the weather for you.")
    check(queued(r) == [], "spoke a sentence that is not finished (no space after it)")
    tool(w)
    check(queued(r) == ["Let me check the weather for you."], f"{queued(r)}")
    delta(w, "\n\nIt is sunny and warm in Pune today.")
    done(r, w, "It is sunny and warm in Pune today.")
    check(
        queued(r)
        == ["Let me check the weather for you.", "It is sunny and warm in Pune today."],
        f"{queued(r)}",
    )
    # the final reply repeats the text before the tool
    r = new_relay()
    w, _ = start(r, "r1")
    delta(w, "Let me check the weather for you.")
    tool(w)
    delta(w, "\n\nIt is sunny and warm in Pune today.")
    done(
        r, w, "Let me check the weather for you.\n\nIt is sunny and warm in Pune today."
    )
    check(
        queued(r)
        == ["Let me check the weather for you.", "It is sunny and warm in Pune today."],
        f"repeated: {queued(r)}",
    )
    # the final reply is exactly what was streamed: nothing more to say
    r = new_relay()
    w, _ = start(r, "r1")
    delta(w, "Checking the forecast now. ")
    done(r, w, "Checking the forecast now.")
    check(queued(r) == ["Checking the forecast now."], f"{queued(r)}")
    # text before the tool is not a prefix of the final one, and shares a sentence with it
    r = new_relay()
    w, _ = start(r, "r1")
    delta(w, "Looking that up now. Found the answer. ")
    done(r, w, "Found the answer. It is five o'clock.")
    check(
        queued(r)
        == ["Looking that up now.", "Found the answer.", "It is five o'clock."],
        f"{queued(r)}",
    )
    heard = [x.rstrip(".") for x in queued(r)]
    check(len(heard) == len(set(heard)), "a sentence was spoken twice")
    # no sentence of the substring kind is dropped: "No." is not part of "piano."
    check(
        m.unspoken("No. Fine.", ["I play the piano."]) == "No. Fine.",
        "a sentence was taken for a piece of another",
    )
    # nothing streamed at all: the reply is spoken as it is
    r = new_relay()
    w, _ = start(r, "r1")
    done(r, w, "It is five o'clock.")
    check(queued(r) == ["It is five o'clock."], f"{queued(r)}")


def test_hermes_connection_warnings_are_not_spoken():
    r = new_relay()
    w, _ = start(r, "r1")
    delta(w, "\n\n⚠ Connection dropped mid tool-call; reconnecting…\n\n")
    delta(w, "Here is the answer for you. ")
    done(r, w, "Here is the answer for you.")
    check(queued(r) == ["Here is the answer for you."], f"{queued(r)}")


def test_two_parallel_runs_keep_request_order():
    r = new_relay()
    w1, _ = start(r, "r1", "first")
    w2, _ = start(r, "r2", "second")
    delta(w2, "The second run answers first. It is quick. ")
    done(r, w2, "The second run answers first. It is quick.")
    check(
        [it[0] for it in r.voice._q] == [2, 2],
        f"seq of run 2: {[it[0] for it in r.voice._q]}",
    )
    check(r.voice._next_item() is None, "run 2 was spoken ahead of the running run 1")
    delta(w1, "The first run speaks now. ")
    item = r.voice._next_item()
    check(item and item[:2] == (1, "The first run speaks now."), f"{item}")
    done(r, w1, "The first run speaks now. And it ends.")
    order = []
    for _ in range(3):
        order.append(r.voice._next_item()[1])
    check(
        order == ["And it ends.", "The second run answers first.", "It is quick."],
        f"{order}",
    )
    # run 1 started long ago: it no longer holds run 2 back ... until it says something
    r = new_relay()
    w1, _ = start(r, "r1", "first")
    w2, _ = start(r, "r2", "second")
    r.runs["r1"]["started"] = time.time() - m.HOLD_S - 5
    delta(w2, "The second run answers first. ")
    item2 = r.voice._q[0]
    check(not r.voice._held_back(item2, r.active_runs()), "an old run holds run 2 back")
    delta(w1, "But now the first one talks. ")
    check(r.voice._held_back(item2, r.active_runs()), "a run mid-reply was cut into")


def test_the_three_sentence_cap():
    five = "One is here. Two is here. Three is here. Four is here. Five is here."
    # streamed
    r = new_relay()
    w, _ = start(r, "r1")
    for i in range(0, len(five), 5):
        delta(w, five[i : i + 5])
    done(r, w, five)
    want = ["One is here.", "Two is here.", "Three is here.", m.REST_NOTICE]
    check(queued(r) == want, f"streamed: {queued(r)}")
    check(posts(r)[-1][0] == f"Iris: {five}", "the room did not get the whole reply")
    # all at once (nothing streamed)
    r = new_relay()
    w, _ = start(r, "r1")
    done(r, w, five)
    check(
        queued(r) == ["One is here. Two is here. Three is here. " + m.REST_NOTICE],
        f"at once: {queued(r)}",
    )
    # exactly three: no notice
    r = new_relay()
    w, _ = start(r, "r1")
    three = "One is here. Two is here. Three is here."
    for i in range(0, len(three), 5):
        delta(w, three[i : i + 5])
    done(r, w, three)
    check(
        queued(r) == ["One is here.", "Two is here.", "Three is here."], f"{queued(r)}"
    )
    # a question still gets asked after the cap
    r = new_relay()
    w, _ = start(r, "r1")
    five_q = five.replace("Five is here.", "Shall I go on? Yes or no?")
    for i in range(0, len(five_q), 5):
        delta(w, five_q[i : i + 5])
    done(r, w, five_q)
    check(r.yesno is not None, "the question was lost")
    check(
        queued(r)[-1] == "Yes or no?" and r.voice._q[-1][2] is r.yesno, f"{queued(r)}"
    )


def test_friday_guard_applies_to_each_sentence():
    r = new_relay()
    w, _ = start(r, "r1")
    text = "Sure thing, it is booked. Friday works for me! The deadline is Friday."
    for i in range(0, len(text), 6):
        delta(w, text[i : i + 6])
    done(r, w, text)
    said = say_all(r)
    check(len(said) == 3, f"{said}")
    for sentence in said:
        check(not sentence.lower().startswith("friday"), f"starts with Friday: {said}")
    check("On Friday works for me!" in said, f"{said}")
    check(said[-1] == "The deadline is Friday.", f"mid-sentence Friday changed: {said}")
    check(m.speech_text("*Done* [ok] #1") == "Done ok 1", "markup is not stripped")


def test_a_long_run_on_is_cut_at_a_comma():
    clause = "this part of the sentence goes on and on without ending"
    text = ", ".join([clause] * 4) + ". Then it stops."
    check(len(text) > m.CLAUSE_CHARS + 50, "test text too short")
    r = new_relay()
    w, _ = start(r, "r1")
    for i in range(0, len(text), 9):
        delta(w, text[i : i + 9])
    first = queued(r)
    check(first and first[0].endswith(",") and not first[0].endswith("."), f"{first}")
    check(len(first[0]) <= m.CLAUSE_CHARS + 1, f"piece too long: {len(first[0])}")
    done(r, w, text)
    check(" ".join(queued(r)) == text, f"pieces do not add up: {queued(r)}")
    # a short sentence with commas is one piece; cut_point returns (end, whole sentence)
    for text, marker in (
        ("Yes, it is, as far as I know. Next.", "know."),
        ("It is 3.5 miles. Next", "miles."),
        ("Ask Dr. Rao about it. Next", "it."),
        ("One.\nTwo", "One."),
    ):
        end = text.index(marker) + len(marker)
        check(m.cut_point(text) == (end, True), f"{text!r}: {m.cut_point(text)}")
    check(m.cut_point("No end in sight") is None, "cut without an end")
    check(m.cut_point("No end in sight", final=True) == (15, True), "final cut")
    check(
        m.split_sentences("One. Two!\nThree? Four")
        == ["One.", "Two!", "Three?", "Four"],
        "split",
    )


ASK = "I will restart the gateway now. Yes or no?"


def stream_in_fours(w, text):
    for i in range(0, len(text), 4):
        delta(w, text[i : i + 4])


def test_yes_no_detection_still_works_on_streamed_replies():
    r = new_relay()
    m.ARM.unlink(missing_ok=True)
    w, _ = start(r, "r1", "restart the gateway")
    text = ASK
    stream_in_fours(w, text)
    check(
        queued(r) == ["I will restart the gateway now."], f"tail not held: {queued(r)}"
    )
    done(r, w, text)
    q = r.yesno
    check(q is not None and q["kind"] == "confirm", f"no question: {r.questions}")
    check(
        queued(r) == ["I will restart the gateway now.", "Yes or no?"], f"{queued(r)}"
    )
    check(
        r.voice._q[0][2] is None and r.voice._q[1][2] is q,
        "question not on the last item",
    )
    check(not m.ARM.exists() and q["spoken_at"] is None, "armed before it was spoken")
    say_all(r)
    check(m.ARM.exists() and q["spoken_at"] is not None, "the mic was not armed")
    # a reply that is only the question
    r = new_relay()
    w, _ = start(r, "r1")
    done(r, w, "Delete the file? Yes or no?")
    check(
        r.yesno is not None and queued(r) == ["Delete the file? Yes or no?"],
        f"{queued(r)}",
    )


def test_the_question_tail_is_held_for_the_end():
    # a line break after the question must not let "Yes or no?" out early either
    r = new_relay()
    w, _ = start(r, "r1", "restart it")
    delta(w, "I will restart the gateway now.\nYes or no?\n")
    check(
        queued(r) == ["I will restart the gateway now."], f"tail out early: {queued(r)}"
    )
    done(r, w, "I will restart the gateway now.\nYes or no?")
    check(
        queued(r)[-1] == "Yes or no?" and r.voice._q[-1][2] is r.yesno, f"{queued(r)}"
    )
    # the question shares its sentence with the request: the whole piece waits for the end
    r = new_relay()
    w, _ = start(r, "r1", "restart it")
    delta(w, "I will restart the gateway, Yes or no?\n")
    check(
        queued(r) == [], f"a piece ending in the question went out early: {queued(r)}"
    )
    done(r, w, "I will restart the gateway, Yes or no?")
    check(
        r.voice._q[-1][2] is r.yesno and r.yesno is not None,
        "the question is not on it",
    )


def test_a_second_question_waits_and_loses_its_tail():
    r = new_relay()
    other = m.new_question("approval", "r9", "s9", "Approve it.")
    r.add_question(other)
    other["spoken_at"] = time.time()
    w, _ = start(r, "r1", "restart it")
    stream_in_fours(w, ASK)
    done(r, w, ASK)
    check(len(r.questions) == 2 and not r.questions[1]["announced"], "not queued")
    check(queued(r) == ["I will restart the gateway now."], f"asked early: {queued(r)}")


def test_test_runs_are_silent():
    r = new_relay()
    w, _ = start(r, "rt", test=True)
    check(w.stream is None, "a test run got a stream")
    delta(w, "This must not be spoken at all. ")
    tool(w)
    done(r, w, "This must not be spoken at all.")
    check(queued(r) == [] and posts(r) == [], "a test run spoke or posted")
    w.idle()
    check(queued(r) == [], "a test run's timers spoke")


def test_a_test_reply_is_logged_with_its_session_id():
    r = new_relay()
    w, _ = start(r, "rt", test=True)
    r.test_ids[w.rid] = "1700000000123"
    del LOGS[:]
    done(r, w, "Nine o'clock.")
    check(
        "test reply: [1700000000123] Nine o'clock." in LOGS,
        f"the test reply carries no session id: {LOGS}",
    )
    w, _ = start(r, "rt2", test=True)
    done(r, w, "No id.")
    check("test reply: No id." in LOGS, f"a test run with no id changed: {LOGS}")


def test_the_deadline_notice_is_said_once_and_a_late_reply_is_posted():
    check(m.RUN_DEADLINE_S == 40 and m.LATE_SPEAK_S == 120, "the deadlines changed")
    r = new_relay()
    w, _ = start(r, "r1")
    w.idle()
    check(queued(r) == [], "the notice was said at once")
    w.started = time.time() - 39
    w.idle()
    check(queued(r) == [], "the notice came before 40 s")
    w.started = time.time() - 41
    w.idle()
    w.idle()
    check(queued(r) == [m.SLOW_NOTICE], f"want the notice once, got {queued(r)}")
    check(r.voice._q[0][0] == 0, "the notice should be said now (seq 0)")
    # text has begun: no notice
    r = new_relay()
    w, _ = start(r, "r1")
    delta(w, "Hm")
    w.started = time.time() - 41
    w.idle()
    check(queued(r) == [], f"a run that has text got the notice: {queued(r)}")
    # a reply that comes within LATE_SPEAK_S is spoken, and posted
    r = new_relay()
    w, _ = start(r, "r1", age=119)
    done(r, w, "The weather is clear.")
    check(queued(r) == ["The weather is clear."], f"{queued(r)}")
    check(len(posts(r)) == 2, "not posted")
    # one that comes later is only posted
    r = new_relay()
    w, _ = start(r, "r1", age=121)
    done(r, w, "The weather is clear.")
    check(queued(r) == [], f"a late reply was spoken: {queued(r)}")
    got = posts(r)
    check(
        [x[0] for x in got]
        == ["You: what is the weather", "Iris: The weather is clear."],
        f"a late reply was not posted: {got}",
    )
    check(len(r.history) == 1, "a late reply is still part of the conversation")
    # streamed text that starts after LATE_SPEAK_S is not spoken either
    r = new_relay()
    w, _ = start(r, "r1", age=121)
    delta(w, "The weather is clear today. And warm. ")
    done(r, w, "The weather is clear today. And warm.")
    check(queued(r) == [], f"late streamed text was spoken: {queued(r)}")
    # a late question is posted and not asked: nobody heard it
    r = new_relay()
    w, _ = start(r, "r1", age=121)
    done(r, w, "Delete the file? Yes or no?")
    check(r.questions == [] and queued(r) == [], "a late question was asked")
    check(
        m.iris_intents.match(m.SLOW_NOTICE, "wake") is None
        and m.iris_intents.match(m.REST_NOTICE, "wake") is None
        and m.iris_intents.heard_command(m.SLOW_NOTICE) is None,
        "her own notice would trigger an intent",
    )
    check(chr(0x2014) not in m.SLOW_NOTICE + m.REST_NOTICE, "an em dash in the notices")


@contextlib.contextmanager
def wait_clips_on():
    """IRIS_WAIT_CLIPS=1 while in use (the clips said while a run works are off by default);
    also a decorator."""
    saved = os.environ.get("IRIS_WAIT_CLIPS")
    os.environ["IRIS_WAIT_CLIPS"] = "1"
    try:
        yield
    finally:
        restore_env("IRIS_WAIT_CLIPS", saved)


def restore_env(name, saved):
    """Put an environment variable back as it was (unset when it was unset)."""
    if saved is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = saved


def test_by_default_she_says_nothing_while_a_run_works():
    """No "Checking now." after WORKING_AFTER_S and no per-tool clip for a slow tool: with
    IRIS_WAIT_CLIPS unset she is silent until the reply."""
    with ProgressClips("mail", on=False) as clips:
        os.environ.pop("IRIS_WAIT_CLIPS", None)
        r = clips.relay()
        w, _ = start(r, "r1")
        tool_event(w, "gmail_search", "unread")
        w.started = time.time() - m.WORKING_AFTER_S - 1
        w.idle()
        time.sleep(m.PROGRESS_AFTER_S + 0.3)
        check(
            clips.progress == [] and clips.working == [],
            f"{clips.progress} {clips.working}",
        )
        check(not w.said_working, "a clip was marked as said")


@wait_clips_on()
def test_the_working_clip_comes_at_three_and_a_half_seconds():
    check(m.WORKING_AFTER_S == 3.5, f"{m.WORKING_AFTER_S}")
    r = new_relay()
    clips = []
    r.voice.play_working = lambda: clips.append(1)
    w, _ = start(r, "r1")
    w.started = time.time() - 3
    w.idle()
    check(clips == [], "the clip came before 3.5 s")
    w.started = time.time() - 4
    w.idle()
    w.idle()
    time.sleep(0.2)
    check(clips == [1], f"want the clip once, got {clips}")
    # she is already talking: no clip over her
    r = new_relay()
    r.voice.play_working = lambda: clips.append(2)
    w, _ = start(r, "r1")
    delta(w, "Here is the first sentence. ")
    w.started = time.time() - 4
    w.idle()
    time.sleep(0.2)
    check(2 not in clips, "the clip played over a reply")
    # the timers run on every event, not only when the stream is quiet
    r = new_relay()
    r.voice.play_working = lambda: clips.append(3)
    w, _ = start(r, "r1")
    w.started = time.time() - 4
    w.events.put({"event": "reasoning.delta", "delta": "thinking"})
    w.events.put({"event": "run.completed"})
    m.api = lambda method, path, body=None, timeout=30: {
        "status": "completed",
        "output": "ok",
    }
    try:
        w.wait_for_reply()
    finally:
        m.api = REAL_API
    time.sleep(0.2)
    check(3 in clips, "a busy event stream hid the working clip")


def tool_event(w, tool, preview="", **extra):
    """Hermes's tool.started event as the /v1/runs event stream sends it
    (api_server_runs.py, _FIXED_EVENT_FIELDS): "tool" is the tool's name, with a "preview"
    and the "tool_call_id"; there is no tool_name and no args."""
    w.handle(
        {
            "event": "tool.started",
            "run_id": w.rid,
            "tool": tool,
            "preview": preview,
            "tool_call_id": "call_9f3a",
            **extra,
        }
    )


class ProgressClips:
    """While in use: DATA is a temporary directory holding progress/<kind>.wav for each
    kind given, a relay's play_progress and play_working only record that they ran, and
    IRIS_WAIT_CLIPS is "1" (the clips are off by default) unless on=False."""

    def __init__(self, *kinds, on=True):
        self.kinds = kinds
        self.on = on
        self.progress, self.working = [], []

    # A tool's clip waits PROGRESS_AFTER_S (1 s) after the tool started. The relay reads the
    # constant when the tool starts, so the tests that wait for the clip, or wait past the
    # time it would come, run with this shorter one; test_a_tool_that_finishes_at_once_plays_no_clip
    # checks the real value.
    QUICK_PROGRESS_AFTER_S = 0.3

    def __enter__(self):
        self.saved = m.DATA
        self.saved_after = m.PROGRESS_AFTER_S
        m.PROGRESS_AFTER_S = self.QUICK_PROGRESS_AFTER_S
        self.saved_env = os.environ.get("IRIS_WAIT_CLIPS")
        os.environ["IRIS_WAIT_CLIPS"] = "1" if self.on else "0"
        m.DATA = pathlib.Path(tempfile.mkdtemp(prefix="iris-progress-test-"))
        (m.DATA / "progress").mkdir()
        for kind in self.kinds:
            (m.DATA / "progress" / f"{kind}.wav").write_bytes(b"RIFF")
        return self

    def __exit__(self, *exc):
        m.DATA = self.saved
        m.PROGRESS_AFTER_S = self.saved_after
        restore_env("IRIS_WAIT_CLIPS", self.saved_env)

    def relay(self):
        r = new_relay()
        r.voice.play_progress = self.progress.append
        r.voice.play_working = lambda: self.working.append(1)
        return r


def test_progress_kind_of_a_tool_call():
    want = {
        ("web_search", ""): "web",
        ("web_extract", "https://example.org"): "web",
        ("mcp_perplexity_ask", ""): "web",
        ("search", "latest news about Pune"): "web",
        ("gmail_search", "unread"): "mail",
        ("send_email", ""): "mail",
        ("calendar_list", ""): "calendar",
        ("search", "next event"): "calendar",
        ("cronjob", "create"): "schedule",
        ("remind", ""): "schedule",
        ("spotify_playback", "play"): "music",
        ("set_volume", ""): "music",
        ("read_file", "/etc/hosts"): "files",
        ("patch", ""): "files",
        ("memory", "read"): "memory",
        ("session_search", ""): "memory",
        ("homeassistant_call_service", ""): "home",
        ("hass", "turn on the light"): "home",
        ("terminal", "uptime"): "terminal",
        ("execute_code", ""): "terminal",
        ("WEB_SEARCH", ""): "web",  # case does not matter
        (
            "terminal",
            "himalaya list inbox",
        ): "mail",  # the preview counts, first match wins
        ("send_mail_file", ""): "mail",  # mail comes before files in the table
    }
    for (name, preview), kind in want.items():
        check(m.progress_kind(name, preview) == kind, f"{name} {preview}: {kind}")
    # a tool that only looks another tool up has no kind yet, whatever the preview says
    for name in ("tool_search", "tool_describe", "skill_view", "Tool_Search"):
        check(m.progress_kind(name, "gmail inbox") is None, f"{name} got a kind")
    # unknown, or not a string: no kind, and no crash
    for name, preview in (
        ("frobnicate", ""),
        ("", ""),
        (None, None),
        (5, "web"),
        ({}, []),
    ):
        check(m.progress_kind(name, preview) is None, f"{name!r}: {preview!r}")
    check(m.progress_kind("web_search", None) == "web", "a missing preview")
    check(
        m.progress_kind("web_search", {"q": 1}) == "web", "a preview that is no string"
    )
    check(m.progress_kind("web_search") == "web", "no preview argument")


def test_a_tool_that_finishes_at_once_plays_no_clip():
    """The clip waits PROGRESS_AFTER_S: a tool that completes sooner (the date, a quick
    command) plays nothing, and a later slow tool of the run still gets its clip. A
    completion of some other tool leaves the waiting clip alone."""
    check(m.PROGRESS_AFTER_S == 1.0, f"{m.PROGRESS_AFTER_S}")
    with ProgressClips("terminal", "mail") as clips:
        r = clips.relay()
        w, _ = start(r, "r1")
        del LOGS[:]
        tool_event(w, "terminal", "date")
        w.handle({"event": "tool.completed", "run_id": "r1", "tool": "terminal"})
        time.sleep(m.PROGRESS_AFTER_S + 0.3)
        check(clips.progress == [] and not w.said_working, f"{clips.progress}")
        check(not any(x.startswith("progress") for x in LOGS), f"{LOGS}")
        started = time.monotonic()
        tool_event(w, "gmail_search", "unread")
        w.handle({"event": "tool.completed", "run_id": "r1", "tool": "terminal"})
        check(wait_for(lambda: clips.progress == ["mail"]), f"{clips.progress}")
        check(
            time.monotonic() - started >= m.PROGRESS_AFTER_S, "played before the wait"
        )
        check(w.said_working, "the generic clip was not marked as said")


def test_the_first_known_tool_plays_its_kind_clip_and_the_generic_one_stays_quiet():
    with ProgressClips("mail", "web") as clips:
        r = clips.relay()
        w, _ = start(r, "r1")
        del LOGS[:]
        tool_event(w, "tool_search", "gmail")  # no kind yet: wait for the real tool
        tool_event(w, "frobnicate")  # not a known kind either
        time.sleep(0.1)
        check(clips.progress == [] and not w.said_working, f"{clips.progress}")
        tool_event(w, "gmail_search", "unread from Barker")
        check(wait_for(lambda: clips.progress == ["mail"]), f"{clips.progress}")
        check(w.said_working, "the generic clip was not marked as said")
        tool_event(w, "web_search", "weather")  # once per run
        time.sleep(0.2)
        check(
            clips.progress == ["mail"], f"a second clip for the run: {clips.progress}"
        )
        w.started = time.time() - 4
        w.idle()
        time.sleep(0.2)
        check(clips.working == [], "the generic clip played after the kind clip")
        logged = [x for x in LOGS if x.startswith("progress")]
        check(logged == ["progress mail"], f"{logged}")
        check(
            not any("Barker" in x or "call_9f3a" in x for x in LOGS),
            f"the preview or the call id were logged: {LOGS}",
        )


def test_the_tool_started_event_exactly_as_the_run_stream_sends_it_plays_the_clip():
    """The live path: an SSE line from /v1/runs/<id>/events -> parse_sse -> the watcher. The
    line is the shape api_server_runs.py builds for tool.started (tool, preview,
    tool_call_id, with the event's run_id, timestamp and seq); it has no tool_name."""
    line = (
        b'data: {"event": "tool.started", "run_id": "r1", "timestamp": 1760000000.25, '
        b'"seq": 4, "tool": "gmail_search", "preview": "unread from Barker", '
        b'"tool_call_id": "call_9f3a"}\n'
    )
    event = m.parse_sse(line)
    check(event is not m.NO_EVENT and "tool_name" not in event, f"{event}")
    with ProgressClips("mail") as clips:
        r = clips.relay()
        w, _ = start(r, "r1")
        w.handle(event)
        check(wait_for(lambda: clips.progress == ["mail"]), f"{clips.progress}")
        check(w.said_working, "the generic clip was not marked as said")
        # the same call under the other field name still counts (an older or other server)
        r = clips.relay()
        w, _ = start(r, "r1")
        w.handle({"event": "tool.started", "run_id": "r1", "tool_name": "gmail_search"})
        check(wait_for(lambda: clips.progress == ["mail", "mail"]), f"{clips.progress}")
        # neither field: no kind, no crash
        r = clips.relay()
        w, _ = start(r, "r1")
        w.handle({"event": "tool.started", "run_id": "r1"})
        w.handle({"event": "tool.started", "run_id": "r1", "tool": None, "preview": 5})
        time.sleep(0.1)
        check(
            clips.progress == ["mail", "mail"] and not w.said_working,
            f"{clips.progress}",
        )


def test_no_kind_clip_once_the_reply_has_started_or_without_a_clip():
    with ProgressClips("mail") as clips:
        # a reply is already being spoken: no clip over her
        r = clips.relay()
        w, _ = start(r, "r1")
        delta(w, "Here is the first sentence. ")
        check(w.stream.handed == 1, "the first sentence was not handed over")
        tool_event(w, "gmail_search")
        time.sleep(0.2)
        check(clips.progress == [] and not w.said_working, f"{clips.progress}")
        # the generic clip already played for this run
        r = clips.relay()
        w, _ = start(r, "r1")
        w.started = time.time() - 4
        w.idle()
        time.sleep(0.2)
        check(clips.working == [1], f"{clips.working}")
        tool_event(w, "gmail_search")
        time.sleep(0.2)
        check(clips.progress == [], "a kind clip after the generic one")
        # the text before the tool is spoken first (it is a boundary): then no clip either
        r = clips.relay()
        w, _ = start(r, "r1")
        delta(w, "Let me check your mail for you.")
        tool_event(w, "gmail_search")
        time.sleep(0.2)
        check(queued(r) == ["Let me check your mail for you."], f"{queued(r)}")
        check(clips.progress == [], "a clip over a sentence that was just handed over")
        # a kind with no rendered clip plays nothing, and the generic clip stays the fallback
        r = clips.relay()
        w, _ = start(r, "r1")
        del LOGS[:]
        tool_event(w, "homeassistant_call_service")
        time.sleep(0.2)
        check(clips.progress == [] and not w.said_working, f"{clips.progress}")
        check(not any(x.startswith("progress") for x in LOGS), f"{LOGS}")
        w.started = time.time() - 4
        w.idle()
        time.sleep(0.2)
        check(
            clips.working == [1, 1], f"the fallback clip did not play: {clips.working}"
        )
        # a test run has no stream and plays nothing
        r = clips.relay()
        w, _ = start(r, "r1", test=True)
        tool_event(w, "gmail_search")
        time.sleep(0.2)
        check(clips.progress == [], "a test run played a clip")


class PlayedClips:
    """While in use: play_clip only records the file it was asked to play."""

    def __enter__(self):
        self.saved, self.played = m.play_clip, []
        m.play_clip = self.played.append
        return self.played

    def __exit__(self, *exc):
        m.play_clip = self.saved


def test_the_progress_clip_is_played_from_the_progress_directory():
    with ProgressClips("mail"), PlayedClips() as played:
        v = m.Voice(list)
        check(
            v.progress_clip("mail") == m.DATA / "progress" / "mail.wav"
            and v.progress_clip("web") is None
            and v.progress_clip("../mail") is None
            and v.progress_clip("Mail") is None,
            "progress_clip",
        )
        (m.DATA / "secret.wav").write_bytes(b"RIFF")  # outside progress/
        check(v.progress_clip("../secret") is None, "a path was taken for a kind")
        v.play_progress("web")  # no clip: nothing plays
        check(played == [], f"{played}")
        v.play_progress("mail")
        check(played == [m.DATA / "progress" / "mail.wav"], f"{played}")
        v._speech.acquire()  # she is talking: the clip is skipped, not queued
        try:
            v.play_progress("mail")
        finally:
            v._speech.release()
        check(len(played) == 1, f"a clip over her speech: {played}")
        v.play_progress("mail")
        check(len(played) == 2 and not v._speech.locked(), "the lock was kept")


BARE_TEXT = "All the songs for me."  # what Parakeet made of "Stop the songs for me"


def test_a_bare_wake_that_hermes_ignores_is_answered_not_dropped():
    check(m.NOT_CAUGHT == "Sorry, I didn't catch that.", f"{m.NOT_CAUGHT}")
    check(not m.NOT_CAUGHT.lower().startswith("friday"), "starts with Friday")
    # [IGNORE] for a request that followed a bare wake: she says so once, the room gets it
    for pieces in ([], ["[IGN", "ORE]"], ["[IGNORE]"]):
        r = new_relay()
        w, wav = start(r, "r1", BARE_TEXT, bare=True)
        del LOGS[:]
        for piece in pieces:
            delta(w, piece)
            check(queued(r) == [], f"{pieces}: spoke a piece of [IGNORE]: {queued(r)}")
        done(r, w, "[IGNORE]")
        check(queued(r) == [m.NOT_CAUGHT], f"{pieces}: {queued(r)}")
        check(r.voice._q[0][0] == w.seq, f"seq {r.voice._q[0][0]} is not the run's")
        check(
            posts(r)
            == [(f"You: {BARE_TEXT}", str(wav)), (f"Iris: {m.NOT_CAUGHT}", None)],
            f"{pieces}: the room did not get his words and her line",
        )
        check(wav.exists(), f"{pieces}: the posted recording was deleted")
        check(r.history == [] and r.runs == {} and r.questions == [], f"{pieces}: kept")
        check(
            "ignored after a bare wake: said not caught" in LOGS
            and "ignored as background audio" not in LOGS,
            f"{LOGS}",
        )
        check(not any(BARE_TEXT in x for x in LOGS), f"his words were logged: {LOGS}")
        check(say_all(r) == [m.NOT_CAUGHT], "she did not say it once")


@wait_clips_on()
def test_a_request_she_said_she_was_on_is_answered_when_hermes_ignores_it():
    # "What is the six seven between one and": the "on it" clip played at WORKING_AFTER_S,
    # then Hermes answered [IGNORE]; silence after "Checking now." left him waiting
    text = "What is the six seven between one and"
    r = new_relay()
    w, wav = start(r, "r1", text)
    played = []
    r.voice.play_working = lambda: played.append("working")
    w.started -= m.WORKING_AFTER_S + 1
    w.idle()  # the timer plays the clip in a thread and marks it said
    check(wait_for(lambda: played == ["working"]), f"{played}")
    check(w.said_working, "the clip was not marked as said")
    del LOGS[:]
    done(r, w, "[IGNORE]")
    check(queued(r) == [m.NOT_CAUGHT], f"{queued(r)}")
    check(r.voice._q[0][0] == w.seq, f"seq {r.voice._q[0][0]} is not the run's")
    check(
        posts(r) == [(f"You: {text}", str(wav)), (f"Iris: {m.NOT_CAUGHT}", None)],
        f"the room did not get his words and her line: {posts(r)}",
    )
    check(wav.exists(), "the posted recording was deleted")
    check(r.history == [] and r.runs == {} and r.questions == [], "kept")
    check(
        "ignored after a clip: said not caught" in LOGS
        and "ignored as background audio" not in LOGS,
        f"{LOGS}",
    )
    check(not any(text in x for x in LOGS), f"his words were logged: {LOGS}")
    check(say_all(r) == [m.NOT_CAUGHT], "she did not say it once")


def test_a_progress_clip_counts_as_having_spoken_when_hermes_ignores_the_run():
    with ProgressClips("mail") as clips:
        r = clips.relay()
        w, _ = start(r, "r1", "the six seven between one and")
        tool_event(w, "gmail_search", "unread")
        check(wait_for(lambda: clips.progress == ["mail"]), f"{clips.progress}")
        del LOGS[:]
        done(r, w, "[IGNORE]")
        check(queued(r) == [m.NOT_CAUGHT], f"{queued(r)}")
        check([x[0] for x in posts(r)][-1] == f"Iris: {m.NOT_CAUGHT}", f"{posts(r)}")
        check("ignored after a clip: said not caught" in LOGS, f"{LOGS}")
        # too late to matter: posted, not spoken, like after a bare wake
        r = clips.relay()
        w, _ = start(r, "r2", "the six seven", age=m.LATE_SPEAK_S + 1)
        w.said_working = True
        del LOGS[:]
        done(r, w, "[IGNORE]")
        check(queued(r) == [], f"a late 'not caught' was spoken: {queued(r)}")
        check("ignored after a clip: too late to say so" in LOGS, f"{LOGS}")


def test_the_late_limit_is_set_by_the_env_and_the_default_is_120_seconds():
    check(m.LATE_SPEAK_S == 120 and m.late_speak_s() == 120, "the default changed")
    for junk in ("junk", "0", "-5", "nan", ""):
        os.environ["IRIS_LATE_SPEAK_S"] = junk
        try:
            check(m.late_speak_s() == 120, f"{junk!r} gets the default")
        finally:
            del os.environ["IRIS_LATE_SPEAK_S"]
    r = new_relay()
    w, _ = start(r, "r1", age=10)
    check(
        not w.stream.late(), "a reply 10 s after the request is late under the default"
    )
    os.environ["IRIS_LATE_SPEAK_S"] = "3"
    try:
        check(w.stream.late(), "a reply 10 s after the request is not late at 3 s")
    finally:
        del os.environ["IRIS_LATE_SPEAK_S"]


def test_an_ignored_request_she_said_nothing_for_stays_silent():
    # the same reply for a request with no bare wake and no clip: as before, silence
    r = new_relay()
    w, wav = start(r, "r1", BARE_TEXT)
    del LOGS[:]
    done(r, w, "[IGNORE]")
    check(
        queued(r) == [] and posts(r) == [], "an ordinary ignored request was answered"
    )
    check(not wav.exists(), "an ordinary ignored request kept its recording")
    check("ignored as background audio" in LOGS, f"{LOGS}")
    # a bare request answered normally is spoken and posted as always
    r = new_relay()
    w, _ = start(r, "r1", BARE_TEXT, bare=True)
    done(r, w, "Okay, I stopped the music.")
    check(queued(r) == ["Okay, I stopped the music."], f"{queued(r)}")
    got = [x[0] for x in posts(r)]
    check(got == [f"You: {BARE_TEXT}", "Iris: Okay, I stopped the music."], f"{got}")
    check(len(r.history) == 1, "a normal reply was not remembered")
    # a test run stays silent, bare or not
    r = new_relay()
    w, _ = start(r, "r1", BARE_TEXT, test=True, bare=True)
    done(r, w, "[IGNORE]")
    check(queued(r) == [] and posts(r) == [], f"a test run spoke: {queued(r)}")
    r = new_relay()  # even when its run was registered like a real one's
    req = m.Utterance(BARE_TEXT, "wake", None, None, time.time(), True)
    seq = r.register_run("r1", "s1", req, True)
    r.finish_run("r1", "s1", "[IGNORE]", True, seq)
    check(
        queued(r) == [] and posts(r) == [], f"a registered test run spoke: {queued(r)}"
    )
    # an answer to her own question is no fresh request
    r = new_relay()
    req = m.Utterance("Yes.", "wake", None, None, time.time(), True)
    seq = r.register_run("r1", "s1", req, False)
    w = m.RunWatcher(r, "r1", "s1", False, seq)
    done(r, w, "[IGNORE]")
    check(queued(r) == [] and posts(r) == [], "an answer to her question was answered")


def test_a_late_or_queued_not_caught_waits_its_turn_or_is_only_posted():
    # too late to matter: the room gets it, nobody is spoken to
    r = new_relay()
    w, _ = start(r, "r1", BARE_TEXT, age=m.LATE_SPEAK_S + 1, bare=True)
    del LOGS[:]
    done(r, w, "[IGNORE]")
    check(queued(r) == [], f"a late 'not caught' was spoken: {queued(r)}")
    check([x[0] for x in posts(r)][-1] == f"Iris: {m.NOT_CAUGHT}", "not posted")
    check("ignored after a bare wake: too late to say so" in LOGS, f"{LOGS}")
    # she is not talking over herself: it waits its turn behind an earlier request
    r = new_relay()
    first, _ = start(r, "r1", "first")
    second, _ = start(r, "r2", BARE_TEXT, bare=True)
    done(r, second, "[IGNORE]")
    check(r.voice._next_item() is None, "'not caught' was spoken ahead of request 1")
    delta(first, "The first request answers. ")
    check(r.voice._next_item()[1] == "The first request answers.", "order")


def test_history_only_grows_at_its_end_until_it_is_cut_back():
    r = new_relay()
    seen = []
    sizes = []
    for i in range(25):
        r.add_exchange(f"q{i}", f"a{i}")
        seen.append(r.recent_history())
        sizes.append(len(seen[-1]))
    check(max(sizes) <= m.HISTORY_MAX, f"history grew past the cap: {sizes}")
    for before, after in itertools.pairwise(seen):
        if len(after) > len(before):
            check(after[: len(before)] == before, "history changed before its end")
    cut = next((i for i in range(1, len(sizes)) if sizes[i] < sizes[i - 1]), None)
    check(cut is not None, f"history was never cut back: {sizes}")
    check(
        sizes[cut - 1] == m.HISTORY_MAX and sizes[cut] == m.HISTORY_KEEP,
        f"cut at the wrong time: {sizes}",
    )
    check(
        [x["content"] for x in seen[cut]]
        == [
            "q7",
            "a7",
            "q8",
            "a8",
            "q9",
            "a9",
            "q10",
            "a10",
            "q11",
            "a11",
            "q12",
            "a12",
        ],
        f"the newest pairs were not kept: {[x['content'] for x in seen[cut]]}",
    )
    check(all(h[0]["role"] == "user" for h in seen), "a pair was cut in half")
    # the next requests start from the same prefix
    a = r.request_body("one", None, False)["conversation_history"]
    r.add_exchange("one", "reply")
    b = r.request_body("two", None, False)["conversation_history"]
    check(b[: len(a)] == a and len(b) == len(a) + 2, "the next run's prefix changed")
    # exchanges older than the TTL still drop out, and the exclusions hold
    r = new_relay()
    r.add_exchange("old", "old reply")
    r.history[0] = (time.time() - m.HISTORY_TTL_S - 5, "old", "old reply")
    check(r.recent_history() == [], "an old pair was sent")
    r.register_run("r1", "s1", m.Utterance("heard", "wake"), True)
    r.finish_run("r1", "s1", "[IGNORE]", False, 1)
    check(len(r.history) == 1 and r.history[0][1] == "old", "[IGNORE] was remembered")


def test_the_resident_synthesiser_is_used_when_it_is_there():
    v = m.Voice(list)
    with TtsServer("ok") as server, Audio():
        wav, took = v.synthesize("Hello from the socket.")
        check(SPAWNED == [], f"spawned a process with the socket up: {SPAWNED}")
        check(
            wav and wav.startswith("/") and wav.endswith(".wav"),
            f"synthesize gave {wav!r}",
        )
        req = server.requests[0]
        check(
            sorted(req) == ["out", "text"] and req["text"] == "Hello from the socket.",
            f"request {req}",
        )
        check(req["out"] == wav and os.path.isabs(req["out"]), f"out path {req['out']}")
        # a whole reply goes through it, with nothing spawned
        v.say("Another sentence to say.")
        v._speak_next()
        check(SPAWNED == [], f"spawned: {SPAWNED}")
        played = [e[1] for e in EVENTS if e[0] == "play"]
        check(played == ["Another sentence to say."], f"{EVENTS}")
    check(took >= 0, "no time reported")
    pathlib.Path(wav).unlink(missing_ok=True)
    with TtsServer("ok") as server, Audio():  # a Path for the output works too
        out = pathlib.Path(tempfile.mkdtemp()) / "path.wav"
        check(m.tts_via_socket("A path object.", out), "a Path output was not sent")
        check(server.requests[-1]["out"] == str(out), f"{server.requests[-1]}")


def test_the_binary_is_spawned_when_the_socket_is_missing():
    v = m.Voice(list)
    with Audio():
        wav, _ = v.synthesize("No socket here.")
        check(SPAWNED == ["No socket here."], f"missing socket: {SPAWNED}")
        check(wav is not None, "no audio from the fallback")
    # a stale socket file nobody listens on
    stale = TMP / "stale.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead:
        dead.bind(str(stale))
    os.environ["IRIS_TTS_SOCKET"] = str(stale)
    with Audio():
        v.synthesize("Stale socket.")
        check(SPAWNED == ["Stale socket."], f"stale socket: {SPAWNED}")
    os.environ["IRIS_TTS_SOCKET"] = NO_SOCKET
    # a spawn that fails gives no audio
    with Audio():
        subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 1)
        check(v.synthesize("Broken.")[0] is None, "a failed synthesis gave a file")


def spawned_after_socket_failure(mode):
    """Synthesise with a socket that fails as `mode`; returns (spawned texts, requests)."""
    with TtsServer(mode) as server, Audio():
        m.Voice(list).synthesize(f"Socket {mode}.")
        return list(SPAWNED), len(server.requests)


def test_the_binary_is_spawned_when_the_socket_fails():
    saved = m.TTS_SOCKET_TIMEOUT_S
    m.TTS_SOCKET_TIMEOUT_S = 0.3
    for mode in ("error", "close", "hang"):
        spawned, tried = spawned_after_socket_failure(mode)
        check(spawned == [f"Socket {mode}."], f"{mode}: {spawned}")
        check(tried == 1, f"{mode}: the socket was never tried")
    m.TTS_SOCKET_TIMEOUT_S = saved


def test_default_paths():
    names = ("IRIS_TTS_SOCKET", "XDG_RUNTIME_DIR")
    saved = {k: os.environ.pop(k, None) for k in names}
    os.environ["XDG_RUNTIME_DIR"] = "/run/user/4242"
    check(m.tts_socket_path() == "/run/user/4242/iris-tts.sock", m.tts_socket_path())
    del os.environ["XDG_RUNTIME_DIR"]
    fallback = f"/run/user/{os.getuid()}/iris-tts.sock"
    check(m.tts_socket_path() == fallback, m.tts_socket_path())
    os.environ["IRIS_TTS_SOCKET"] = "/tmp/elsewhere.sock"
    check(m.tts_socket_path() == "/tmp/elsewhere.sock", "env not honoured")
    for key in names:
        os.environ.pop(key, None)
    os.environ.update({k: v for k, v in saved.items() if v is not None})
    os.environ["IRIS_TTS_SOCKET"] = NO_SOCKET
    home = m.HOME
    m.HOME = TMP / "home"
    (m.HOME / ".local/bin").mkdir(parents=True)
    old = str(m.HOME / "Developer/feasibility/target/release/iris-spike-tts")
    check(m.default_tts_bin() == old, f"without iris-tts: {m.default_tts_bin()}")
    (m.HOME / ".local/bin/iris-tts").write_bytes(b"")
    new = str(m.HOME / ".local/bin/iris-tts")
    check(m.default_tts_bin() == new, f"with iris-tts: {m.default_tts_bin()}")
    m.HOME = home


def test_the_next_sentence_is_made_while_the_last_one_plays():
    r = new_relay()
    one, two, three = (
        "Sentence one is here.",
        "Sentence two is here.",
        "Sentence three.",
    )
    with Audio(play_s=0.6, synth_s=0.15):
        r.voice.start()
        for text in (one, two, three):
            r.voice.say(text, 1)
        wait_for(lambda: sum(1 for e in EVENTS if e[0] == "end") == 3)
        events = list(EVENTS)

    def when(kind, text):
        return next(t for k, x, t in events if k == kind and x == text)

    played = [x for k, x, _ in events if k == "play"]
    check(played == [one, two, three], f"{played}")
    check(when("synth", two) < when("end", one), "2 was not made while 1 played")
    check(when("synth", three) < when("end", two), "3 was not made while 2 played")
    check(when("play", two) >= when("end", one), "two sentences overlapped")
    gap = when("play", two) - when("end", one)
    check(gap < 0.3, f"gap between sentences too long: {gap:.2f} s")


def test_talking_over_a_reply_stops_the_rest_of_it():
    r = new_relay()
    w, _ = start(r, "r1")
    first = "The first sentence is long."
    with Audio(play_s=3.0):
        r.voice.start()
        delta(w, first + " The second sentence. The third one. ")
        wait_for(lambda: any(e[0] == "play" for e in EVENTS))
        m.BARGE.touch()  # he talks over her
        check(wait_for(lambda: w.stream.cut), "the barge-in did not end the reply")
        time.sleep(0.4)
        delta(w, "More text arrives later. And more of it. ")
        done(r, w, first + " The second sentence. The third one.")
        time.sleep(0.6)
        plays = [x for k, x, _ in EVENTS if k == "play"]
    check(plays == [first], f"after the barge-in: {plays}")
    check(r.voice._q == [], f"left in the queue: {queued(r)}")
    check("barge-in: stopped speaking" in LOGS, "the barge-in was not logged")
    # the question of a cut reply is still put
    r = new_relay()
    w, _ = start(r, "r1")
    delta(w, "I will restart it now. ")
    w.stream.barged()
    done(r, w, "I will restart it now. Yes or no?")
    check(r.yesno is not None and r.voice._q[-1][2] is r.yesno, "question lost")
    check(r.voice._q[-1][1] == "", f"a cut reply was spoken on: {queued(r)}")
    m.ARM.unlink(missing_ok=True)
    say_all(r)
    check(
        m.ARM.exists() and r.yesno["spoken_at"], "the cut reply's question did not arm"
    )


def test_a_spoken_reply_opens_the_follow_window():
    """Once the last piece of a reply has been spoken the relay touches .follow, so
    iris-listen takes his follow-up without the wake word; not before the end."""
    # streamed in pieces and spoken before the run ends: the file appears when it ends
    r = new_relay()
    m.FOLLOW.unlink(missing_ok=True)
    w, _ = start(r, "r1")
    delta(w, "One sentence here. Another one here. ")
    check(len(queued(r)) == 2, f"pieces handed over: {queued(r)}")
    say_all(r)
    check(not m.FOLLOW.exists(), "the follow window opened before the reply ended")
    done(r, w, "One sentence here. Another one here.")
    check(
        m.FOLLOW.exists(), "a reply spoken before its run ended did not open the window"
    )
    # the run ends first and the rest is spoken later: the file appears after that
    r = new_relay()
    m.FOLLOW.unlink(missing_ok=True)
    w, _ = start(r, "r1")
    delta(w, "One sentence here. ")
    say_all(r)
    done(r, w, "One sentence here. And the end of it.")
    check(not m.FOLLOW.exists(), "opened before the last piece was spoken")
    say_all(r)
    check(
        m.FOLLOW.exists(),
        "a reply whose end came after the run did not open the window",
    )
    # the not-caught line after a bare wake opens it: he can just say it again
    r = new_relay()
    m.FOLLOW.unlink(missing_ok=True)
    w, _ = start(r, "r1", bare=True)
    done(r, w, "[IGNORE]")
    check(queued(r) == [m.NOT_CAUGHT], f"queued: {queued(r)}")
    say_all(r)
    check(m.FOLLOW.exists(), "the not-caught line did not open the window")


def test_no_follow_window_after_a_cut_late_or_asking_reply_or_a_timer():
    """A reply he cut, one that said nothing, one that asks a question (that arms instead)
    and speech that is no reply to him (a timer) leave the follow window closed."""
    # not for a reply he cut
    r = new_relay()
    m.FOLLOW.unlink(missing_ok=True)
    w, _ = start(r, "r1")
    delta(w, "One sentence here. ")
    w.stream.barged()
    done(r, w, "One sentence here. Another one.")
    say_all(r)
    check(not m.FOLLOW.exists(), "a cut reply opened the window")
    # not for a reply that said nothing (too late: posted only)
    r = new_relay()
    m.FOLLOW.unlink(missing_ok=True)
    w, _ = start(r, "r1", age=m.LATE_SPEAK_S + 1)
    done(r, w, "Too late to say.")
    check(queued(r) == [], f"a late reply was queued: {queued(r)}")
    say_all(r)
    check(not m.FOLLOW.exists(), "a reply that was only posted opened the window")
    # not for a reply that asks: the answer window (.arm) is the relay's own
    r = new_relay()
    m.FOLLOW.unlink(missing_ok=True)
    m.ARM.unlink(missing_ok=True)
    w, _ = start(r, "r1")
    done(r, w, "I will restart it now. Yes or no?")
    say_all(r)
    check(m.ARM.exists(), "the question did not arm")
    check(not m.FOLLOW.exists(), "a question opened the follow window")
    # not for speech that is no reply to him
    r = new_relay()
    m.FOLLOW.unlink(missing_ok=True)
    r.voice.say("Reminder: the tea.")
    say_all(r)
    check(not m.FOLLOW.exists(), "a timer opened the window")


def test_latency_lines():
    del LOGS[:]
    r = new_relay()
    w, _ = start(r, "r1", "what is the weather in the city of Pune")
    delta(w, "It is warm and sunny today. ")
    w.stream.timing.marks.clear()  # restart the clock for a known shape below
    w.stream.timing.t0 = time.time() - 2.0
    delta(w, "Humidity is low. ")
    done(r, w, "It is warm and sunny today. Humidity is low.")
    check(latency_lines() == [], "the line came before any sound")
    say_all(r)
    lines = latency_lines()
    check(len(lines) == 1, f"want one latency line, got {lines}")
    pattern = (
        r"latency: first_text=\d+\.\d\d first_audio=\d+\.\d\d synth=\d+\.\d\d "
        r"run=\d+\.\d\d path=hermes"
    )
    check(re.fullmatch(pattern, lines[0]), f"format: {lines[0]!r}")
    check(
        "weather" not in lines[0]
        and "Pune" not in lines[0]
        and "sunny" not in lines[0],
        "the transcript is in the latency line",
    )
    first_text = float(re.search(r"first_text=([\d.]+)", lines[0]).group(1))
    first_audio = float(re.search(r"first_audio=([\d.]+)", lines[0]).group(1))
    check(first_text >= 2.0 and first_audio >= first_text, f"{lines[0]}")
    say_all(r)
    check(len(latency_lines()) == 1, "logged twice")
    # nothing was ever said (too late): the line still comes, with a dash
    del LOGS[:]
    r = new_relay()
    w, _ = start(r, "r1", age=121)
    done(r, w, "It is warm and sunny today.")
    lines = latency_lines()
    check(len(lines) == 1 and "first_audio=-" in lines[0], f"{lines}")
    # [IGNORE] is not an answered request
    del LOGS[:]
    r = new_relay()
    w, _ = start(r, "r1")
    done(r, w, "[IGNORE]")
    check(latency_lines() == [], "an ignored request logged a latency line")
    # a local command
    del LOGS[:]
    r = new_relay()
    r.local.finish(m.Utterance("pause the music"), "Paused.", time.monotonic() - 0.5)
    check(latency_lines() == [], "logged before the reply was heard")
    say_all(r)
    lines = latency_lines()
    check(
        len(lines) == 1
        and re.fullmatch(r"latency: local first_audio=\d+\.\d\d path=local", lines[0]),
        f"{lines}",
    )
    check(
        float(re.search(r"first_audio=([\d.]+)", lines[0]).group(1)) >= 0.5, f"{lines}"
    )


def test_latency_lines_carry_the_listen_time():
    """A session that carries heard_ms adds listen after path; one without it does not."""
    del LOGS[:]
    r = new_relay()
    heard = int((time.time() - 1.25) * 1000)
    req = m.Utterance("pause the music", at=time.time(), heard_ms=heard)
    r.local.finish(req, "Paused.", time.monotonic() - 0.5)
    say_all(r)
    lines = latency_lines()
    check(
        len(lines) == 1
        and re.fullmatch(
            r"latency: local first_audio=\d+\.\d\d path=local listen=\d+\.\d\d",
            lines[0],
        ),
        f"{lines}",
    )
    check(float(lines[0].rsplit("=", 1)[1]) >= 1.25, f"{lines}")
    # a Hermes run for a request with heard_ms: listen after path, no fast field
    del LOGS[:]
    r = new_relay()
    w, _ = start(r, "r1")
    r.runs["r1"]["req"] = r.runs["r1"]["req"]._replace(heard_ms=heard)
    w = m.RunWatcher(r, "r1", "sr1", False, 1)
    delta(w, "It is warm. ")
    done(r, w, "It is warm.")
    say_all(r)
    lines = latency_lines()
    check(
        len(lines) == 1
        and re.search(r" path=hermes listen=\d+\.\d\d$", lines[0])
        and " fast=" not in lines[0],
        f"{lines}",
    )
    # a run that answers her own question posts no "You:", and still logs listen
    del LOGS[:]
    r = new_relay()
    wav, note = files()
    req = m.Utterance("yes", "follow", wav, note, time.time(), heard_ms=heard)
    seq = r.register_run("r2", "sr2", req, False)
    check(r.runs["r2"]["you"] is None, "an answer run must post no You: line")
    w = m.RunWatcher(r, "r2", "sr2", False, seq)
    delta(w, "Done, it is restarted. ")
    done(r, w, "Done, it is restarted.")
    say_all(r)
    lines = latency_lines()
    check(
        len(lines) == 1 and re.search(r" path=hermes listen=\d+\.\d\d$", lines[0]),
        f"answer run: {lines}",
    )


def test_the_music_recipe_in_the_instructions():
    id_file = pathlib.Path(os.environ["SOLOIST_DEVICE_ID_FILE"])
    id_file.write_text("0123456789abcdef0123456789abcdef01234567\n")
    text = m.instructions()
    snippets = re.findall(r'\{"calls":.*?\}\}\]\}', text)
    check(len(snippets) == 2, f"want two tool_call bodies, got {snippets}")
    search, play = (json.loads(s.replace("<song and artist>", "x")) for s in snippets)
    want = {
        "name": "spotify_search",
        "arguments": {"query": "x", "types": ["track"], "limit": 1},
    }
    check(search == {"calls": [want]}, f"search: {search}")
    entry = play["calls"][0]
    check(len(play["calls"]) == 1 and entry["name"] == "spotify_playback", f"{play}")
    check(
        entry["arguments"]
        == {
            "action": "play",
            "uris": ["<that URI>"],
            "device_id": "0123456789abcdef0123456789abcdef01234567",
        },
        f"playback: {entry}",
    )
    check("{device_id}" not in text and "{device}" not in text, "a placeholder is left")
    check(
        "tool_call" in text and "never search for tools or describe them" in text,
        "the direct path is missing",
    )
    check("exactly these two tool_call calls" in text, "the two calls are not named")
    id_file.unlink()
    text = m.instructions()
    check(
        "{device_id}" not in text and "spotify_devices" in text,
        "no fallback without the id",
    )
    json.loads(re.findall(r'\{"calls":.*?\}\}\]\}', text)[1].replace("<that URI>", "u"))
    check(chr(0x2014) not in text, "an em dash in the instructions")


def test_module_docstring_documents_the_socket():
    doc = m.__doc__
    for word in (
        "IRIS_TTS_SOCKET",
        "IRIS_TTS_BIN",
        "iris-tts.sock",
        "RUN_DEADLINE_S",
        "FAST_KEEPALIVE_S",
        "IRIS_BG_DIR",
    ):
        check(word in doc, f"the docstring lost {word}")
    check(chr(0x2014) not in doc, "an em dash in the docstring")


sandbox()


def test_follow_ups_in_a_row_stop_reopening_the_window():
    """Speech that keeps landing in the follow window (him dictating or talking to someone)
    must not chain forever: once IRIS_FOLLOW_CHAIN follow-ups in a row were answered, a
    model reply no longer reopens the window. A wake session or a local command starts
    the count again, and a local reply always reopens it."""

    def reply_opens(r, rid, origin="follow"):
        m.FOLLOW.unlink(missing_ok=True)
        w, _ = start(r, rid, origin=origin)
        done(r, w, "One sentence here.")
        say_all(r)
        return m.FOLLOW.exists()

    r = new_relay()
    check(r.follow_chain.limit == m.FOLLOW_CHAIN_DEFAULT, "default limit")
    r.follow_chain.heard("wake")
    check(reply_opens(r, "r1", "wake"), "a reply to a wake did not open the window")
    r.follow_chain.heard("follow")
    check(reply_opens(r, "r2"), "the first follow-up's reply did not open it")
    del LOGS[:]
    r.follow_chain.heard("follow")
    check(not reply_opens(r, "r3"), "the second follow-up in a row still reopened it")
    check(
        any("follow window not reopened" in line for line in LOGS),
        f"the chain's log line is missing: {LOGS}",
    )
    r.follow_chain.heard("follow")
    check(not reply_opens(r, "r4"), "a third follow-up reopened it")
    # a local reply always reopens it, and a local command starts the count again
    m.FOLLOW.unlink(missing_ok=True)
    mark = m.LocalMark()
    mark.spoken()
    check(m.FOLLOW.exists(), "a local reply did not reopen the window")
    r.local.spawn = lambda fn: None  # dispatch only, the handler does not run
    r.local.dispatch(m.iris_intents.match("what time is it"), None, None)
    check(reply_opens(r, "r5"), "a local command did not start the count again")
    # her name starts it again too
    check(not reply_opens(r, "r5a"), "two answers left the chain open")
    r.follow_chain.heard("wake")
    check(reply_opens(r, "r6", "wake"), "a wake did not start the count again")
    # armed and heard sessions do not count
    r.follow_chain.heard("armed")
    r.follow_chain.heard("heard")
    check(reply_opens(r, "r7"), "armed or heard sessions were counted")
    # the limit comes from IRIS_FOLLOW_CHAIN
    os.environ["IRIS_FOLLOW_CHAIN"] = "4"
    try:
        check(m.FollowChain().limit == 4, "IRIS_FOLLOW_CHAIN was not read")
    finally:
        del os.environ["IRIS_FOLLOW_CHAIN"]


def reply_to(r, rid, origin, reply):
    """A request of `origin` is answered with `reply`, which is spoken to its end; returns
    whether FOLLOW exists afterwards."""
    m.FOLLOW.unlink(missing_ok=True)
    w, _ = start(r, rid, origin=origin)
    done(r, w, reply)
    say_all(r)
    return m.FOLLOW.exists()


def test_follow_sessions_the_model_ignores_do_not_count_toward_the_chain():
    """Pieces of his own wake sentence arrive as follow sessions before any reply, and the
    model [IGNORE]s them: they must not use up the chain, so the wake's reply reopens the
    window. Only a spoken reply to a follow session counts."""
    r = new_relay()
    r.follow_chain.heard("wake")
    r.follow_chain.heard("follow")
    r.follow_chain.heard("follow")
    r.follow_chain.heard("follow")
    check(r.follow_chain.count == 0, f"arriving counted: {r.follow_chain.count}")
    check(not reply_to(r, "i1", "follow", "[IGNORE]"), "an [IGNORE] opened the window")
    check(not reply_to(r, "i2", "follow", "[IGNORE]"), "an [IGNORE] opened the window")
    check(r.follow_chain.count == 0, f"[IGNORE]s counted: {r.follow_chain.count}")
    check(
        reply_to(r, "r1", "wake", "One sentence here."), "the wake's reply stayed shut"
    )
    # a reply too late to be spoken is no answered follow-up either
    w, _ = start(r, "late", origin="follow", age=m.LATE_SPEAK_S + 1)
    done(r, w, "Too late to say.")
    check(
        r.follow_chain.count == 0, f"an unspoken reply counted: {r.follow_chain.count}"
    )
    # a test session is never an answer
    w, _ = start(r, "t1", origin="follow", test=True)
    done(r, w, "A test reply.")
    check(r.follow_chain.count == 0, f"a test run counted: {r.follow_chain.count}")


def question_reply(r, rid, origin="wake", reply="Which one do you mean?"):
    return reply_to(r, rid, origin, reply)


def test_a_reply_that_asks_reopens_the_window_past_the_chain_limit_but_not_forever():
    r = new_relay()
    check(r.follow_chain.question_limit == m.QUESTION_CHAIN_DEFAULT, "default")
    r.follow_chain.count = r.follow_chain.limit  # the chain is used up
    check(not reply_to(r, "p1", "follow", "A plain statement."), "chain still open")
    for n in range(m.QUESTION_CHAIN_DEFAULT):
        check(question_reply(r, f"q{n}", "follow"), f"question {n + 1} did not reopen")
    check(
        not question_reply(r, "q-last", "follow"),
        "the question past the limit reopened",
    )
    # a wake starts the run of questions again
    r.follow_chain.heard("wake")
    r.follow_chain.count = r.follow_chain.limit  # the chain is used up again
    check(question_reply(r, "w1", "follow"), "a question after a wake did not reopen")
    for n in range(m.QUESTION_CHAIN_DEFAULT - 1):
        question_reply(r, f"x{n}", "follow")
    r.follow_chain.count = r.follow_chain.limit
    check(not question_reply(r, "x-last", "follow"), "the run was not counted again")
    # a local command does too
    r.local.spawn = lambda fn: None
    r.local.dispatch(m.iris_intents.match("what time is it"), None, None)
    check(r.follow_chain.questions == 0, "a local command left the run of questions")
    os.environ["IRIS_QUESTION_CHAIN"] = "7"
    try:
        check(m.FollowChain().question_limit == 7, "IRIS_QUESTION_CHAIN was not read")
    finally:
        del os.environ["IRIS_QUESTION_CHAIN"]


def test_a_reply_that_asks_records_her_question_and_a_confirm_question_does_not():
    r = new_relay()
    check(r.expecting.fresh() == "", "an expectation from nowhere")
    question_reply(r, "a1", reply="Sure. What do you want to start with first, sir?")
    check(
        r.expecting.fresh() == "What do you want to start with first, sir?",
        f"recorded {r.expecting.fresh()!r}",
    )
    # a reply that does not ask clears it; a confirm question never sets it
    reply_to(r, "a2", "follow", "That is done now.")
    check(r.expecting.fresh() == "", "a plain reply left the expectation")
    reply_to(r, "a3", "wake", "I will restart it now. Yes or no?")
    check(r.expecting.fresh() == "", "a yes/no question set an expectation")
    # a long question is cut to QUESTION_NOTE_CHARS
    question_reply(r, "a4", reply="x" * 300 + "?")
    check(len(r.expecting.fresh()) == m.QUESTION_NOTE_CHARS, "a long question was kept")
    # a reply he cut off asks nothing
    r2 = new_relay()
    w, _ = start(r2, "c1")
    delta(w, "Which one do you mean? ")
    w.stream.barged()
    done(r2, w, "Which one do you mean?")
    say_all(r2)
    check(r2.expecting.fresh() == "", "a cut reply set an expectation")


def test_her_question_is_recorded_before_the_follow_window_opens():
    # The listener opens the window as soon as FOLLOW is touched, so a follow-up heard at
    # once must already find her question: at the moment of the touch it is recorded.
    r = new_relay()
    real = m.FOLLOW
    seen = []

    class Probe:
        def touch(self):
            seen.append(r.expecting.fresh())
            real.touch()

        def __getattr__(self, name):
            return getattr(real, name)

    m.FOLLOW = Probe()
    try:
        question_reply(r, "w1", reply="Sure. For how many people?")
    finally:
        m.FOLLOW = real
    check(seen == ["For how many people?"], f"at the touch the relay expected {seen!r}")


def test_an_expectation_goes_stale_after_the_answer_window():
    r = new_relay()
    question_reply(r, "s1")
    check(r.expecting.fresh() != "", "fresh question not found")
    r.expecting.at -= m.QUESTION_ANSWER_S + 1
    check(r.expecting.fresh() == "", "a stale question was used")


def test_a_follow_up_reaches_hermes_with_the_follow_note():
    """A follow-up (no name, in the window after her reply) is often not for her: Hermes
    gets FOLLOW_HERMES_NOTE before the words, whether it gets his words or a repair. A wake
    session gets his words alone."""
    wav, note = files()
    follow = m.Utterance("and the other one", "follow", wav, note, time.time())
    wake = follow._replace(origin="wake")
    asked = m.Relay.asked_of(follow, None, False, None)
    check(asked.startswith("[" + m.FOLLOW_HERMES_NOTE), f"follow: {asked!r}")
    check(asked.endswith("and the other one"), f"follow words: {asked!r}")
    repaired = m.Relay.asked_of(follow, None, False, "and the other song")
    check(repaired.count(m.FOLLOW_HERMES_NOTE) == 1, f"repair: {repaired!r}")
    check(m.Relay.asked_of(wake, None, False, None) == "and the other one", "wake")
    check("[IGNORE]" in m.FOLLOW_HERMES_NOTE, "the note does not name [IGNORE]")
    for word in ("correction", "complaint", "challenge", "check again"):
        check(
            word in m.FOLLOW_HERMES_NOTE, f"the note does not answer pushback: {word}"
        )


def vp_scorer(scores, asked):
    """A voiceprint scorer for VoiceprintGate that answers `scores` in turn and records
    each recording it was asked about in `asked`."""

    def score(wav):
        asked.append(wav)
        return scores.pop(0)

    return score


def vp_req(origin, busy=0, weak=False):
    """A session of `origin` with a real recording, for the voiceprint gate."""
    wav, note = files()
    return m.Utterance(
        "play the song", origin, wav, note, time.time(), busy=busy, weak=weak
    )


def test_the_voiceprint_gate_drops_other_voices_only_in_a_busy_room():
    """In a busy room (a wake with busy >= IRIS_VOICEPRINT_BUSY) a wake or its follow-ups
    that do not score as his voice are dropped before anything runs; in a quiet room nothing
    is scored; no score lets the request through."""
    asked = []
    gate = m.VoiceprintGate(vp_scorer([-0.22, 0.05, 0.40, None, 0.12], asked))
    check(gate.rejects(vp_req("wake", busy=3)), "a TV wake in a busy room went through")
    check(gate.rejects(vp_req("follow")), "a TV follow-up after it went through")
    check(not gate.rejects(vp_req("follow")), "his own follow-up was dropped")
    check(not gate.rejects(vp_req("follow")), "no score must let it through")
    check(not gate.rejects(vp_req("follow")), "a score at the threshold is his")
    check(len(asked) == 5, f"scored {len(asked)}")
    # a quiet room: nothing scored, nothing dropped, follow-ups included
    asked.clear()
    gate = m.VoiceprintGate(vp_scorer([-0.5, -0.5], asked))
    check(not gate.rejects(vp_req("wake", busy=2)), "a quiet-room wake was dropped")
    check(not gate.rejects(vp_req("follow")), "a quiet-room follow-up was dropped")
    check(not gate.rejects(vp_req("heard")), "a heard session was judged")
    check(asked == [], f"scored in a quiet room: {asked}")
    # the settings
    os.environ["IRIS_VOICEPRINT_BUSY"] = "2"
    os.environ["IRIS_VOICEPRINT_MIN"] = "0.5"
    try:
        gate = m.VoiceprintGate(vp_scorer([0.4], asked))
        check(gate.rejects(vp_req("wake", busy=2)), "IRIS_VOICEPRINT_BUSY/MIN not read")
    finally:
        del os.environ["IRIS_VOICEPRINT_BUSY"], os.environ["IRIS_VOICEPRINT_MIN"]


def test_a_busy_room_stays_busy_for_the_hold():
    """The room stays busy for IRIS_VOICEPRINT_HOLD_S after a busy wake or a drop, so the
    next TV wake with a small busy count is judged too; after the hold it is quiet again."""
    now, asked = [100.0], []
    gate = m.VoiceprintGate(vp_scorer([-0.3, -0.1, 0.5], asked), clock=lambda: now[0])
    check(gate.rejects(vp_req("wake", busy=5)), "a busy TV wake went through")
    now[0] += 30
    check(
        gate.rejects(vp_req("wake", busy=1)),
        "the next TV wake in the hold went through",
    )
    now[0] += 590  # the drop above renewed the hold: still busy
    check(not gate.rejects(vp_req("wake")), "his own wake in the hold was dropped")
    now[0] += 601
    check(not gate.rejects(vp_req("wake")), "a wake after the hold was judged")
    check(len(asked) == 3, f"scored {len(asked)} (none after the hold)")


def test_a_sound_alike_wake_is_judged_in_any_room():
    """A weak wake (a sound-alike) is judged in a quiet room too, and dropping one makes the
    room busy, so its follow-ups are judged; a name wake in a quiet room is not."""
    now, asked = [5000.0], []
    gate = m.VoiceprintGate(vp_scorer([-0.03, -0.1, 0.3], asked), clock=lambda: now[0])
    check(
        gate.rejects(vp_req("wake", busy=1, weak=True)), "a weak TV wake went through"
    )
    check(gate.rejects(vp_req("follow")), "its follow-up was not judged")
    check(not gate.rejects(vp_req("wake", weak=True)), "his own weak wake was dropped")
    now[0] += 700
    check(not gate.rejects(vp_req("wake")), "a name wake in a quiet room was judged")
    check(len(asked) == 3, f"scored {len(asked)}")


def test_a_dropped_request_runs_nothing_and_says_nothing():
    """A session the gate drops reaches neither a local command nor Hermes, and its
    pending claim is released so the music comes back."""
    r = new_relay()
    r.voiceprint = m.VoiceprintGate(lambda wav: -0.3)
    ran = []
    r.local.dispatch = lambda *a: ran.append(a)
    r.route_session = lambda req: ran.append(req)
    wav, note = files()
    r.on_session(
        "play the song",
        wav,
        origin="wake",
        note=note,
        listened=m.Listened(0, None, False, False, 4),
    )
    check(ran == [], f"ran: {ran}")
    check(not m.PENDING.exists(), "the pending claim was kept")
    check(any("voiceprint: wake score -0.30" in l for l in LOGS), f"{LOGS[-3:]}")


def test_the_voiceprint_scorer_answers_over_its_socket():
    """voiceprint_score asks the socket with the recording's absolute path and reads the
    score; no socket, "off", a refusal or a dead server give None."""
    import socket as so
    import threading

    path = pathlib.Path(tempfile.mkdtemp()) / "vp.sock"
    # closed below: the test closes it to stop the server
    srv = so.socket(so.AF_UNIX, so.SOCK_STREAM)  # nosafe: SAFE401
    srv.bind(str(path))
    srv.listen(4)
    answers = ["0.731\n", "error outside VOICEPRINT_ROOT\n"]
    got = []

    def serve():
        for answer in answers:
            c, _ = srv.accept()
            got.append(c.makefile().readline().strip())
            c.sendall(answer.encode())
            c.close()

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    wav, _ = files()
    os.environ["IRIS_VOICEPRINT_SOCKET"] = str(path)
    try:
        check(m.voiceprint_score(wav) == 0.731, "score not read")
        check(m.voiceprint_score(wav) is None, "a refusal gave a score")
        th.join(5)
        check(got[0] == str(pathlib.Path(wav).resolve()), f"asked {got}")
        srv.close()
        check(m.voiceprint_score(wav) is None, "a dead server gave a score")
        os.environ["IRIS_VOICEPRINT_SOCKET"] = "off"
        check(m.voiceprint_score(wav) is None, "off still asked")
    finally:
        os.environ["IRIS_VOICEPRINT_SOCKET"] = "off"


test_sentence_one_is_spoken_before_the_run_ends()
test_the_speaker_gets_pieces_in_order_and_each_once()
test_ignore_streamed_in_pieces_is_never_spoken_or_posted()
test_a_bare_done_is_posted_and_remembered_but_not_spoken()
test_text_before_a_tool_call_never_repeats_a_sentence()
test_hermes_connection_warnings_are_not_spoken()
test_two_parallel_runs_keep_request_order()
test_the_three_sentence_cap()
test_friday_guard_applies_to_each_sentence()
test_a_long_run_on_is_cut_at_a_comma()
test_yes_no_detection_still_works_on_streamed_replies()
test_the_question_tail_is_held_for_the_end()
test_a_second_question_waits_and_loses_its_tail()
test_test_runs_are_silent()
test_a_test_reply_is_logged_with_its_session_id()
test_the_deadline_notice_is_said_once_and_a_late_reply_is_posted()
test_by_default_she_says_nothing_while_a_run_works()
test_the_working_clip_comes_at_three_and_a_half_seconds()
test_progress_kind_of_a_tool_call()
test_a_tool_that_finishes_at_once_plays_no_clip()
test_the_first_known_tool_plays_its_kind_clip_and_the_generic_one_stays_quiet()
test_the_tool_started_event_exactly_as_the_run_stream_sends_it_plays_the_clip()
test_no_kind_clip_once_the_reply_has_started_or_without_a_clip()
test_the_progress_clip_is_played_from_the_progress_directory()
test_a_bare_wake_that_hermes_ignores_is_answered_not_dropped()
test_a_request_she_said_she_was_on_is_answered_when_hermes_ignores_it()
test_a_progress_clip_counts_as_having_spoken_when_hermes_ignores_the_run()
test_an_ignored_request_she_said_nothing_for_stays_silent()
test_a_late_or_queued_not_caught_waits_its_turn_or_is_only_posted()
test_the_late_limit_is_set_by_the_env_and_the_default_is_120_seconds()
test_history_only_grows_at_its_end_until_it_is_cut_back()
test_the_resident_synthesiser_is_used_when_it_is_there()
test_the_binary_is_spawned_when_the_socket_is_missing()
test_the_binary_is_spawned_when_the_socket_fails()
test_default_paths()
test_the_next_sentence_is_made_while_the_last_one_plays()
test_talking_over_a_reply_stops_the_rest_of_it()
test_a_spoken_reply_opens_the_follow_window()
test_no_follow_window_after_a_cut_late_or_asking_reply_or_a_timer()
test_follow_ups_in_a_row_stop_reopening_the_window()
test_follow_sessions_the_model_ignores_do_not_count_toward_the_chain()
test_a_reply_that_asks_reopens_the_window_past_the_chain_limit_but_not_forever()
test_a_reply_that_asks_records_her_question_and_a_confirm_question_does_not()
test_her_question_is_recorded_before_the_follow_window_opens()
test_an_expectation_goes_stale_after_the_answer_window()
test_a_follow_up_reaches_hermes_with_the_follow_note()
test_the_voiceprint_gate_drops_other_voices_only_in_a_busy_room()
test_a_busy_room_stays_busy_for_the_hold()
test_a_sound_alike_wake_is_judged_in_any_room()
test_a_dropped_request_runs_nothing_and_says_nothing()
test_the_voiceprint_scorer_answers_over_its_socket()
test_latency_lines()
test_latency_lines_carry_the_listen_time()
test_the_music_recipe_in_the_instructions()
test_ignore_after_a_reason_is_still_ignored()
test_module_docstring_documents_the_socket()
print(
    "ok: streaming (sentences while Hermes writes, resident TTS, pipeline, history, "
    "deadline, latency lines, music recipe)"
)
