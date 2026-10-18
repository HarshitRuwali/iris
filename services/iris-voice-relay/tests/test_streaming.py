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
import tempfile
import threading
import time

spec = importlib.util.spec_from_file_location(
    "iris_voice_relay",
    pathlib.Path(__file__).resolve().parent.parent / "iris_voice_relay.py",
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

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
    m.ARM, m.SPEAKING, m.BARGE = (m.SPOOL / n for n in (".arm", ".speaking", ".barge"))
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


def start(r, rid, text="what is the weather", age=0.0, test=False):
    """Register a request that came `age` seconds ago; returns its real watcher."""
    wav, note = files()
    req = m.Utterance(text, "wake", wav, note, time.time() - age)
    seq = 0 if test else r.register_run(rid, "s" + rid, req, True)
    return m.RunWatcher(r, rid, "s" + rid, test, seq), wav


def delta(w, *parts):
    for part in parts:
        w.handle({"event": "message.delta", "run_id": w.rid, "delta": part})


def tool(w):
    w.handle({"event": "tool.started", "run_id": w.rid, "tool": "web_search"})


def done(r, w, reply):
    """The run ended with `reply`: what the watcher does after run.completed."""
    r.finish_run(w.rid, w.session, reply, w.test, w.seq, w.stream)


def queued(r):
    return [item[1] for item in r.voice._q]


def posts(r):
    return [r.voice._posts.get_nowait() for _ in range(r.voice._posts.qsize())]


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
    pattern = r"latency: first_text=\d+\.\d\d first_audio=\d+\.\d\d synth=\d+\.\d\d run=\d+\.\d\d"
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
        and re.fullmatch(r"latency: local first_audio=\d+\.\d\d", lines[0]),
        f"{lines}",
    )
    check(float(lines[0].rsplit("=", 1)[1]) >= 0.5, f"{lines}")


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
        "tool_call" in text and "never search for tools" in text,
        "the direct path is missing",
    )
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
    for word in ("IRIS_TTS_SOCKET", "IRIS_TTS_BIN", "iris-tts.sock", "RUN_DEADLINE_S"):
        check(word in doc, f"the docstring lost {word}")
    check(chr(0x2014) not in doc, "an em dash in the docstring")


sandbox()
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
test_the_deadline_notice_is_said_once_and_a_late_reply_is_posted()
test_the_working_clip_comes_at_three_and_a_half_seconds()
test_history_only_grows_at_its_end_until_it_is_cut_back()
test_the_resident_synthesiser_is_used_when_it_is_there()
test_the_binary_is_spawned_when_the_socket_is_missing()
test_the_binary_is_spawned_when_the_socket_fails()
test_default_paths()
test_the_next_sentence_is_made_while_the_last_one_plays()
test_talking_over_a_reply_stops_the_rest_of_it()
test_latency_lines()
test_the_music_recipe_in_the_instructions()
test_ignore_after_a_reason_is_still_ignored()
test_module_docstring_documents_the_socket()
print(
    "ok: streaming (sentences while Hermes writes, resident TTS, pipeline, history, "
    "deadline, latency lines, music recipe)"
)
