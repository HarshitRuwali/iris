"""Stop and hold: the relay's side of the contract with iris-listen.
Run: python3 -I services/iris-voice-relay/tests/test_stop_hold.py (from the repo root).

The listener writes SPOOL/.barge as `stop`, `hold` or `name` (empty = name), also while a
request is still working and she is silent. What must hold:

  - stop: every voice request in flight is cancelled (silent, speaking, in an approval
    question, with a held run, two in parallel, with its bridge line pending, with a
    background job): its Hermes run stopped, queued sentences, bridge line and the stream
    still arriving dropped, an open approval answered "no", the job cancelled, .pending
    released, exactly one "Iris (stopped)" post, nothing said, no follow window; what the
    run reports afterwards is neither said, posted nor remembered; a run with no token (a
    phone run) is left alone;
  - hold: speaking, the audio stops and the cut sentence, the queue and what still streams
    in are kept; silent, the reply is buffered when it arrives; "go on" speaks from the cut
    sentence; the timeout or any other request drops it and posts "Iris (held): ..."; a stop
    while held cancels;
  - legacy: an empty .barge is today's barge-in; a bare "stop" with nothing in flight keeps
    the music and lamp focus rules; "stop the music" is a command, not a stop;
  - IRIS_STOP_HOLD=0 turns all of it off.

Everything is faked: no Hermes, no audio, no background job runner.
"""

import importlib.util
import json
import os
import pathlib
import queue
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
intents = load("iris_intents")
LOGS = []
m.log = LOGS.append
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-stophold-test-"))


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


