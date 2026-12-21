"""The Hermes run held beside the fast tier, and the weak wake heard over other talk.
Run: python3 -I services/iris-voice-relay/tests/test_parallel.py (from the repo root).

A wake request the fast tier takes also starts a Hermes run at once, held: its events are
buffered and nothing reaches him until the fast tier decides. It answers or drops: the run
is stopped. It routes to Hermes: the run is adopted and its buffer replayed. It repairs the
transcript so that words change: the run is stopped and a normal one starts. A weak wake
with other talk before it (listener keys "wake" and "busy") gets a note, and its drop
stands. The Hermes API, its event stream and the fast tier's model are all fakes; the real
RunWatcher, Voice queue and Relay run.
"""

import contextlib
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker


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


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


class Hermes:
    """A fake Hermes API (one instance, H, reset by every new_relay). POST /v1/runs starts run h1, h2, ... and records the body; POST
    /v1/runs/<id>/stop is recorded (or raises `stop_error`); GET answers `status`. Its
    event stream (fake_read_events) plays `scripts[rid]`, then closes unless the run is in
    `open` (a run waiting for an approval keeps its stream open)."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.posts, self.stops = [], []
        self.scripts, self.status, self.open = {}, {}, set()
        self.stop_error = None
        self.fail_starts = 0  # this many POST /v1/runs fail before one works

    def __call__(self, method, path, body=None, timeout=30):
        if method == "POST" and path == "/v1/runs":
            if self.fail_starts:
                self.fail_starts -= 1
                raise OSError("hermes down")
            rid = f"h{len(self.posts) + 1}"
            self.posts.append((rid, dict(body)))
            return {"run_id": rid}
        if method == "POST" and path.endswith("/stop"):
            if self.stop_error:
                raise self.stop_error
            self.stops.append(path.split("/")[3])
            return {"run_id": path.split("/")[3], "status": "stopping"}
        if method == "GET":
            rid = path.rsplit("/", 1)[1]
            return self.status.get(rid, {"status": "completed", "output": ""})
        raise SystemExit(f"FAIL unexpected Hermes call {method} {path}")


def fake_read_events(rid, events):
    """read_events for the fake: the scripted events, then the stream closes."""
    for ev in H.scripts.get(rid, []):
        events.put(ev)
    if rid not in H.open:
        events.put({"event": "relay.stream_closed"})


H = Hermes()
m.api, m.read_events = H, fake_read_events


def text(delta):
    return {"event": "message.delta", "delta": delta}


class FakeStream:
    """A streamed answer from the fast tier's model: `chunks`, then [DONE]."""

    def __init__(self, chunks, status=200):
        self.status = status
        self.lines = [
            f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n".encode()
            for c in chunks
        ] + [b"\n", b"data: [DONE]\n"]
        self.pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def readline(self):
        if self.pos >= len(self.lines):
            return b""
        self.pos += 1
        return self.lines[self.pos - 1]


class GatedStream(FakeStream):
    """A FakeStream that gives nothing until `gate` is set: the fast tier is still
    deciding."""

    def __init__(self, chunks, gate):
        super().__init__(chunks)
        self.gate = gate

    def readline(self):
        self.gate.wait(10)
        return super().readline()


class FakePost:
    def __init__(self, *streams, error=None):
        self.streams, self.error, self.calls = list(streams), error, []

    def __call__(self, url, body, timeout):
        self.calls.append((url, body, timeout))
        if self.error is not None:
            raise self.error
        return self.streams.pop(0)


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-parallel-test-"))
    m.SPOOL, m.NOTES = tmp / "spool", tmp / "notes"
    m.SPOOL.mkdir()
    m.NOTES.mkdir()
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
    os.environ["IRIS_BG_DIR"] = str(tmp / "background")
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")
    os.environ["IRIS_FAST_URL"] = "http://fast.test/v1/chat/completions"
    for name in (
        "IRIS_FAST",
        "IRIS_ROUTE",
        "IRIS_LOOKUP_MODEL",
        "IRIS_BUSY_WAKE_MIN",
        "IRIS_WARM_SESSION",
        "IRIS_MEMORY_URL",
    ):
        os.environ.pop(name, None)
    os.environ["IRIS_WARM_SESSION"] = "0"
    os.environ["IRIS_MEMORY_URL"] = ""
    os.environ["IRIS_PARALLEL_HERMES"] = "1"  # the guard pins 0; this file is about it
    os.environ["IRIS_REPAIR_CONTEXT"] = (
        "0"  # the vocabulary block would be in every request
    )


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


def new_relay(post):
    H.reset()
    r = m.Relay()
    r.watchers = []  # the RunWatchers this relay made (Watched)
    r.threads = []
    r.fast.post = post
    r.fast.weather = lambda: ""
    r.fast.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn, daemon=True)),
        r.threads[-1].start(),
    )
    r.local.runner = forbidden
    del LOGS[:]
    return r


def join(r):
    for t in r.threads:  # the list grows while threads spawn more
        t.join(10)
        check(not t.is_alive(), "a relay thread is still running")


def say_to(r, said, origin="wake", weak=False, busy=0, wav=None, test=False):
    """A session from the listener; its fast tier and held-run threads are joined."""
    r.on_session(
        said,
        wav or pathlib.Path("/nonexistent.wav"),
        origin=origin,
        test=test,
        listened=m.Listened(weak=weak, busy=busy),
    )
    join(r)


