"""The warm desk session together with the Hermes run held beside the fast tier.
Run: python3 -I services/iris-voice-relay/tests/test_warm_held.py (from the repo root).

With IRIS_WARM_SESSION on (the default) a held run goes into the desk session when it is free.
What that must keep true, against a fake Hermes that records every body and every stop:

  - adopted: the held run is the desk session's turn (its first run when the desk is new, a
    later one when it is reused), the desk counts the turn, and the next request reuses it;
  - stopped (the fast tier answers, a drop, a repair that changes words): Hermes stored the
    turn the held run was given, so the desk session is rolled over; the next request starts
    a new desk session with the recent conversation as a note and never runs in the old one;
  - a request that arrives while a held run holds the desk session gets a session of its own
    (Hermes queues runs of one session first in, first out), and leaves the desk alone;
  - an exchange that came while the fast tier decided is still told to the desk session after
    an adopted held run, which carried only the exchanges known when it was drafted;
  - a held run whose start failed before any POST was sent never reached Hermes: the desk
    session stays; a POST that was sent and failed, and one too slow to start (given up, it
    stops itself when it lands), may have made a run: the desk session is rolled over.

Everything is faked: no Hermes, no fast tier model, no audio. The real Relay, Voice queue and
RunWatcher run.
"""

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
    """A fake Hermes API: POST /v1/runs starts run h1, h2, ... and records the body; POST
    /v1/runs/<id>/stop is recorded; GET answers `status`. Its event stream plays
    `scripts[rid]`, then closes."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.posts, self.stops = [], []
        self.scripts, self.status = {}, {}
        self.fail_starts = 0

    def __call__(self, method, path, body=None, timeout=30):
        if method == "POST" and path == "/v1/runs":
            if self.fail_starts:
                self.fail_starts -= 1
                raise OSError("hermes down")
            rid = f"h{len(self.posts) + 1}"
            self.posts.append((rid, json.loads(json.dumps(body))))
            return {"run_id": rid}
        if method == "POST" and path.endswith("/stop"):
            self.stops.append(path.split("/")[3])
            return {"run_id": path.split("/")[3], "status": "stopping"}
        if method == "GET":
            rid = path.rsplit("/", 1)[1]
            return self.status.get(rid, {"status": "completed", "output": ""})
        raise SystemExit(f"FAIL unexpected Hermes call {method} {path}")


H = Hermes()


def fake_read_events(rid, events):
    for ev in H.scripts.get(rid, []):
        events.put(ev)
    events.put({"event": "relay.stream_closed"})


m.api, m.read_events = H, fake_read_events


def text(delta):
    return {"event": "message.delta", "delta": delta}


def reply(rid, words):
    """h<n> answers `words`."""
    H.scripts[rid] = [text(words + " "), {"event": "run.completed"}]
    H.status[rid] = {"status": "completed", "output": words}


class FakeStream:
    def __init__(self, chunks):
        self.status = 200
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
    """Gives nothing until `gate` is set: the fast tier is still deciding."""

    def __init__(self, chunks, gate):
        super().__init__(chunks)
        self.gate = gate

    def readline(self):
        self.gate.wait(10)
        return super().readline()


class FakePost:
    def __init__(self, *streams):
        self.streams = list(streams)

    def __call__(self, url, body, timeout):
        return self.streams.pop(0)


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-warm-held-test-"))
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
    for name in ("IRIS_FAST", "IRIS_ROUTE", "IRIS_LOOKUP_MODEL", "IRIS_BUSY_WAKE_MIN"):
        os.environ.pop(name, None)
    os.environ["IRIS_WARM_SESSION"] = "1"  # the guard pins 0; this file is about it
    os.environ["IRIS_PARALLEL_HERMES"] = "1"
    os.environ["IRIS_MEMORY_URL"] = ""


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


def new_relay(*streams):
    H.reset()
    r = m.Relay()
    r.watchers, r.threads = [], []
    r.fast.post = FakePost(*streams)
    r.fast.weather = lambda: ""
    r.fast.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn, daemon=True)),
        r.threads[-1].start(),
    )
    r.local.runner = forbidden
    del LOGS[:]
    return r


def join(r):
    for t in r.threads:
        t.join(10)
        check(not t.is_alive(), "a relay thread is still running")


def say_to(r, said, origin="wake"):
    r.on_session(said, pathlib.Path("/nonexistent.wav"), origin=origin)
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
    return all(w.over.is_set() for w in r.watchers) and r.runs == {} and r.held == []


def queued(r):
    return [item[1] for item in r.voice._q]


def sessions():
    return [b["session_id"] for _, b in H.posts]


def is_desk(sid):
    return sid.startswith(m.DESK_SESSION + "-")


def start_two(first_stream, second_stream, first, second, *, settle_first=True):
    """Two wake requests one after the other on a fresh relay; returns the relay."""
    r = new_relay(first_stream, second_stream)
    say_to(r, first)
    wait_for(lambda: finished(r), "the first request to finish")
    say_to(r, second)
    wait_for(lambda: finished(r), "the second request to finish")
    return r


# ---- adopt -----------------------------------------------------------------------------------


def test_an_adopted_held_run_is_the_desk_sessions_turn():
    """The first request's held run goes into a new desk session (no conversation_history,
    no note on the past), is adopted, and the desk then counts it; the second request's
    held run is the same session's next turn."""
    r = new_relay(FakeStream(["=> hermes\n"]), FakeStream(["=> hermes\n"]))
    reply("h1", "All quiet.")
    reply("h2", "Still quiet.")
    say_to(r, "check the alerts in the homelab")
    wait_for(lambda: finished(r), "the first run to finish")
    check(len(H.posts) == 1 and H.stops == [], f"{H.posts} {H.stops}")
    body = H.posts[0][1]
    check(
        is_desk(body["session_id"]),
        f"first held run is in the desk: {body['session_id']}",
    )
    check(
        "conversation_history" not in body, "the desk session keeps the history itself"
    )
    check(
        r.desk is not None and r.desk["ready"] and r.desk["turns"] == 1,
        f"the adopted run is the desk's first turn: {r.desk}",
    )
    check(any("(adopted)" in line for line in LOGS), f"{LOGS}")
    say_to(r, "and the mail?")
    wait_for(lambda: finished(r), "the second run to finish")
    check(len(H.posts) == 2 and H.stops == [], f"{H.posts} {H.stops}")
    check(
        sessions()[0] == sessions()[1],
        f"the next request reuses the desk session: {sessions()}",
    )
    check(r.desk["turns"] == 2, f"{r.desk}")
    check(
        m.INSTRUCTIONS[:80] in H.posts[0][1]["instructions"]
        and H.posts[0][1]["instructions"] == H.posts[1][1]["instructions"],
        "the instructions are the same bytes every time (prompt cache)",
    )