class Hermes:
    """A fake Hermes API. Each run has a feed the test pushes events into; a stop ends it
    as Hermes does (status cancelled, the stream closes)."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.posts, self.stops, self.approvals = [], [], []
        self.status, self.feeds = {}, {}
        self.slow_stop = False  # a stop that takes a while: the stream stays open
        self.on_post = None  # called while a POST /v1/runs is out
        self.fail_approval = False

    def __call__(self, method, path, body=None, timeout=30):
        if method == "POST" and path == "/v1/runs":
            rid = f"h{len(self.posts) + 1}"
            self.posts.append((rid, json.loads(json.dumps(body))))
            if self.on_post is not None:
                self.on_post()
            self.feeds[rid] = queue.Queue()
            self.status[rid] = {"status": "running", "output": ""}
            return {"run_id": rid}
        if method == "POST" and path.endswith("/stop"):
            rid = path.split("/")[3]
            self.stops.append(rid)
            self.status[rid] = {"status": "cancelled", "output": "stopped part way"}
            if not self.slow_stop:
                self.feeds[rid].put(None)
            return {"run_id": rid, "status": "stopping"}
        if method == "POST" and path.endswith("/approval"):
            if self.fail_approval:
                raise OSError("gateway unreachable")
            self.approvals.append((path.split("/")[3], body["choice"]))
            return {}
        if method == "GET":
            rid = path.rsplit("/", 1)[1]
            return self.status.get(rid, {"status": "completed", "output": ""})
        raise SystemExit(f"FAIL unexpected Hermes call {method} {path}")

    def say(self, rid, words):
        self.feeds[rid].put({"event": "message.delta", "delta": words})

    def end(self, rid, output):
        self.status[rid] = {"status": "completed", "output": output}
        self.feeds[rid].put({"event": "run.completed"})
        self.feeds[rid].put(None)


H = Hermes()


def fake_read_events(rid, events):
    feed = H.feeds[rid]
    while True:
        ev = feed.get()
        if ev is None:
            break
        events.put(ev)
    events.put({"event": "relay.stream_closed"})


m.api, m.read_events = H, fake_read_events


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


class FakeProc:
    """A player that plays until it is terminated, or for `seconds`."""

    def __init__(self, seconds=None):
        self.dead = threading.Event()
        self.terminated = False
        self.until = None if seconds is None else time.monotonic() + seconds

    def poll(self):
        if self.until is not None and time.monotonic() >= self.until:
            self.dead.set()
        return 0 if self.dead.is_set() else None

    def terminate(self):
        self.terminated = True
        self.dead.set()

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.dead.set()


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-stophold-sb-", dir=TMP))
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
        "IRIS_STOP_HOLD",
        "IRIS_HOLD_RESUME_S",
        "IRIS_BARGE_SETTLE_S",
    ):
        os.environ.pop(name, None)
    os.environ["IRIS_FAST"] = "0"  # most tests go straight to Hermes
    os.environ["IRIS_WARM_SESSION"] = "0"
    os.environ["IRIS_PARALLEL_HERMES"] = "1"
    os.environ["IRIS_MEMORY_URL"] = ""
    os.environ["IRIS_BRIDGE_LINE"] = "1"
    os.environ["IRIS_BRIDGE_AFTER_S"] = "0.15"
    m.speaker_silent = lambda: False


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


def new_relay(*streams):
    H.reset()
    r = m.Relay()
    r.watchers, r.threads, r.cancelled_jobs = [], [], []
    r.fast.post = FakePost(*streams)
    r.fast.weather = lambda: ""
    r.fast.sleep = lambda s: None
    r.fast.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn, daemon=True)),
        r.threads[-1].start(),
    )

    def runner(cmd, **kwargs):
        if cmd[-2:-1] == ["cancel"]:
            r.cancelled_jobs.append(cmd[-1])
            return types_done()
        raise SystemExit(f"FAIL real subprocess started: {cmd}")

    r.local.runner = runner
    del LOGS[:]
    return r


def types_done():
    return type("Done", (), {"returncode": 0, "stdout": b"", "stderr": b""})()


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


def kept(r):
    return [item[1] for item in r.voice._held]


def posts(r):
    return [p[0] for p in list(r.voice._posts.queue)]


def iris_posts(r):
    """The posts that are hers (not his words with the recording)."""
    return [p for p in posts(r) if p.startswith("Iris")]


SAID = "check the latest alert in the homelab"
SENTENCES = (
    "The first sentence of the reply is here. "
    "The second sentence of the reply is here. "
    "The third sentence of the reply is here. "
)
PARTS = [s.strip() for s in SENTENCES.split(". ") if s.strip()]
PARTS = [p if p.endswith(".") else p + "." for p in PARTS]


def start_run(r, said=SAID, origin="wake"):
    """A request that Hermes works on (no fast tier); returns its run id."""
    say_to(r, said, origin)
    wait_for(lambda: len(H.posts) >= 1 and r.runs, "the run")
    return H.posts[-1][0]


def barge_file(content):
    """Write .barge in one move, as the listener does. A speaker thread may be looking for it: between the
    creation of a file and its content it would read an empty one, which means a plain barge-in."""
    whole = m.BARGE.with_name(".barge-new")
    whole.write_text(content)
    os.replace(whole, m.BARGE)


def stop_file(word="stop"):
    barge_file(word + "\n")


def speak_one(r, proc, spoken=None):
    """Let the speaker take the next queued item and play it on the fake player `proc`."""

    def audio(text, clip):
        if spoken is not None:
            spoken.append(text)
        wav = TMP / f"clip-{time.monotonic_ns()}.wav"
        wav.write_bytes(b"")
        return str(wav), 0.0

    r.voice._audio = audio
    r.voice._run_player = lambda wav: r.voice._wait_playback(proc)
    t = threading.Thread(target=r.voice._speak_next, daemon=True)
    t.start()
    return t


def speaking_reply(r, rid):
    """Hermes streams three sentences; the speaker starts on the first. Returns (thread,
    proc, spoken)."""
    H.say(rid, SENTENCES)
    wait_for(lambda: len(queued(r)) >= 2, "the sentences to be queued")
    proc, spoken = FakeProc(), []
    t = speak_one(r, proc, spoken)
    wait_for(m.SPEAKING.exists, "the speaker to start")
    return t, proc, spoken


# ---- the phrases -----------------------------------------------------------------------------


def test_the_phrase_lists_are_the_contract():
    stop = [
        "stop",
        "Stop.",
        "stop it",
        "stop stop",
        "Iris, stop",
        "hey iris stop that please",
    ]
    for t in stop + [
        "That's enough",
        "never mind",
        "Nevermind!",
        "forget it",
        "be quiet",
        "SHUT UP",
    ]:
        check(intents.barge_phrase(t) == "stop", f"{t!r} is a stop")
    for t in [
        "wait",
        "hold on",
        "Iris, hold on",
        "one sec",
        "hang on please",
        "pause",
        "just a second",
    ]:
        check(intents.barge_phrase(t) == "hold", f"{t!r} is a hold")
    for t in [
        "go on",
        "continue",
        "carry on",
        "okay go on",
        "yes go on",
        "please continue",
    ]:
        check(intents.barge_phrase(t) == "resume", f"{t!r} is a resume")
    for t in [
        "stop the music",
        "stop, play some jazz instead",
        "wait, make it Tuesday",
        "cancel the timer",
        "hold on to this note",
        "what time is it",
        "",
        "go on and play it",
    ]:
        check(intents.barge_phrase(t) is None, f"{t!r} is neither")


# ---- .barge content --------------------------------------------------------------------------


def test_take_barge_reads_the_word_and_removes_the_file():
    r0 = new_relay()
    check(r0.voice.take_barge() is None, "no file, no barge")
    for content, want in [
        ("stop\n", "stop"),
        ("hold", "hold"),
        ("name", "name"),
        ("", "name"),
        ("nonsense", "name"),
        ("  STOP  ", "stop"),
    ]:
        m.BARGE.write_text(content)
        check(r0.voice.take_barge() == want, f"{content!r} reads as {want}")
        check(not m.BARGE.exists(), "the file is taken")
        check(not list(m.SPOOL.glob(".barge*")), "no leftover file")
    os.environ["IRIS_STOP_HOLD"] = "0"
    m.BARGE.write_text("stop\n")
    check(
        r0.voice.take_barge() == "name", "IRIS_STOP_HOLD=0: a stop is a plain barge-in"
    )


# ---- stop -------------------------------------------------------------------------------------


def test_stop_written_in_the_same_clock_tick_still_stops_the_run():
    # A file's modification time comes from the kernel's coarse clock and can read a few
    # milliseconds earlier than the request's time.time() birth although it was written after.
    r = new_relay()
    rid = start_run(r)
    stop_file()
    born = r.requests.active()[0].born
    os.utime(m.BARGE, (born - 0.004, born - 0.004))
    r.check_barge()
    join(r)
    check(H.stops == [rid], f"the run is stopped at Hermes: {H.stops}")


def test_stop_while_silent_kills_the_run_and_says_nothing():
    r = new_relay()
    rid = start_run(r)
    check(m.PENDING.exists(), "the request holds .pending while it works")
    stop_file()
    r.check_barge()
    join(r)
    check(H.stops == [rid], f"the run is stopped at Hermes: {H.stops}")
    check(r.runs == {} and r.requests.active() == [], f"{r.runs}")
    check(not m.PENDING.exists(), ".pending is released")
    check(posts(r) == ["Iris (stopped)"], f"one post: {posts(r)}")
    check(queued(r) == [] and not m.FOLLOW.exists(), "nothing said, no follow window")
    check(not m.BARGE.exists(), ".barge is consumed")
    # Hermes ends the run: whatever it reports is neither said, posted nor remembered
    wait_for(lambda: finished(r), "the watcher to end")
    check(posts(r) == ["Iris (stopped)"] and queued(r) == [], f"{posts(r)} {queued(r)}")
    check(r.history == [], f"nothing remembered: {r.history}")


def test_stop_while_speaking_cuts_the_audio_and_the_rest():
    r = new_relay()
    rid = start_run(r)
    t, proc, spoken = speaking_reply(r, rid)
    stop_file()
    t.join(5)
    check(not t.is_alive() and proc.terminated, "the audio was cut")
    check(H.stops == [rid], f"{H.stops}")
    check(
        queued(r) == [] and kept(r) == [], f"queued sentences are dropped: {queued(r)}"
    )
    check(
        posts(r) == ["Iris (stopped)"], f"no 'interrupted', one 'stopped': {posts(r)}"
    )
    check(
        not m.FOLLOW.exists() and not m.PENDING.exists(), "no follow window, no pending"
    )
    check(spoken == [PARTS[0]], f"only the first sentence started: {spoken}")
    # the rest of the reply that still streams in is not said
    H.say(rid, "A fourth sentence that arrives late. ")
    H.end(rid, SENTENCES + "A fourth sentence that arrives late.")
    wait_for(lambda: finished(r), "the watcher to end")
    check(queued(r) == [] and posts(r) == ["Iris (stopped)"], f"{queued(r)} {posts(r)}")


def test_stop_during_an_approval_question_denies_it():
    r = new_relay()
    rid = start_run(r)
    H.feeds[rid].put({"event": "approval.request", "description": "restart the router"})
    wait_for(lambda: r.questions, "the approval question")
    check(any("restart the router" in t for t in queued(r)), f"{queued(r)}")
    stop_file()
    r.check_barge()
    join(r)
    check(r.questions == [], "the question is closed")
    check(H.approvals == [(rid, "deny")], f"an approval counts as no: {H.approvals}")
    check(H.stops == [rid], f"{H.stops}")
    check(queued(r) == [], f"its prompt is not spoken: {queued(r)}")
    check(posts(r).count("Iris (stopped)") == 1, f"{posts(r)}")


def test_stop_with_a_held_run_stops_it_and_the_fast_tier_starts_nothing():
    os.environ["IRIS_FAST"] = "1"
    gate = threading.Event()
    r = new_relay(GatedStream(["=> hermes\n"], gate))
    r.on_session(SAID, pathlib.Path("/x.wav"), origin="wake")
    wait_for(lambda: len(H.posts) == 1, "the held run to start")
    check(len(r.held) == 1 and r.runs == {}, "the run is held, the fast tier decides")
    stop_file()
    r.check_barge()
    wait_for(lambda: H.stops == ["h1"], "the held run to be stopped")
    gate.set()  # the fast tier now says "hermes": the request is gone, nothing starts
    join(r)
    time.sleep(0.2)
    check(len(H.posts) == 1, f"no second run: {H.posts}")
    check(r.runs == {} and r.held == [] and queued(r) == [], f"{r.runs} {r.held}")
    check(not m.PENDING.exists(), ".pending released")
    check(posts(r) == ["Iris (stopped)"], f"{posts(r)}")


def test_stop_with_an_adopted_run_stops_the_adopted_run():
    os.environ["IRIS_FAST"] = "1"
    r = new_relay(FakeStream(["=> hermes\n"]))
    r.on_session(SAID, pathlib.Path("/x.wav"), origin="wake")
    join(r)
    wait_for(lambda: r.runs and not r.held, "the held run to be adopted")
    rid = H.posts[0][0]
    stop_file()
    r.check_barge()
    join(r)
    check(H.stops == [rid] and r.runs == {}, f"{H.stops} {r.runs}")
    wait_for(lambda: finished(r), "the watcher to end")
    check(posts(r) == ["Iris (stopped)"], f"{posts(r)}")


def test_stop_with_two_parallel_requests_cancels_both_with_one_post():
    r = new_relay()
    a = start_run(r, "check the first thing please")
    b = start_run(r, "look at the second thing for me")
    check(a != b and len(r.runs) == 2, f"{r.runs}")
    stop_file()
    r.check_barge()
    join(r)
    check(sorted(H.stops) == sorted([a, b]), f"{H.stops}")
    check(r.runs == {} and not m.PENDING.exists(), "both released")
    check(posts(r) == ["Iris (stopped)"], f"exactly one: {posts(r)}")
    wait_for(lambda: finished(r), "both watchers to end")


def test_stop_cancels_the_bridge_line():
    os.environ["IRIS_FAST"] = "1"
    line = "Looking at the latest alert."
    r = new_relay(FakeStream([f"=> hermes: {SAID} || say: {line}\n"]))
    H.slow_stop = (
        True  # Hermes takes a while to end the run: its watcher is still there
    )
    r.on_session(SAID, pathlib.Path("/x.wav"), origin="wake")
    join(r)
    wait_for(lambda: r.runs and not r.held, "the run")
    watcher = r.watchers[0]
    check(watcher.bridge_timer is not None, "the bridge timer is armed")
    stop_file()
    r.check_barge()
    join(r)
    time.sleep(0.4)  # well past IRIS_BRIDGE_AFTER_S
    check(
        line not in queued(r) and not any(l == "bridge line said" for l in LOGS),
        f"{LOGS}",
    )
    H.feeds["h1"].put(None)
    wait_for(lambda: finished(r), "the watcher to end")
    # a line that was already queued goes too
    r2 = new_relay(FakeStream([f"=> hermes: {SAID} || say: {line}\n"]))
    r2.on_session(SAID, pathlib.Path("/x.wav"), origin="wake")
    join(r2)
    wait_for(lambda: line in queued(r2), "the bridge line to be queued")
    stop_file()
    r2.check_barge()
    join(r2)
    check(queued(r2) == [], f"the queued bridge line is dropped: {queued(r2)}")
    wait_for(lambda: finished(r2), "the watcher to end")


def write_job(job_id, session, started, status="running"):
    jobs = pathlib.Path(os.environ["IRIS_BG_DIR"])
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / f"{job_id}.json").write_text(
        json.dumps(
            {
                "id": job_id,
                "title": "a job",
                "status": status,
                "session": session,
                "started_ts": started,
            }
        )
    )


def test_stop_cancels_the_background_jobs_the_request_started():
    r = new_relay()
    rid = start_run(r)
    session = H.posts[0][1]["session_id"]
    now = time.time()
    write_job("mine", session, now + 1)
    write_job("older-request-same-session", session, now - 600)
    write_job("someone-else", "iris-voice-other", now + 1)
    write_job("mine-but-done", session, now + 1, status="done")
    stop_file()
    r.check_barge()
    join(r)
    check(r.cancelled_jobs.count("mine") >= 1, f"{r.cancelled_jobs}")
    check(
        set(r.cancelled_jobs) == {"mine"},
        f"only this request's running job: {r.cancelled_jobs}",
    )
    check(H.stops == [rid], f"{H.stops}")
    wait_for(lambda: finished(r), "the watcher to end")


def test_a_run_with_no_token_is_left_alone():
    r = new_relay()
    rid = start_run(r)
    # a phone run: in `runs`, but no request of the desk (no PendingToken)
    r.runs["phone-1"] = {
        "session": "phone",
        "text": "hello",
        "seq": 99,
        "started": time.time(),
        "req": m.Utterance("hello", "phone"),
    }
    stop_file()
    r.check_barge()
    join(r)
    check(H.stops == [rid] and "phone-1" in r.runs, f"{H.stops} {list(r.runs)}")


def test_a_stop_phrase_session_cancels_and_is_not_a_request():
    r = new_relay()
    start_run(r)
    say_to(r, "Iris, stop")
    check(len(H.posts) == 1, "the stop phrase started no run")
    check(H.stops == ["h1"] and r.runs == {}, f"{H.stops}")
    check(posts(r) == ["Iris (stopped)"], f"no 'You:' line, one 'stopped': {posts(r)}")
    check(not m.PENDING.exists(), "its own claim is released too")
    wait_for(lambda: finished(r), "the watcher to end")


def test_a_stop_before_the_post_is_sent_sends_nothing():
    r = new_relay()
    req = m.Utterance("x", "wake", pend=r.pending.claim())
    r.requests.register(req)
    launch = m.Launch("starting-1", req, None, False, None, "", None)
    r.runs["starting-1"] = {
        "req": req,
        "starting": True,
        "session": "s",
        "seq": 1,
        "started": 0,
    }
    r.cancel_all()
    check("starting-1" in r.runs, "a reservation stays for send_launch to settle")
    r.send_launch(launch)
    check(H.posts == [] and r.runs == {}, f"nothing was sent: {H.posts} {r.runs}")


def test_stop_with_a_second_stop_is_harmless():
    r = new_relay()
    start_run(r)
    stop_file()
    r.check_barge()
    stop_file()
    r.check_barge()
    join(r)
    check(posts(r) == ["Iris (stopped)"], f"{posts(r)}")


# ---- hold -------------------------------------------------------------------------------------


def test_hold_while_speaking_keeps_the_cut_sentence_and_resume_speaks_from_it():
    r = new_relay()
    rid = start_run(r)
    t, proc, spoken = speaking_reply(r, rid)
    stop_file("hold")
    t.join(5)
    check(proc.terminated and not t.is_alive(), "the audio stopped")
    check(queued(r) == [], f"the queue is held, not spoken: {queued(r)}")
    check(kept(r)[0] == PARTS[0] and len(kept(r)) == len(PARTS), f"{kept(r)}")
    check(m.FOLLOW.exists(), "the follow window opens so go on needs no wake word")
    check(H.stops == [], "a hold stops nothing")
    check(m.PENDING.exists(), "the request is still in flight")
    check(posts(r) == [], f"nothing posted: {posts(r)}")
    # what still streams in is kept too (a fourth sentence is past the limit: the notice)
    H.say(rid, "A fourth sentence arrives while held. ")
    wait_for(lambda: len(kept(r)) == len(PARTS) + 1, "the late text to be kept")
    check(kept(r)[-1] == m.REST_NOTICE, f"{kept(r)}")
    say_to(r, "go on", origin="follow")
    check(r.voice.paused == {} and kept(r) == [], "resumed")
    check(queued(r) == PARTS + [m.REST_NOTICE], f"{queued(r)}")
    # and it is spoken from the cut sentence, in order, to the end
    for _ in range(len(PARTS) + 1):
        done = speak_one(r, FakeProc(0.0), spoken)
        done.join(5)
    check(spoken == [PARTS[0]] + PARTS + [m.REST_NOTICE], f"{spoken}")
    check(m.FOLLOW.exists(), "the window opens once the whole reply has been spoken")
    H.end(rid, SENTENCES + "A fourth sentence arrives while held.")
    wait_for(lambda: finished(r), "the run to end")
    check("Iris (held)" not in " ".join(posts(r)), f"{posts(r)}")


def test_hold_while_silent_buffers_the_reply_until_go_on():
    r = new_relay()
    rid = start_run(r)
    say_to(r, "hold on")
    check(r.voice.paused and m.FOLLOW.exists(), "paused, follow window open")
    check(len(H.posts) == 1 and H.stops == [], "no new run, nothing stopped")
    H.say(rid, SENTENCES)
    H.end(rid, SENTENCES)
    wait_for(lambda: finished(r), "the run to end")
    check(queued(r) == [], f"the reply is buffered, not spoken: {queued(r)}")
    check(kept(r) == PARTS, f"{kept(r)}")
    say_to(r, "continue", origin="follow")
    check(queued(r) == PARTS and r.voice.paused == {}, f"{queued(r)}")


def test_hold_then_timeout_drops_the_reply_and_posts_it():
    os.environ["IRIS_HOLD_RESUME_S"] = "0.2"
    r = new_relay()
    rid = start_run(r)
    t, _, _ = speaking_reply(r, rid)
    stop_file("hold")
    t.join(5)
    r.housekeeping(r.expire_hold)
    check(r.voice.paused != {}, "not yet")
    time.sleep(0.3)

    def expired():
        # a loaded host can deliver the held sentences late: keep running the serve loop's
        # housekeeping step until the hold is dropped, as the relay does every loop
        r.housekeeping(r.expire_hold)
        return r.voice.paused == {} and kept(r) == []

    wait_for(expired, "the held reply to be dropped")
    held = [p for p in posts(r) if p.startswith("Iris (held): ")]
    check(len(held) == 1 and all(x in held[0] for x in PARTS), f"{posts(r)}")
    check(queued(r) == [], "nothing is spoken")
    check(not m.PENDING.exists(), "the claim on .pending is released")
    # a resume phrase now is an ordinary request, and the late rest of the reply is not said
    H.say(rid, "A late sentence after the timeout. ")
    H.end(rid, SENTENCES + "A late sentence after the timeout.")
    wait_for(lambda: finished(r), "the run to end")
    check(queued(r) == [], f"{queued(r)}")


def test_hold_then_another_request_drops_the_held_reply():
    r = new_relay()
    rid = start_run(r)
    t, _, _ = speaking_reply(r, rid)
    stop_file("hold")
    t.join(5)
    say_to(r, "look at the second thing for me")
    check(r.voice.paused == {} and kept(r) == [], "the new request dropped the hold")
    check(any(p.startswith("Iris (held): ") for p in posts(r)), f"{posts(r)}")
    check(len(H.posts) == 2, "the new request runs")
    check("go on" not in " ".join(queued(r)), "")


def test_a_stop_while_held_cancels():
    r = new_relay()
    rid = start_run(r)
    t, _, _ = speaking_reply(r, rid)
    stop_file("hold")
    t.join(5)
    check(kept(r) != [], "held")
    stop_file()
    r.check_barge()
    join(r)
    check(H.stops == [rid] and kept(r) == [] and r.voice.paused == {}, f"{H.stops}")
    check(posts(r) == ["Iris (stopped)"], f"cancelled, not posted as held: {posts(r)}")
    check(not m.PENDING.exists(), "")


def test_a_go_on_with_nothing_held_is_an_ordinary_request():
    r = new_relay()
    say_to(r, "go on")
    check(len(H.posts) == 1, "it goes to Hermes like any request")


# ---- legacy and focus -------------------------------------------------------------------------


def name_barge(r, rid, content="name"):
    """Hermes streams, the speaker starts, and the listener writes a plain barge-in."""
    t, proc, _ = speaking_reply(r, rid)
    barge_file(content)
    t.join(5)
    check(proc.terminated and not t.is_alive(), "the audio stopped")
    return proc


def test_a_plain_barge_in_is_provisional_then_todays_barge_in():
    os.environ["IRIS_BARGE_SETTLE_S"] = "0.3"
    for content in ("", "name"):
        r = new_relay()
        rid = start_run(r)
        name_barge(r, rid, content)
        check(H.stops == [] and r.runs != {}, "the run goes on")
        check(posts(r) == [] and kept(r) != [], f"the rest waits: {posts(r)}")
        check(
            m.PENDING.exists() and r.requests.active(),
            "the request is not released yet",
        )
        time.sleep(0.4)
        r.housekeeping(r.expire_hold)
        check(posts(r) == ["Iris (interrupted)"], f"{posts(r)}")
        check(queued(r) == [] and kept(r) == [], "the rest of the reply is dropped")
        check(
            not m.PENDING.exists(), "released after the settle time, as a barge-in was"
        )
        check(not any(p.startswith("Iris (held)") for p in posts(r)), "no held post")
        H.end(rid, SENTENCES)
        wait_for(lambda r=r: finished(r), "the run to end")
        H.reset()


def test_a_stop_after_a_plain_barge_in_still_finds_the_run():
    """The listener writes name from the first partial and stop when the utterance ends,
    about half a second later."""
    r = new_relay()
    rid = start_run(r)
    name_barge(r, rid)
    time.sleep(0.4)
    stop_file()
    r.check_barge()
    join(r)
    check(H.stops == [rid], f"the run is stopped: {H.stops}")
    check(posts(r) == ["Iris (stopped)"], f"stopped, not interrupted: {posts(r)}")
    check(not m.PENDING.exists() and r.settling == set(), "released")
    wait_for(lambda: finished(r), "the watcher to end")


def test_a_hold_after_a_plain_barge_in_keeps_the_pause():
    os.environ["IRIS_BARGE_SETTLE_S"] = "0.3"
    r = new_relay()
    rid = start_run(r)
    name_barge(r, rid)
    time.sleep(0.2)
    stop_file("hold")
    r.check_barge()
    check(r.settling == set() and m.FOLLOW.exists(), "a hold now")
    time.sleep(0.4)  # past the settle time
    r.housekeeping(r.expire_hold)
    check(kept(r) != [] and posts(r) == [], f"still held: {posts(r)}")
    say_to(r, "go on", origin="follow")
    check(queued(r)[0] == PARTS[0], f"{queued(r)}")


def test_a_new_session_ends_a_plain_barge_in_as_interrupted():
    r = new_relay()
    rid = start_run(r)
    name_barge(r, rid)
    say_to(r, "look at the second thing for me")
    check(posts(r) == ["Iris (interrupted)"], f"{posts(r)}")
    check(r.settling == set() and kept(r) == [], "")
    check(rid and len(H.posts) == 2, "the new request runs")


def test_the_registry_keeps_a_request_until_its_run_has_ended():
    os.environ["IRIS_BARGE_SETTLE_S"] = "0.2"
    r = new_relay()
    rid = start_run(r)
    name_barge(r, rid)
    time.sleep(0.3)
    r.housekeeping(r.expire_hold)  # the barge-in is final: the token is released
    check(not m.PENDING.exists(), "released")
    check(len(r.requests.active()) == 1, "the run is still going: the flight stays")
    stop_file()
    r.check_barge()
    join(r)
    check(H.stops == [rid], f"a stop still reaches the run: {H.stops}")
    wait_for(lambda: finished(r), "the watcher to end")
    r.requests.sweep()
    check(r.requests.active() == [], "gone once the run ended")


def test_stop_and_hold_off_makes_every_barge_a_plain_one():
    os.environ["IRIS_STOP_HOLD"] = "0"
    r = new_relay()
    rid = start_run(r)
    t, _, _ = speaking_reply(r, rid)
    stop_file("stop")
    t.join(5)
    check(H.stops == [] and posts(r) == ["Iris (interrupted)"], f"{H.stops} {posts(r)}")
    say_to(r, "stop")  # the phrase is handled as before: not a cancel
    check(H.stops == [], f"{H.stops}")
    H.end(rid, SENTENCES)


def test_a_stop_with_nothing_in_flight_does_nothing():
    r = new_relay()
    stop_file()
    r.check_barge()
    check(posts(r) == [] and not m.BARGE.exists(), f"{posts(r)}")
    stop_file("hold")
    r.check_barge()
    check(r.voice.paused == {} and not m.BARGE.exists(), "no hold either")


def test_a_bare_stop_with_nothing_in_flight_keeps_the_focus_rules():
    r = new_relay()
    seen = []
    r.local.do_pause = lambda intent: seen.append("pause")
    r.local.do_stop_speech = lambda intent: seen.append("speech")
    r.focus.note("music")
    say_to(r, "stop")
    wait_for(lambda: seen, "the local command")
    check(seen == ["pause"], f"music focus: stop pauses: {seen}")
    check(posts(r).count("Iris (stopped)") == 0, f"{posts(r)}")
    del seen[:]
    r2 = new_relay()
    r2.local.do_pause = lambda intent: seen.append("pause")
    r2.local.do_stop_speech = lambda intent: seen.append("speech")
    say_to(r2, "stop")
    wait_for(lambda: seen, "the local command")
    check(seen == ["speech"], f"no focus: stop cuts speech: {seen}")


def test_stop_with_work_in_flight_wins_over_the_focus():
    r = new_relay()
    seen = []
    r.local.do_pause = lambda intent: seen.append("pause")
    r.focus.note("music")
    rid = start_run(r)
    say_to(r, "stop")
    check(
        seen == [] and H.stops == [rid],
        f"the run was cancelled, the music left: {seen} {H.stops}",
    )
    wait_for(lambda: finished(r), "the watcher to end")


def test_a_command_with_an_object_is_not_a_stop():
    r = new_relay()
    seen = []
    r.local.do_pause = lambda intent: seen.append("pause")
    start_run(r)
    say_to(r, "stop the music")
    wait_for(lambda: seen, "the local command")
    check(seen == ["pause"] and H.stops == [], f"{seen} {H.stops}")
    H.end("h1", "done")


def test_the_registry_knows_everything_a_request_started():
    r = new_relay()
    rid = start_run(r)
    flights = r.requests.active()
    check(len(flights) == 1 and flights[0].work, f"{flights}")
    with r.lock:
        parts = r.flight_parts({flights[0].token})
    check([k for k, _ in parts.runs] == [rid], f"{parts.runs}")
    check(parts.sessions == {H.posts[0][1]["session_id"]}, f"{parts.sessions}")
    check(flights[0].watchers and flights[0].streams, "watcher and stream are attached")
    H.end(rid, "All done.")
    wait_for(lambda: finished(r), "the run to end")
    check(
        flights[0].sessions == {H.posts[0][1]["session_id"]},
        f"the session of its run is kept on the flight: {flights[0].sessions}",
    )
    check(len(r.requests.active()) == 1, "the reply is not spoken yet: still in flight")
    flights[0].token.release()
    r.requests.sweep()
    check(r.requests.active() == [], "token released and run ended: the flight is gone")


def confirm_question(r, rid):
    """The run ends asking Yes or no?; the request is spoken and over, the question is open
    and its prompt has been said."""
    H.end(rid, "Shall I restart the thing? Yes or no?")
    wait_for(lambda: r.questions, "the confirm question")
    r.questions[0]["spoken_at"] = time.time()
    for token in list(r.pending.tokens):
        token.release()


def test_stop_or_wait_in_the_grace_after_a_yes_vetoes_it():
    for word in ("stop", "hold"):
        r = new_relay()
        rid = start_run(r)
        confirm_question(r, rid)
        say_to(r, "yes", origin="follow")
        check(r.pending_yes is not None, "the yes waits out its veto window")
        pend = r.pending_yes["pend"]
        stop_file(word)
        r.check_barge()
        join(r)
        check(r.pending_yes is None, f"{word}: the yes is gone")
        check(pend.closed and not m.PENDING.exists(), f"{word}: its claim is released")
        r.expire_questions()
        r.deliver_due_yes()
        time.sleep(0.1)
        check(len(H.posts) == 1, f"{word}: the action did not run: {len(H.posts)} runs")
        if word == "stop":
            check(posts(r).count("Iris (stopped)") == 1, f"{posts(r)}")
        H.reset()


def test_a_stop_finds_the_jobs_after_the_run_has_ended():
    r = new_relay()
    rid = start_run(r)
    session = H.posts[0][1]["session_id"]
    write_job("started-by-it", session, time.time() + 1)
    H.say(rid, "Started it. ")
    H.end(rid, "Started it.")
    wait_for(lambda: finished(r), "the run to end")
    check(queued(r) == ["Started it."], f"she is about to say it: {queued(r)}")
    stop_file()
    r.check_barge()
    join(r)
    check(
        r.cancelled_jobs == ["started-by-it"] * len(r.cancelled_jobs)
        and r.cancelled_jobs,
        f"{r.cancelled_jobs}",
    )
    check(posts(r)[-1] == "Iris (stopped)", f"{posts(r)}")


def test_go_on_after_fifteen_seconds_still_has_a_follow_window():
    r = new_relay()
    start_run(r)
    say_to(r, "hold on")
    m.FOLLOW.unlink(missing_ok=True)  # the listener's window ran out
    for token in r.voice.paused:
        r.voice.paused[token] -= 15
    r.follow_at = time.monotonic() - 15
    r.housekeeping(r.expire_hold)
    check(m.FOLLOW.exists(), "the window is opened again while a reply is held")
    check(r.voice.paused, "not dropped yet: 15 s is inside IRIS_HOLD_RESUME_S")
    m.FOLLOW.unlink()
    r.housekeeping(r.expire_hold)
    check(not m.FOLLOW.exists(), "not every pass")
    say_to(r, "go on", origin="follow")
    check(r.voice.paused == {}, "resumed")


def test_a_stopped_local_reply_posts_and_remembers_nothing():
    r = new_relay()
    req = m.Utterance("what time is it", "wake", pend=r.pending.claim())
    r.requests.register(req)
    req.pend.cancelled = True
    r.local.finish(req, "It is four.", time.monotonic())
    parts = [("what time is it", "It is four.", False)]
    r.local.finish_parts(req, time.monotonic(), parts, [])
    r.local.run_parts(
        [("what time is it", m.iris_intents.match("what time is it"))], req, 0
    )
    check(
        posts(r) == [] and queued(r) == [] and r.history == [],
        f"{posts(r)} {queued(r)}",
    )
    check(not m.PENDING.exists(), "released")


def test_a_stop_is_not_for_a_request_that_began_after_it():
    r = new_relay()
    start_run(r)
    stop_file()
    old = time.time() - 30
    os.utime(m.BARGE, (old, old))
    r.check_barge()
    join(r)
    check(H.stops == [] and r.runs, "the request began after the stop was said")
    # in the serve loop: the stop is taken before the session that came after it
    stop_file()
    flight_born = r.requests.active()[0].born
    os.utime(m.BARGE, (flight_born + 0.01, flight_born + 0.01))
    (m.SPOOL / "1.json").write_text(
        json.dumps({"text": "look at the second thing", "origin": "wake"})
    )
    time.sleep(0.05)
    r.serve_once()
    join(r)
    wait_for(lambda: len(H.posts) == 2, "the later request to start")
    check(H.stops == ["h1"], f"only the first request was stopped: {H.stops}")
    check(
        "h2" in H.feeds and "h2" not in H.stops and "h2" in {k for k in r.runs},
        f"{list(r.runs)}",
    )


def play_with_hook(r, token, hook):
    """The speaker takes an item and, while its audio is made, `hook` runs."""
    played = []
    owner = m.Mark()
    owner.pend = token
    r.voice.say("A sentence of hers.", 1, None, owner)

    def audio(text, clip):
        hook()
        wav = TMP / f"clip-{time.monotonic_ns()}.wav"
        wav.write_bytes(b"")
        return str(wav), 0.0

    r.voice._audio = audio
    r.voice._run_player = lambda wav: played.append(wav)
    r.voice._speak_next()
    return owner, played


def test_the_speaker_checks_again_before_playing_a_stopped_or_held_item():
    r = new_relay()
    token = r.pending.claim()
    owner, played = play_with_hook(r, token, lambda: setattr(token, "cancelled", True))
    check(
        played == [] and owner.played == 0, "a stopped request's sentence is not played"
    )
    check(not m.FOLLOW.exists(), "and opens no window")
    r = new_relay()
    token = r.pending.claim()
    owner, played = play_with_hook(r, token, lambda: r.voice.pause({token}))
    check(played == [] and owner.played == 0, "a held request's sentence is not played")
    check(kept(r) == ["A sentence of hers."], f"it is kept for the resume: {kept(r)}")


def test_a_hold_while_silent_suppresses_the_slow_notice_and_the_clips():
    os.environ["IRIS_WAIT_CLIPS"] = "1"
    m.RUN_DEADLINE_S, m.WORKING_AFTER_S = 0.2, 0.2
    try:
        for held in (False, True):
            r = new_relay()
            clips = []
            r.voice.play_working = lambda clips=clips: clips.append("on it")
            start_run(r)
            if held:
                say_to(r, "hold on")
            time.sleep(1.5)
            said = m.SLOW_NOTICE in queued(r) or clips
            check(
                bool(said) != held,
                f"held={held}: slow notice or clip said: {queued(r)} {clips}",
            )
            H.end("h1", "done")
            H.reset()
    finally:
        m.RUN_DEADLINE_S, m.WORKING_AFTER_S = 40, 3.5
        os.environ["IRIS_WAIT_CLIPS"] = "0"


def test_a_held_reply_is_posted_once():
    os.environ["IRIS_HOLD_RESUME_S"] = "0.2"
    # the run ends while held; the timeout posts the held text and no "Iris:" line
    r = new_relay()
    rid = start_run(r)
    say_to(r, "hold on")
    H.say(rid, SENTENCES)
    H.end(rid, SENTENCES)
    wait_for(lambda: finished(r), "the run to end")
    check(iris_posts(r) == [], f"nothing posted while held: {iris_posts(r)}")
    time.sleep(0.3)
    r.housekeeping(r.expire_hold)
    check(
        [p.split(":")[0] for p in iris_posts(r)] == ["Iris (held)"], f"{iris_posts(r)}"
    )
    # the timeout comes first, then the run ends: its whole reply is not posted again
    r = new_relay()
    rid = start_run(r)
    say_to(r, "hold on")
    H.say(rid, SENTENCES)
    wait_for(lambda: kept(r), "the held sentences")
    time.sleep(0.3)
    r.housekeeping(r.expire_hold)
    H.end(rid, SENTENCES)
    wait_for(lambda: finished(r), "the run to end")
    check(
        [p.split(":")[0] for p in iris_posts(r)] == ["Iris (held)"], f"{iris_posts(r)}"
    )
    # resumed: the reply is posted then, once
    os.environ["IRIS_HOLD_RESUME_S"] = "20"
    r = new_relay()
    rid = start_run(r)
    say_to(r, "hold on")
    H.end(rid, SENTENCES)
    wait_for(lambda: finished(r), "the run to end")
    say_to(r, "go on", origin="follow")
    check([p.split(":")[0] for p in iris_posts(r)] == ["Iris"], f"{iris_posts(r)}")


def test_a_run_whose_post_was_stopped_midway_is_stopped_at_hermes():
    r = new_relay()
    req = m.Utterance("x", "wake", pend=r.pending.claim())
    r.requests.register(req)
    r.runs["starting-1"] = {
        "req": req,
        "starting": True,
        "session": "s",
        "seq": 1,
        "started": 0,
    }
    launch = m.Launch("starting-1", req, None, False, None, "", None)
    r.cancel_all()  # the stop lands while the POST is out
    check(r.launch_done(launch, "h9", None, "s", 1) is None, "no watcher is started")
    check("starting-1" not in r.runs, "the reservation is freed")
    # and through send_launch: the stop comes during the POST itself
    r = new_relay()
    H.on_post = lambda: r.cancel_all()
    say_to(r, SAID)
    wait_for(lambda: H.stops == ["h1"], "the run to be stopped")
    check(r.runs == {} and r.watchers == [], f"{r.runs}")


def test_a_failed_approval_deny_is_not_a_second_failure():
    r = new_relay()
    rid = start_run(r)
    H.feeds[rid].put({"event": "approval.request", "description": "restart the router"})
    wait_for(lambda: r.questions, "the approval question")
    H.fail_approval = True
    stop_file()
    r.check_barge()
    join(r)
    check(not any("barge stop failed" in line for line in LOGS), f"{LOGS[-5:]}")
    check(posts(r).count("Iris (stopped)") == 1, f"{posts(r)}")
    check(any("approval deny failed" in line for line in LOGS), "logged by name")


def run(*tests):
    for test in tests:
        sandbox()
        try:
            test()
        finally:
            for feed in list(H.feeds.values()):  # no run outlives its test
                feed.put(None)
            time.sleep(0.05)


run(
    test_the_phrase_lists_are_the_contract,
    test_take_barge_reads_the_word_and_removes_the_file,
    test_stop_written_in_the_same_clock_tick_still_stops_the_run,
    test_stop_while_silent_kills_the_run_and_says_nothing,
    test_stop_while_speaking_cuts_the_audio_and_the_rest,
    test_stop_during_an_approval_question_denies_it,
    test_stop_with_a_held_run_stops_it_and_the_fast_tier_starts_nothing,
    test_stop_with_an_adopted_run_stops_the_adopted_run,
    test_stop_with_two_parallel_requests_cancels_both_with_one_post,
    test_stop_cancels_the_bridge_line,
    test_stop_cancels_the_background_jobs_the_request_started,
    test_a_run_with_no_token_is_left_alone,
    test_a_stop_phrase_session_cancels_and_is_not_a_request,
    test_a_stop_before_the_post_is_sent_sends_nothing,
    test_stop_with_a_second_stop_is_harmless,
    test_hold_while_speaking_keeps_the_cut_sentence_and_resume_speaks_from_it,
    test_hold_while_silent_buffers_the_reply_until_go_on,
    test_hold_then_timeout_drops_the_reply_and_posts_it,
    test_hold_then_another_request_drops_the_held_reply,
    test_a_stop_while_held_cancels,
    test_a_go_on_with_nothing_held_is_an_ordinary_request,
    test_a_plain_barge_in_is_provisional_then_todays_barge_in,
    test_a_stop_after_a_plain_barge_in_still_finds_the_run,
    test_a_hold_after_a_plain_barge_in_keeps_the_pause,
    test_a_new_session_ends_a_plain_barge_in_as_interrupted,
    test_the_registry_keeps_a_request_until_its_run_has_ended,
    test_stop_or_wait_in_the_grace_after_a_yes_vetoes_it,
    test_a_stop_finds_the_jobs_after_the_run_has_ended,
    test_go_on_after_fifteen_seconds_still_has_a_follow_window,
    test_a_stopped_local_reply_posts_and_remembers_nothing,
    test_a_stop_is_not_for_a_request_that_began_after_it,
    test_the_speaker_checks_again_before_playing_a_stopped_or_held_item,
    test_a_hold_while_silent_suppresses_the_slow_notice_and_the_clips,
    test_a_held_reply_is_posted_once,
    test_a_run_whose_post_was_stopped_midway_is_stopped_at_hermes,
    test_a_failed_approval_deny_is_not_a_second_failure,
    test_stop_and_hold_off_makes_every_barge_a_plain_one,
    test_a_stop_with_nothing_in_flight_does_nothing,
    test_a_bare_stop_with_nothing_in_flight_keeps_the_focus_rules,
    test_stop_with_work_in_flight_wins_over_the_focus,
    test_a_command_with_an_object_is_not_a_stop,
    test_the_registry_knows_everything_a_request_started,
)
print(
    "ok: stop and hold (phrases, .barge words, stop in every state, hold and resume, "
    "timeout, legacy barge, focus rules, registry)"
)