def wait_for(cond, what, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise SystemExit(f"FAIL timed out waiting for {what}")


PlainWatcher = m.RunWatcher


class Watched(PlainWatcher):
    """The real RunWatcher, recorded, so a test can wait until it has finished its run."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.relay.watchers.append(self)
        self.over = threading.Event()

    def run(self):
        try:
            super().run()
        finally:
            self.over.set()


m.RunWatcher = Watched


def finished(r):
    """Every watcher made so far has finished its run, and no run or held run is left."""
    return all(w.over.is_set() for w in r.watchers) and r.runs == {} and r.held == []


def queued(r):
    return [item[1] for item in r.voice._q]


def posts(r):
    return [p[0] for p in list(r.voice._posts.queue)]


def inputs():
    return [b["input"] for _, b in H.posts]


@contextlib.contextmanager
def recorded_streams():
    """Every ReplyStream the relay makes while the block runs."""
    made = []
    plain = m.ReplyStream

    class Recorded(plain):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    m.ReplyStream = Recorded
    try:
        yield made
    finally:
        m.ReplyStream = plain


def nothing_reached_him(r, label):
    check(queued(r) == [] and posts(r) == [], f"{label}: {queued(r)} {posts(r)}")
    check(r.history == [] and r.questions == [], f"{label}: {r.history} {r.questions}")
    check(not m.FOLLOW.exists() and not m.ARM.exists(), f"{label}: window opened")


# ---- Change 1: the held run -----------------------------------------------------------------


def test_a_held_run_is_adopted_when_the_fast_tier_routes_to_hermes():
    """The fast tier says => hermes: the run started at the first moment becomes the
    request's run. Its buffered text is spoken once, in order, and it posts, records and
    ends like a run started by hand_to_hermes. Hermes got one run, with the raw words."""
    said = "check the alerts in the homelab"
    r = new_relay(FakePost(FakeStream(["=> hermes\n"])))
    gate = threading.Event()
    r.fast.post = FakePost(GatedStream(["=> hermes\n"], gate))
    r.on_session(said, pathlib.Path("/nonexistent.wav"), origin="wake")
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    # while the fast tier is still deciding the run is held: it holds a slot
    check(len(r.held) == 1 and r.runs == {}, f"{r.held} {r.runs}")
    check(r.slots_used() == 1, "a held run holds a slot")
    nothing_reached_him(r, "while held")
    gate.set()
    join(r)
    wait_for(lambda: finished(r), "the adopted run to finish")
    check(len(H.posts) == 1 and H.stops == [], f"{H.posts} {H.stops}")
    check("fast: route hermes" in LOGS, f"{LOGS}")
    check(any("(adopted)" in line for line in LOGS), f"{LOGS}")


def test_buffered_text_is_spoken_once_and_in_order_after_adoption():
    said = "check the alerts in the homelab"
    gate = threading.Event()
    r = new_relay(FakePost(GatedStream(["=> hermes\n"], gate)))
    # run h1 has already answered, with a tool in the middle, before the fast tier decided
    H.scripts["h1"] = [
        text("Let me look. "),
        {"event": "tool.started", "tool": "terminal", "preview": "ls"},
        {"event": "tool.completed", "tool": "terminal"},
        text("All quiet. Nothing is firing."),
        {"event": "run.completed"},
    ]
    H.status["h1"] = {
        "status": "completed",
        "output": "Let me look. All quiet. Nothing is firing.",
    }
    with recorded_streams() as made:
        r.on_session(said, pathlib.Path("/nonexistent.wav"), origin="wake")
        wait_for(lambda: len(H.posts) == 1, "the held run to start")
        time.sleep(0.6)  # the fast tier is still deciding; the whole reply is buffered
        nothing_reached_him(r, "held, reply buffered")
        gate.set()
        join(r)
        wait_for(lambda: finished(r), "the adopted run to finish")
    check(
        queued(r) == ["Let me look.", "All quiet.", "Nothing is firing."],
        f"spoken: {queued(r)}",
    )
    check(
        posts(r)[0] == f"You: {said}"
        and posts(r)[-1] == "Iris: Let me look. All quiet. Nothing is firing.",
        f"{posts(r)}",
    )
    check(
        [h[1:] for h in r.history]
        == [(said, "Let me look. All quiet. Nothing is firing.")],
        f"{r.history}",
    )
    check(m.FOLLOW.exists() is False, "no one has spoken yet: no follow window")
    stream = made[0]
    check(stream.timing.tags["spec"] == "adopted", f"{stream.timing.tags}")
    check(stream.timing.tags["path"] == "hermes", f"{stream.timing.tags}")
    check(
        stream.timing.marks["first_text"] < 0.4,
        f"first_text is when the text arrived, not the replay: {stream.timing.marks}",
    )
    check(len(H.posts) == 1 and H.stops == [], f"{H.posts} {H.stops}")


def test_the_held_body_is_the_body_of_a_normal_run():
    """A session of its own, his raw words, the conversation and the notes: exactly what a
    run started after the decision would have got."""
    said = "check the alerts in the homelab"
    plain_now = m.now_note
    m.now_note = lambda: "It is now fixed."
    try:
        r = new_relay(FakePost(FakeStream(["=> hermes\n"])))
        say_to(r, said)
        wait_for(lambda: finished(r), "the adopted run to finish")
        held_body = H.posts[0][1]
        os.environ["IRIS_PARALLEL_HERMES"] = "0"
        r = new_relay(FakePost(FakeStream(["=> hermes\n"])))
        say_to(r, said)
        normal_body = H.posts[0][1]
    finally:
        os.environ["IRIS_PARALLEL_HERMES"] = "1"
        m.now_note = plain_now
    check(len(H.posts) == 1, f"{H.posts}")
    drop = lambda b: {k: v for k, v in b.items() if k != "session_id"}
    check(drop(held_body) == drop(normal_body), f"{held_body} != {normal_body}")
    check(held_body["input"] == said, f"{held_body['input']}")
    check(held_body["session_id"].startswith("iris-voice-"), f"{held_body}")
    check("-desk-" not in held_body["session_id"], "a session of its own")
    check("conversation_history" in held_body, f"{held_body}")


def test_nothing_reaches_him_while_a_run_is_held_and_an_approval_waits_for_adoption():
    """Text, an approval request and a tool start buffer without any effect; once the
    fast tier routes to Hermes the approval is asked, at that moment."""
    said = "restart the proxy service"
    r = new_relay(None)
    gate = threading.Event()
    r.fast.post = FakePost(GatedStream(["=> hermes\n"], gate))
    H.scripts["h1"] = [
        text("I need to run a command. "),
        {"event": "tool.started", "tool": "terminal", "preview": "systemctl"},
        {"event": "approval.request", "description": "systemctl restart proxy"},
    ]
    H.open.add("h1")  # the run waits for the approval: its stream stays open
    r.on_session(said, pathlib.Path("/nonexistent.wav"), origin="wake")
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    time.sleep(0.3)  # the reader has put everything in the buffer
    check(H.posts[0][0] == "h1" and len(r.held) == 1, f"{r.held}")
    nothing_reached_him(r, "held, text and approval buffered")
    gate.set()
    join(r)
    wait_for(lambda: len(r.questions) == 1, "the approval to be asked on adoption")
    check(r.questions[0]["kind"] == "approval", f"{r.questions}")
    # the question is recorded before it is queued for speech, so wait for the speech too
    asked = lambda: any(
        "systemctl restart proxy" in t and "Yes or no?" in t for t in queued(r)
    )
    wait_for(asked, "the approval question to be queued for speech")
    check(queued(r)[0] == "I need to run a command.", f"in order: {queued(r)}")


def test_a_held_run_that_ends_ignored_says_nothing_after_adoption():
    r = new_relay(FakePost(FakeStream(["=> hermes\n"])))
    H.scripts["h1"] = [text("[IGNORE]"), {"event": "run.completed"}]
    H.status["h1"] = {"status": "completed", "output": "[IGNORE]"}
    say_to(r, "that is what she said at the party")
    wait_for(lambda: finished(r), "the adopted run to finish")
    nothing_reached_him(r, "[IGNORE]")
    check("ignored as background audio" in LOGS, f"{LOGS}")


def test_a_held_run_is_stopped_when_the_fast_tier_answers():
    r = new_relay(FakePost(FakeStream(["=> answer\nCanberra is the capital."])))
    H.scripts["h1"] = [
        text("Wrong held reply. "),
        {"event": "run.completed"},
    ]
    H.status["h1"] = {"status": "completed", "output": "Wrong held reply."}
    with recorded_streams() as made:
        say_to(r, "what is the capital of Australia")
    check(len(H.posts) == 1 and H.stops == ["h1"], f"{H.posts} {H.stops}")
    check(r.held == [] and r.runs == {}, f"{r.held} {r.runs}")
    check(queued(r) == ["Canberra is the capital."], f"{queued(r)}")
    everything = " ".join(queued(r) + posts(r) + [h[2] for h in r.history])
    check("Wrong held reply" not in everything, f"the held reply leaked: {everything}")
    check([h[2] for h in r.history] == ["Canberra is the capital."], f"{r.history}")
    check(made[0].timing.tags["spec"] == "stopped", f"{made[0].timing.tags}")
    check(made[0].timing.tags["path"] == "fast", f"{made[0].timing.tags}")


def test_a_held_run_is_stopped_on_a_drop():
    """A drop never stands for a plain wake session (drop_refusal), so the decision is
    driven directly: the held run is stopped, the recording goes, nothing is said."""
    r = new_relay(FakePost())
    wav = m.NOTES / "1.wav"
    note = m.NOTES / "1.json"
    wav.write_bytes(b"RIFF")
    note.write_text("{}")
    H.scripts["h1"] = [text("Wrong held reply. "), {"event": "run.completed"}]
    req = m.Utterance(
        "we should book the flight for next monday morning", "wake", wav, note
    )
    with r.lock:
        req = r.hold_run(req)
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    answer = m.Answer(r, req)
    answer.route = "drop"
    r.fast.hand_over(req, answer)
    join(r)
    check(H.stops == ["h1"] and r.held == [], f"{H.stops} {r.held}")
    check(not wav.exists() and note.exists(), "only the recording goes")
    nothing_reached_him(r, "drop")
    check(req.held.state == "stopped", req.held.state)


def test_a_drop_the_guards_refuse_adopts_the_held_run():
    """A wake session cannot be dropped: the model's => drop becomes => hermes, and the
    held run, which had the words all along, is the run."""
    r = new_relay(FakePost(FakeStream(["=> drop\n"])))
    H.scripts["h1"] = [text("Here you go. "), {"event": "run.completed"}]
    H.status["h1"] = {"status": "completed", "output": "Here you go."}
    say_to(r, "we should book the flight for next monday morning")
    wait_for(lambda: finished(r), "the adopted run to finish")
    check("fast: drop refused (wake session)" in LOGS, f"{LOGS}")
    check(H.stops == [] and queued(r) == ["Here you go."], f"{H.stops} {queued(r)}")


def test_a_repair_that_changes_words_stops_the_held_run_and_starts_a_normal_one():
    said = "check the alarms in the home lab"
    r = new_relay(
        FakePost(FakeStream(["=> hermes: Check the alerts in the homelab\n"]))
    )
    H.scripts["h1"] = [text("Wrong held reply. "), {"event": "run.completed"}]
    H.scripts["h2"] = [text("All quiet. "), {"event": "run.completed"}]
    H.status["h2"] = {"status": "completed", "output": "All quiet."}
    with recorded_streams() as made:
        say_to(r, said)
        wait_for(lambda: finished(r), "the restarted run to finish")
    check(H.stops == ["h1"], f"{H.stops}")
    check(
        inputs() == [said, f"Check the alerts in the homelab (heard as: {said})"],
        f"{inputs()}",
    )
    check(queued(r) == ["All quiet."], f"the held run's text leaked: {queued(r)}")
    check(made[0].timing.tags["spec"] == "restarted", f"{made[0].timing.tags}")


def test_a_repair_that_only_drops_words_adopts_the_held_run():
    said = "uh please check the alerts in the homelab"
    r = new_relay(
        FakePost(FakeStream(["=> hermes: check the alerts in the homelab\n"]))
    )
    H.scripts["h1"] = [text("All quiet. "), {"event": "run.completed"}]
    H.status["h1"] = {"status": "completed", "output": "All quiet."}
    with recorded_streams() as made:
        say_to(r, said)
        wait_for(lambda: finished(r), "the adopted run to finish")
    check(inputs() == [said] and H.stops == [], f"{inputs()} {H.stops}")
    check(queued(r) == ["All quiet."], f"{queued(r)}")
    check(made[0].timing.tags["spec"] == "adopted", f"{made[0].timing.tags}")


def test_a_repair_that_is_a_local_command_stops_the_held_run():
    said = "leave from a chelsea"
    r = new_relay(FakePost(FakeStream(["=> hermes: Play music by Chelsea\n"])))
    ran = []
    r.local.dispatch = lambda intent, req, started: ran.append((intent.name, req))
    H.scripts["h1"] = [text("Wrong held reply. "), {"event": "run.completed"}]
    say_to(r, said)
    check([name for name, _ in ran] == ["play_artist"], f"{ran}")
    check(ran[0][1].spec == "stopped", f"{ran[0][1]}")
    check(H.stops == ["h1"] and len(H.posts) == 1 and r.held == [], f"{H.stops}")
    nothing_reached_him(r, "local repair")


def test_a_lookup_adopts_the_held_run():
    r = new_relay(FakePost(FakeStream(["=> lookup: who won the match\n"])))
    H.scripts["h1"] = [text("Spain won. "), {"event": "run.completed"}]
    H.status["h1"] = {"status": "completed", "output": "Spain won."}
    with recorded_streams() as made:
        say_to(r, "who won the match")
        wait_for(lambda: finished(r), "the adopted run to finish")
    check(len(H.posts) == 1 and H.stops == [], f"{H.posts} {H.stops}")
    check(queued(r) == ["Spain won."], f"{queued(r)}")
    # it ran on the default model, so it is no lookup row in iris-latency
    check(made[0].timing.tags["path"] == "hermes", f"{made[0].timing.tags}")
    check(made[0].timing.tags["spec"] == "adopted", f"{made[0].timing.tags}")
    check("model" not in H.posts[0][1], f"{H.posts}")


def test_a_failed_or_slow_fast_tier_adopts_the_held_run():
    for label, post in (
        ("down", FakePost(error=OSError("refused"))),
        ("empty", FakePost(FakeStream([]))),
        ("escalate", FakePost(FakeStream(["ESCALATE"]))),
    ):
        r = new_relay(post)
        H.scripts["h1"] = [text("On it. "), {"event": "run.completed"}]
        H.status["h1"] = {"status": "completed", "output": "On it."}
        say_to(r, "check the alerts in the homelab")
        wait_for(lambda r=r: finished(r), f"{label}: the adopted run to finish")
        check(len(H.posts) == 1 and H.stops == [], f"{label}: {H.posts} {H.stops}")
        check(queued(r) == ["On it."], f"{label}: {queued(r)}")


def test_a_held_run_that_failed_to_start_leaves_a_normal_run():
    r = new_relay(FakePost(FakeStream(["=> hermes\n"])))
    H.fail_starts = 1  # the held run's start fails, the normal run's works
    H.scripts["h1"] = [text("On it. "), {"event": "run.completed"}]
    H.status["h1"] = {"status": "completed", "output": "On it."}
    say_to(r, "check the alerts in the homelab")
    wait_for(lambda: finished(r), "the normal run to finish")
    check(any(l.startswith("held run not started: OSError") for l in LOGS), f"{LOGS}")
    check("hermes down" not in " ".join(LOGS), "the error text was logged")
    check(len(H.posts) == 1 and queued(r) == ["On it."], f"{H.posts} {queued(r)}")
    check(H.stops == [] and r.held == [], f"{H.stops} {r.held}")
    check(not any("(adopted)" in line for line in LOGS), f"{LOGS}")


def test_a_failing_stop_is_logged_by_name_only():
    r = new_relay(FakePost(FakeStream(["=> answer\nIt is four."])))
    H.stop_error = RuntimeError("secret token abc123")
    say_to(r, "what is two plus two")
    check(queued(r) == ["It is four."], f"{queued(r)}")
    check("held run h1 stop failed: RuntimeError" in LOGS, f"{LOGS}")
    check("abc123" not in " ".join(LOGS), "the error text was logged")


def test_a_lookup_whose_held_run_never_started_stays_a_lookup():
    """With no run to adopt the request starts a normal one on the lookup model, and
    that one is a lookup in the latency report; the failed start leaves no spec."""
    os.environ["IRIS_LOOKUP_MODEL"] = "cheap-model"
    try:
        r = new_relay(FakePost(FakeStream(["=> lookup: who won the match\n"])))
        H.fail_starts = 1
        H.scripts["h1"] = [text("Spain won. "), {"event": "run.completed"}]
        H.status["h1"] = {"status": "completed", "output": "Spain won."}
        with recorded_streams() as made:
            say_to(r, "who won the match")
            wait_for(lambda: finished(r), "the normal run to finish")
    finally:
        del os.environ["IRIS_LOOKUP_MODEL"]
    check(H.posts[0][1].get("model") == "cheap-model", f"{H.posts}")
    check(made[0].timing.tags["path"] == "lookup", f"{made[0].timing.tags}")
    check("spec" not in made[0].timing.tags, f"{made[0].timing.tags}")


def test_a_held_run_that_never_started_leaves_no_spec_when_the_fast_tier_answers():
    gate = threading.Event()
    r = new_relay(FakePost(GatedStream(["=> answer\nIt is four."], gate)))
    H.fail_starts = 1
    with recorded_streams() as made:
        r.on_session("what is two plus two", pathlib.Path("/x.wav"), origin="wake")
        wait_for(lambda: r.held and r.held[0].failed(), "the held start to fail")
        gate.set()
        join(r)
    check(queued(r) == ["It is four."], f"{queued(r)}")
    check(H.stops == [] and r.held == [], f"{H.stops} {r.held}")
    check(made[0].timing.tags["path"] == "fast", f"{made[0].timing.tags}")
    check(
        "spec" not in made[0].timing.tags, f"no run was stopped: {made[0].timing.tags}"
    )
    # and a repair that changes words, with no held run to stop, is no "restarted"
    gate = threading.Event()
    reply = "=> hermes: Check the alerts in the homelab\n"
    r = new_relay(FakePost(GatedStream([reply], gate)))
    H.fail_starts = 1
    H.scripts["h1"] = [text("All quiet. "), {"event": "run.completed"}]
    H.status["h1"] = {"status": "completed", "output": "All quiet."}
    with recorded_streams() as made:
        r.on_session("check the alarms in the home lab", m.NOTES / "x", origin="wake")
        wait_for(lambda: r.held and r.held[0].failed(), "the held start to fail")
        gate.set()
        join(r)
        wait_for(lambda: finished(r), "the normal run to finish")
    check("spec" not in made[0].timing.tags, f"{made[0].timing.tags}")


def test_a_declined_repair_is_a_restart():
    """The held run was stopped for a local command; the handler declines, so Hermes runs
    the repair as a new run: that is spec=restarted, not stopped."""
    said = "leave from a chelsea"
    r = new_relay(FakePost(FakeStream(["=> hermes: Play music by Chelsea\n"])))
    r.local.spawn = r.fast.spawn
    r.local.do_play_artist = lambda intent: m.DECLINE
    H.scripts["h1"] = [text("Wrong held reply. "), {"event": "run.completed"}]
    H.scripts["h2"] = [text("Playing it. "), {"event": "run.completed"}]
    H.status["h2"] = {"status": "completed", "output": "Playing it."}
    with recorded_streams() as made:
        say_to(r, said)
        wait_for(lambda: finished(r), "the restarted run to finish")
    check(H.stops == ["h1"], f"{H.stops}")
    check(
        inputs() == [said, f"Play music by Chelsea (heard as: {said})"],
        f"{inputs()}",
    )
    check(queued(r) == ["Playing it."], f"{queued(r)}")
    check(made[0].timing.tags["spec"] == "restarted", f"{made[0].timing.tags}")


def test_a_slow_held_start_stops_itself_when_it_lands():
    """The start is still in flight when the request gives up waiting (HELD_START_S): a
    normal run starts, and the late one is stopped as soon as its POST returns, so Hermes
    does not run the request twice."""
    gate, calls = threading.Event(), []

    def slow(method, path, body=None, timeout=30):
        if method == "POST" and path == "/v1/runs":
            calls.append(1)
            if len(calls) == 1:  # the held run's POST
                gate.wait(10)
        return H(method, path, body, timeout)

    plain_wait, plain_api = m.HELD_START_S, m.api
    m.HELD_START_S, m.api = 0.2, slow
    try:
        r = new_relay(FakePost(FakeStream(["=> hermes\n"])))
        H.scripts["h1"] = [text("On it. "), {"event": "run.completed"}]
        H.status["h1"] = {"status": "completed", "output": "On it."}
        r.on_session("check the alerts in the homelab", m.NOTES / "x", origin="wake")
        wait_for(lambda: len(H.posts) == 1, "the normal run to start")
        wait_for(lambda: r.held == [], "the held run to be given up")
        check(H.stops == [], f"nothing to stop yet: {H.stops}")
        time.sleep(
            3 * m.HELD_START_S
        )  # the stop thread's own wait for the start is over
        check(H.stops == [], f"still nothing to stop: {H.stops}")
        gate.set()  # the held POST lands: h2
        wait_for(lambda: H.stops == ["h2"], "the late run to be stopped")
        join(r)
        wait_for(lambda: finished(r), "the normal run to finish")
    finally:
        gate.set()
        m.HELD_START_S, m.api = plain_wait, plain_api
    check(len(H.posts) == 2 and H.stops == ["h2"], f"{H.posts} {H.stops}")
    check(queued(r) == ["On it."], f"only the normal run was spoken: {queued(r)}")


def test_a_crash_in_the_fast_tier_adopts_the_held_run():
    """Not an OSError: a bug in the model's post, in Answer.take or in failed() itself
    must not strand the held run or lose the request. It is logged by type only."""

    class Boom(RuntimeError):
        pass

    plain_take = m.Answer.take

    def take_boom(self, delta):
        raise Boom("secret token abc123")

    cases = []
    cases.append(("post", FakePost(error=Boom("secret token abc123")), None))
    cases.append(("take", FakePost(FakeStream(["=> hermes\n"])), take_boom))
    cases.append(("failed", FakePost(error=OSError("refused")), "failed"))
    for label, post, how in cases:
        r = new_relay(post)
        if how == "failed":
            r.fast.failed = lambda answer, exc: (_ for _ in ()).throw(Boom("x"))
        m.Answer.take = take_boom if callable(how) else plain_take
        try:
            H.scripts["h1"] = [text("On it. "), {"event": "run.completed"}]
            H.status["h1"] = {"status": "completed", "output": "On it."}
            say_to(r, "check the alerts in the homelab")
            wait_for(lambda r=r: finished(r), f"{label}: the adopted run to finish")
        finally:
            m.Answer.take = plain_take
        check(r.held == [] and r.slots_used() == 0, f"{label}: {r.held}")
        check(len(H.posts) == 1 and H.stops == [], f"{label}: {H.posts} {H.stops}")
        check(queued(r) == ["On it."], f"{label}: the request was lost: {queued(r)}")
        check(any("(adopted)" in line for line in LOGS), f"{label}: {LOGS}")
        check("abc123" not in " ".join(LOGS), f"{label}: the error text was logged")
        check(any("Boom" in line for line in LOGS), f"{label}: logged by type: {LOGS}")
    # a crash in the hand-over itself still settles the held run
    r = new_relay(FakePost(FakeStream(["=> hermes\n"])))
    r.fast.hand_over = lambda req, answer: (_ for _ in ()).throw(Boom("x"))
    quiet, plain_hook = lambda args: None, threading.excepthook
    threading.excepthook = quiet
    try:
        say_to(r, "check the alerts in the homelab")
    finally:
        threading.excepthook = plain_hook
    # the request also goes to Hermes as a normal run, and either start may land first:
    # the run that must be stopped is the one the relay logged as held
    held = [line.split()[2] for line in LOGS if line.startswith("held run h")]
    check(len(held) == 1 and len(H.posts) == 2, f"hand_over crash: {held} {H.posts}")
    check(r.held == [] and H.stops == held, f"hand_over crash: {r.held} {H.stops}")


def test_a_held_run_is_not_started_unless_every_condition_holds():
    answer = lambda: FakePost(FakeStream(["=> answer\nIt is four."]))
    cases = []
    cases.append(("follow", lambda r: say_to(r, "and what about three", "follow")))
    cases.append(
        (
            "weak and busy",
            lambda r: say_to(r, "what is two plus two", weak=True, busy=3),
        )
    )
    cases.append(
        ("test session", lambda r: say_to(r, "what is two plus two", test=True))
    )
    for label, run in cases:
        r = new_relay(answer())
        run(r)
        # a test session starts its own silent test run, which is no held run
        started = [
            b["session_id"] for _, b in H.posts if "-test-" not in b["session_id"]
        ]
        check(started == [] and r.held == [], f"{label}: {H.posts}")
    # the flag and the memory pre-fetch keep their own paths (the warm desk session does
    # not: a held run goes into it, see the warm session tests below)
    for name, value in (
        ("IRIS_PARALLEL_HERMES", "0"),
        ("IRIS_MEMORY_URL", "http://memory.test"),
    ):
        old = os.environ[name]
        os.environ[name] = value
        try:
            r = new_relay(answer())
            r.memory_post = lambda *a: []
            say_to(r, "what is two plus two")
        finally:
            os.environ[name] = old
        check(H.posts == [] and r.held == [], f"{name}={value}: {H.posts}")
    # no free slot
    r = new_relay(answer())
    for i in range(m.MAX_PARALLEL):
        r.runs[f"busy{i}"] = {"session": "s", "text": "x", "seq": i, "started": 0}
    say_to(r, "what is two plus two")
    check(H.posts == [] and r.held == [], f"no slot: {H.posts}")
    # with every condition met it is started (the control)
    r = new_relay(answer())
    say_to(r, "what is two plus two")
    check(len(H.posts) == 1, f"control: {H.posts}")
    check(m.parallel_hermes() and m.Relay.holds_run, "on by default")
    del os.environ["IRIS_PARALLEL_HERMES"]
    check(m.parallel_hermes(), "unset means on")
    os.environ["IRIS_PARALLEL_HERMES"] = "1"


def test_a_held_run_holds_a_slot_until_it_is_settled():
    """It counts toward MAX_PARALLEL, so a request that arrives meanwhile queues, and
    starts when the held run is stopped."""
    r = new_relay(FakePost())
    for i in range(m.MAX_PARALLEL - 1):
        r.runs[f"busy{i}"] = {"session": "s", "text": "x", "seq": i, "started": 0}
    req = m.Utterance("what is two plus two", "wake")
    with r.lock:
        req = r.hold_run(req)
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    other = m.Utterance("check the alerts", "wake", at=time.time())
    with r.lock:
        r.start_run(other, fast=False)
    check(len(r.waiting) == 1 and len(H.posts) == 1, f"{r.waiting} {H.posts}")
    check(r.stop_held(req), "stopped")
    join(r)
    check(r.waiting == [] and len(H.posts) == 2, f"{r.waiting} {H.posts}")
    check(not r.stop_held(req), "a second stop does nothing")


def test_only_the_first_decision_on_a_held_run_applies():
    r = new_relay(FakePost())
    req = m.Utterance("check the alerts", "wake", at=time.time())
    with r.lock:
        req = r.hold_run(req)
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    check(r.adopt_held(req._replace(spec="adopted")), "adopted")
    check(not r.stop_held(req) and H.stops == [], "an adopted run is not stopped")
    check(not r.adopt_held(req), "and not adopted twice")
    wait_for(lambda: finished(r), "the adopted run to finish")
    join(r)
    check(len(r.threads) == 1, "no stop thread: only the start")


# ---- Change 2: the weak wake in a busy room -------------------------------------------------


def test_the_listener_keys_are_read_defensively():
    k = m.listened_keys
    check(k({}) == m.Listened(), "an old json: name wake, busy 0")
    check(k({"wake": "weak", "busy": 3}).weak is True, "weak")
    check(k({"wake": "weak", "busy": 3}).busy == 3, "busy")
    for wake in ("name", None, "WEAK", True, 1, ["weak"], ""):
        check(k({"wake": wake}).weak is False, f"wake={wake!r}")
    for busy, want in (
        (0, 0),
        (7, 7),
        (-2, 0),
        (True, 0),
        ("3", 0),
        (2.5, 0),
        (None, 0),
    ):
        check(k({"busy": busy}).busy == want, f"busy={busy!r} -> {k({'busy': busy})}")
    check(k({"heard_ms": 5, "wake": "weak"}).heard_ms == 5, "other keys unchanged")


def test_busy_wake_min_decides_a_busy_room():
    weak = lambda busy, **kw: m.Utterance("x", "wake", weak=True, busy=busy, **kw)
    check(m.busy_wake_min() == 2, "default 2")
    check(not weak(1).weak_busy() and weak(2).weak_busy() and weak(9).weak_busy(), "2")
    check(not m.Utterance("x", "wake", busy=9).weak_busy(), "a name wake is never weak")
    check(not m.Utterance("x", "follow", weak=True, busy=9).weak_busy(), "wake only")
    os.environ["IRIS_BUSY_WAKE_MIN"] = "5"
    try:
        check(not weak(4).weak_busy() and weak(5).weak_busy(), "5")
        os.environ["IRIS_BUSY_WAKE_MIN"] = "junk"
        check(m.busy_wake_min() == 2, "junk gets the default")
    finally:
        del os.environ["IRIS_BUSY_WAKE_MIN"]


def test_the_fast_tier_gets_a_note_before_the_words_of_a_weak_wake_in_a_busy_room():
    said = "yeah well then I gave to give me the instructions to May"
    post = FakePost(*(FakeStream(["=> drop\n"]) for _ in range(3)))
    r = new_relay(post)
    say_to(r, said, weak=True, busy=10)
    content = post.calls[0][1]["messages"][-1]["content"]
    check(content.endswith(f"\n\n[{m.WEAK_NOTE}]\n\n{said}"), f"{content!r}")
    check("=> drop" in m.WEAK_NOTE and "clearly a request" in m.WEAK_NOTE, "wording")
    check("=> drop" in post.calls[0][1]["messages"][0]["content"], "the prompt")
    # a weak wake in a quiet room, and a name wake in a busy one: his words alone
    for weak, busy in ((True, 1), (False, 10)):
        say_to(r, said, weak=weak, busy=busy)
        content = post.calls[-1][1]["messages"][-1]["content"]
        check(
            content.endswith(f"]\n\n{said}") and m.WEAK_NOTE not in content,
            f"weak={weak} busy={busy}: {content!r}",
        )
    check(said not in " ".join(LOGS), "his words were logged")


def test_a_drop_stands_for_a_weak_wake_in_a_busy_room():
    said = "yeah well then I gave to give me the instructions to May"
    r = new_relay(FakePost(FakeStream(["=> drop\n"])))
    wav, note = m.NOTES / "2.wav", m.NOTES / "2.json"
    wav.write_bytes(b"RIFF")
    note.write_text("{}")
    say_to(r, said, weak=True, busy=10, wav=wav)
    req = m.Utterance(said, "wake", wav, note, weak=True, busy=10)
    check("fast: dropped" in LOGS, f"{LOGS}")
    check(H.posts == [] and H.stops == [], f"no held run, no Hermes: {H.posts}")
    nothing_reached_him(r, "dropped")
    check(not wav.exists() and note.exists(), "the recording goes, the json stays")
    # the guards that stay
    check(m.drop_refusal(req) is None, "stands")
    check(m.drop_refusal(req._replace(bare=True)) == "bare wake", "bare")
    check(m.drop_refusal(req._replace(text="Yeah Iris what")) == "name heard", "name")
    check(m.drop_refusal(req._replace(text="yeah well then")) == "short", "short")
    check(m.drop_refusal(req._replace(busy=1)) == "wake session", "a quiet room")
    check(m.drop_refusal(req._replace(weak=False)) == "wake session", "a name wake")


def test_a_weak_wake_in_a_quiet_room_goes_to_hermes_as_before():
    said = "yeah well then I gave to give me the instructions to May"
    r = new_relay(FakePost(FakeStream(["=> drop\n"])))
    H.scripts["h1"] = [text("Which instructions? "), {"event": "run.completed"}]
    H.status["h1"] = {"status": "completed", "output": "Which instructions?"}
    say_to(r, said, weak=True, busy=1)
    wait_for(lambda: finished(r), "the run to finish")
    check("fast: drop refused (wake session)" in LOGS, f"{LOGS}")


def test_a_weak_busy_local_command_still_runs():
    post = FakePost(FakeStream(["=> drop\n"]))
    r = new_relay(post)
    ran = []
    r.local.dispatch = lambda intent, req, started: ran.append((intent.name, req))
    say_to(r, "set a timer for five minutes", weak=True, busy=10)
    check([n for n, _ in ran] == ["timer_set"], f"{ran}")
    check(post.calls == [] and H.posts == [], "the fast tier and Hermes were not asked")


def test_hermes_gets_the_note_when_the_fast_tier_gave_no_route():
    said = "give me the instructions to May"
    note = f"[{m.WEAK_HERMES_NOTE}]\n\n{said}"
    cases = [
        ("tier down", FakePost(error=OSError("refused"))),
        ("escalate", FakePost(FakeStream(["ESCALATE"]))),
        ("no answer", FakePost(FakeStream([]))),
    ]
    for label, post in cases:
        r = new_relay(post)
        say_to(r, said, weak=True, busy=4)
        wait_for(lambda r=r: finished(r), label)
        check(inputs() == [note], f"{label}: {inputs()}")
        check("[IGNORE]" in m.WEAK_HERMES_NOTE, "tells Hermes what to answer")
    # the fast tier switched off
    os.environ["IRIS_FAST"] = "0"
    try:
        r = new_relay(FakePost())
        say_to(r, said, weak=True, busy=4)
    finally:
        del os.environ["IRIS_FAST"]
    check(inputs() == [note], f"fast off: {inputs()}")
    # the model routed it to Hermes: no note, the fast tier already judged it
    r = new_relay(FakePost(FakeStream(["=> hermes\n"])))
    say_to(r, said, weak=True, busy=4)
    check(inputs() == [said], f"routed: {inputs()}")
    # and a quiet room never gets one
    os.environ["IRIS_FAST"] = "0"
    try:
        r = new_relay(FakePost())
        say_to(r, said, weak=True, busy=1)
    finally:
        del os.environ["IRIS_FAST"]
    check(inputs() == [said], f"quiet: {inputs()}")


def test_a_hermes_ignore_for_a_weak_busy_wake_says_nothing():
    r = new_relay(FakePost(error=OSError("refused")))
    H.scripts["h1"] = [text("[IGNORE]"), {"event": "run.completed"}]
    H.status["h1"] = {"status": "completed", "output": "[IGNORE]"}
    say_to(r, "give me the instructions to May", weak=True, busy=4)
    wait_for(lambda: finished(r), "the run to finish")
    nothing_reached_him(r, "[IGNORE]")


def test_take_job_reads_the_two_keys_from_the_json():
    r = new_relay(FakePost())
    seen = []
    r.on_session = lambda *a, **kw: seen.append(kw["listened"])
    for body, want in (
        ({"wake": "weak", "busy": 3}, (True, 3)),
        ({}, (False, 0)),
        ({"wake": "name", "busy": 1}, (False, 1)),
    ):
        job = m.SPOOL / "1.json"
        job.write_text(json.dumps({"text": "hello there", "origin": "wake", **body}))
        r.take_job(job)
        got = (seen[-1].weak, seen[-1].busy)
        check(got == want, f"{body}: {got}")


def background_job(job_id="bg1"):
    """An ended background job nobody has been told of yet; returns its record's path."""
    folder = pathlib.Path(os.environ["IRIS_BG_DIR"])
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{job_id}.json"
    path.write_text(
        json.dumps(
            {
                "id": job_id,
                "title": "Mail digest",
                "status": "done",
                "spoken": "Your mail digest is ready.",
                "started_ts": time.time() - 600,
            }
        )
    )
    return path


def mentioned(path):
    return json.loads(path.read_text()).get("mentioned") is True


def test_a_stopped_held_run_leaves_the_background_note_for_the_next_run():
    """The held body carries the note, but a run that is stopped never tells Hermes: the
    job stays unmentioned and the next run that really reaches Hermes carries the note."""
    job = background_job()
    r = new_relay(FakePost(FakeStream(["=> answer\nCanberra is the capital."])))
    say_to(r, "what is the capital of Australia")
    check(H.stops == ["h1"], f"{H.stops}")
    check("Mail digest" in H.posts[0][1]["instructions"], "the held body had no note")
    check(not mentioned(job), "a stopped held run marked the job as mentioned")
    os.environ["IRIS_PARALLEL_HERMES"] = "0"  # the next run is a plain one, not held
    try:
        r.fast.post = FakePost(FakeStream(["=> hermes\n"]))
        say_to(r, "check the alerts in the homelab")
    finally:
        os.environ["IRIS_PARALLEL_HERMES"] = "1"
    check("Mail digest" in H.posts[-1][1]["instructions"], f"{H.posts[-1][1]}")
    check(mentioned(job), "the run that carried the note did not mark the job")


def test_an_adopted_held_run_marks_the_background_note_when_it_is_adopted():
    """While the fast tier is still deciding nothing has been told; the adoption is the
    moment the run becomes Hermes's, and the job is marked then."""
    job = background_job()
    r = new_relay(None)
    gate = threading.Event()
    r.fast.post = FakePost(GatedStream(["=> hermes\n"], gate))
    r.on_session(
        "check the alerts in the homelab",
        pathlib.Path("/nonexistent.wav"),
        origin="wake",
    )
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    check(not mentioned(job), "marked while the run was only held")
    gate.set()
    join(r)
    wait_for(lambda: finished(r), "the adopted run to finish")
    check("Mail digest" in H.posts[0][1]["instructions"], f"{H.posts}")
    check(mentioned(job), "an adopted run did not mark the job")


def test_a_run_that_never_reached_hermes_does_not_mark_the_background_note():
    """A start that fails (Hermes down, no held run) tells Hermes nothing."""
    job = background_job()
    os.environ["IRIS_PARALLEL_HERMES"] = "0"
    try:
        r = new_relay(FakePost(error=OSError("refused")))
        H.fail_starts = 5
        say_to(r, "check the alerts in the homelab")
    finally:
        os.environ["IRIS_PARALLEL_HERMES"] = "1"
    check(H.posts == [], f"{H.posts}")
    check(not mentioned(job), "a run Hermes never got marked the job")


sandbox()
test_a_held_run_is_adopted_when_the_fast_tier_routes_to_hermes()
test_buffered_text_is_spoken_once_and_in_order_after_adoption()
test_the_held_body_is_the_body_of_a_normal_run()
test_nothing_reaches_him_while_a_run_is_held_and_an_approval_waits_for_adoption()
test_a_held_run_that_ends_ignored_says_nothing_after_adoption()
test_a_held_run_is_stopped_when_the_fast_tier_answers()
test_a_held_run_is_stopped_on_a_drop()
test_a_drop_the_guards_refuse_adopts_the_held_run()
test_a_repair_that_changes_words_stops_the_held_run_and_starts_a_normal_one()
test_a_repair_that_only_drops_words_adopts_the_held_run()
test_a_repair_that_is_a_local_command_stops_the_held_run()
test_a_lookup_adopts_the_held_run()
test_a_failed_or_slow_fast_tier_adopts_the_held_run()
test_a_held_run_that_failed_to_start_leaves_a_normal_run()
test_a_failing_stop_is_logged_by_name_only()
test_a_lookup_whose_held_run_never_started_stays_a_lookup()
test_a_held_run_that_never_started_leaves_no_spec_when_the_fast_tier_answers()
test_a_declined_repair_is_a_restart()
test_a_slow_held_start_stops_itself_when_it_lands()
test_a_crash_in_the_fast_tier_adopts_the_held_run()
test_a_held_run_is_not_started_unless_every_condition_holds()
test_a_held_run_holds_a_slot_until_it_is_settled()
test_only_the_first_decision_on_a_held_run_applies()
test_the_listener_keys_are_read_defensively()
test_busy_wake_min_decides_a_busy_room()
test_the_fast_tier_gets_a_note_before_the_words_of_a_weak_wake_in_a_busy_room()
test_a_drop_stands_for_a_weak_wake_in_a_busy_room()
test_a_weak_wake_in_a_quiet_room_goes_to_hermes_as_before()
test_a_weak_busy_local_command_still_runs()
test_hermes_gets_the_note_when_the_fast_tier_gave_no_route()
test_a_hermes_ignore_for_a_weak_busy_wake_says_nothing()
test_take_job_reads_the_two_keys_from_the_json()
test_a_stopped_held_run_leaves_the_background_note_for_the_next_run()
test_an_adopted_held_run_marks_the_background_note_when_it_is_adopted()
test_a_run_that_never_reached_hermes_does_not_mark_the_background_note()
print(
    "ok: the held Hermes run (adopt, stop, restart, slots, conditions) and the weak wake "
    "in a busy room (keys, note, drop, local command, Hermes note)"
)