# ---- stop ------------------------------------------------------------------------------------


def test_a_stopped_held_run_rolls_the_desk_session_over():
    """The fast tier answers: the held run is stopped, so Hermes holds a user turn that was
    never answered. The desk session is rolled over; the next request starts a new one and is
    told what came before as a note, and Hermes never gets a second run in the dirty one."""
    r = new_relay(
        FakeStream(["=> answer\nCanberra is the capital."]),
        FakeStream(["=> hermes\n"]),
    )
    reply("h1", "Wrong held reply.")
    reply("h2", "Quiet.")
    say_to(r, "what is the capital of Australia")
    check(H.stops == ["h1"] and r.held == [], f"{H.stops} {r.held}")
    check(is_desk(sessions()[0]), f"the held run was in the desk: {sessions()}")
    check(r.desk is None, f"the desk session is rolled over: {r.desk}")
    check(any("rolled over (held run stopped)" in line for line in LOGS), f"{LOGS}")
    say_to(r, "check the alerts in the homelab")
    wait_for(lambda: finished(r), "the second run to finish")
    check(len(H.posts) == 2, f"{H.posts}")
    first, second = sessions()
    check(is_desk(second) and second != first, f"a new desk session: {sessions()}")
    check(
        H.stops == ["h1"],
        f"only the first held run was stopped, nothing ran in the dirty session: {H.stops}",
    )
    note = H.posts[1][1]["input"]
    check(
        "Recent conversation" in note and "Canberra is the capital." in note,
        f"the new desk session is told what came before: {note[:300]}",
    )
    check(
        "Wrong held reply" not in json.dumps(H.posts[1][1]),
        "the stopped run's text leaked into the next body",
    )


def test_a_repair_that_changes_words_rolls_the_desk_and_restarts_in_a_new_one():
    said = "check the alarms in the home lab"
    r = new_relay(FakeStream(["=> hermes: Check the alerts in the homelab\n"]))
    reply("h1", "Wrong held reply.")
    reply("h2", "All quiet.")
    say_to(r, said)
    wait_for(lambda: finished(r), "the restarted run to finish")
    check(H.stops == ["h1"], f"{H.stops}")
    first, second = sessions()
    check(is_desk(first) and is_desk(second) and first != second, f"{sessions()}")
    check(r.desk is not None and r.desk["id"] == second, f"{r.desk}")
    check(
        H.posts[1][1]["input"].endswith(f"(heard as: {said})"),
        f"the restart carries the repair: {H.posts[1][1]['input']}",
    )
    check(queued(r) == ["All quiet."], f"the held text leaked: {queued(r)}")


def test_a_drop_the_guards_stop_rolls_the_desk_over():
    """A decision driven directly: the held run goes into the desk, then is stopped."""
    r = new_relay()
    reply("h1", "Wrong held reply.")
    req = m.Utterance("we should book the flight for next monday morning", "wake")
    with r.lock:
        req = r.hold_run(req)
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    check(r.desk is not None and r.desk["id"] == sessions()[0], f"{r.desk}")
    answer = m.Answer(r, req)
    answer.route = "drop"
    r.fast.hand_over(req, answer)
    join(r)
    check(H.stops == ["h1"] and r.desk is None, f"{H.stops} {r.desk}")


# ---- busy ------------------------------------------------------------------------------------


def test_a_request_during_a_held_run_gets_a_session_of_its_own():
    """While the first request's held run holds the desk session, a second wake request
    must not queue behind it in the same session: it gets its own, with the history sent the
    old way, and the desk session is not touched by it."""
    gate = threading.Event()
    r = new_relay(GatedStream(["=> hermes\n"], gate), FakeStream(["=> hermes\n"]))
    reply("h1", "One.")
    reply("h2", "Two.")
    r.on_session(
        "check the alerts in the homelab", pathlib.Path("/x.wav"), origin="wake"
    )
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    desk = r.desk["id"]
    check(sessions()[0] == desk, f"{sessions()} {desk}")
    r.on_session("what is on my calendar", pathlib.Path("/y.wav"), origin="wake")
    wait_for(lambda: len(H.posts) == 2, "the second held run to start")
    second = H.posts[1][1]
    check(
        second["session_id"] != desk and not is_desk(second["session_id"]),
        f"the second request has a session of its own: {second['session_id']}",
    )
    check("conversation_history" in second, "history is sent the old way")
    gate.set()
    join(r)
    wait_for(lambda: finished(r), "both runs to finish")
    check(H.stops == [], f"nothing was stopped: {H.stops}")
    check(
        r.desk is not None and r.desk["id"] == desk, f"the desk is untouched: {r.desk}"
    )


# ---- exchanges that come while the fast tier decides --------------------------------------------


def test_an_exchange_that_came_meanwhile_is_still_told_to_the_desk():
    """The held run's note was drafted before the fast tier decided; an exchange handled
    without the desk session in the meantime is not in it, and adoption must not mark it
    as seen."""
    gate = threading.Event()
    r = new_relay(GatedStream(["=> hermes\n"], gate))
    reply("h1", "All quiet.")
    r.on_session(
        "check the alerts in the homelab", pathlib.Path("/x.wav"), origin="wake"
    )
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    with r.lock:
        r.add_exchange("what time is it", "It is four.", seen=False)
    gate.set()
    join(r)
    wait_for(lambda: finished(r), "the adopted run to finish")
    check(
        [e[1] for e in r.unseen] == ["what time is it"],
        f"the exchange the held run did not carry is still unseen: {r.unseen}",
    )


# ---- failed and slow starts ------------------------------------------------------------------


def test_a_held_start_that_failed_after_its_post_was_sent_rolls_the_desk():
    """A POST that failed (a read timeout say) may still have made a run in the desk
    session: the desk is rolled over, with the log phrase that is counted per day."""
    r = new_relay(FakeStream(["=> answer\nIt is four."]))
    H.fail_starts = 1
    say_to(r, "what is two plus two")
    check(H.posts == [] and H.stops == [], f"{H.posts} {H.stops}")
    check(r.desk is None, "a sent POST that failed may have made a run")
    check("desk session: rolled over (held run stopped)" in LOGS, f"{LOGS}")


def test_a_held_start_that_failed_before_any_post_leaves_the_desk_alone():
    # The fast tier answers only once the held start has failed: a stop that came before
    # the start was tried could not know nothing would be sent, and rolls the desk to be safe.
    class StartTried:
        def wait(self, seconds):
            wait_for(
                lambda: r.held and all(h.ready.is_set() for h in r.held), "the start"
            )

    r = new_relay(GatedStream(["=> answer\nIt is four."], StartTried()))
    r.complete_body = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no body"))
    say_to(r, "what is two plus two")
    check(H.posts == [] and H.stops == [], f"{H.posts} {H.stops}")
    check(r.desk is not None, "nothing was sent, so the desk is clean")
    check(not any("rolled over" in line for line in LOGS), f"{LOGS}")


def test_a_slow_held_start_is_given_up_and_the_desk_rolled_over():
    gate, calls = threading.Event(), []

    def slow(method, path, body=None, timeout=30):
        if method == "POST" and path == "/v1/runs":
            calls.append(1)
            if len(calls) == 1:
                gate.wait(10)
        return H(method, path, body, timeout)

    plain_wait, plain_api = m.HELD_START_S, m.api
    m.HELD_START_S, m.api = 0.2, slow
    try:
        r = new_relay(FakeStream(["=> hermes\n"]))
        reply("h1", "On it.")
        reply("h2", "On it.")
        r.on_session(
            "check the alerts in the homelab", pathlib.Path("/x.wav"), origin="wake"
        )
        wait_for(lambda: len(H.posts) == 1, "the normal run to start")
        wait_for(lambda: r.held == [], "the held run to be given up")
        first_desk = [line for line in LOGS if "rolled over (held run stopped)" in line]
        check(len(first_desk) == 1, f"the late run may land in the desk: {LOGS}")
        gate.set()
        wait_for(lambda: H.stops == ["h2"], "the late run to be stopped")
        check(
            len(sessions()) == 2 and sessions()[0] != sessions()[1],
            f"the normal run does not share a session with the late held run: {sessions()}",
        )
    finally:
        m.HELD_START_S, m.api = plain_wait, plain_api
        gate.set()


sandbox()
test_an_adopted_held_run_is_the_desk_sessions_turn()
sandbox()
test_a_stopped_held_run_rolls_the_desk_session_over()
sandbox()
test_a_repair_that_changes_words_rolls_the_desk_and_restarts_in_a_new_one()
sandbox()
test_a_drop_the_guards_stop_rolls_the_desk_over()
sandbox()
test_a_request_during_a_held_run_gets_a_session_of_its_own()
sandbox()
test_an_exchange_that_came_meanwhile_is_still_told_to_the_desk()
sandbox()
test_a_held_start_that_failed_after_its_post_was_sent_rolls_the_desk()
sandbox()
test_a_held_start_that_failed_before_any_post_leaves_the_desk_alone()
sandbox()
test_a_slow_held_start_is_given_up_and_the_desk_rolled_over()
print(
    "ok: the warm desk session with the held run (adopt, stop, restart, busy, unseen "
    "exchanges, failed and slow starts)"
)
