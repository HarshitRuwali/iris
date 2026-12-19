"""No call that can block on the network or on a child process runs under Relay.lock.
Run: python3 -I services/iris-voice-relay/tests/test_lock_io.py (from the repo root).

The relay lock guards the run registry, the pending requests, the history and the open
questions, and the speaker takes it for every item it is about to say. A gateway that is slow
or restarting must not hold it: starting a run reserves its slot under the lock and POSTs after
the lock is released, an approval answer is decided under the lock and POSTed after it, the
music probe and the background report (file reads, a process for a dead worker) run before
the lock is taken. The gateway is a fake whose POST can block on an event; the real Relay,
Voice queue and RunWatcher run; the speaker thread is not started, the test takes its turns
itself (Voice._next_item, which is where it takes the lock). Every `api` call, process start
and job-file read is recorded with whether the calling thread held the relay lock.
"""

import atexit
import importlib.util
import itertools
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error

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
RECORD = []  # (scenario, kind, what, lock held by the calling thread)
SCENARIO = ["-"]
RELAY = [None]  # the relay under test: the recorders ask its lock
REAL_POPEN = subprocess.Popen
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-lock-io-test-"))
atexit.register(shutil.rmtree, TMP, True)
COUNTER = itertools.count(1)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    os.environ["IRIS_FAST"] = "0"  # no fast tier: a request goes straight to Hermes
    m.SPOOL, m.NOTES = TMP / "spool", TMP / "notes"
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
    os.environ["IRIS_BG_DIR"] = str(TMP / "background")
    os.environ["IRIS_PARALLEL_HERMES"] = "0"


class Tracked:
    """The relay's lock with a record of which thread holds it, whatever it is made of."""

    def __init__(self, inner):
        self.inner, self.owner = inner, None

    def acquire(self, blocking=True, timeout=-1):
        got = self.inner.acquire(blocking, timeout)
        if got:
            self.owner = threading.get_ident()
        return got

    def release(self):
        self.owner = None
        self.inner.release()

    def __enter__(self):
        self.inner.__enter__()
        self.owner = threading.get_ident()
        return self

    def __exit__(self, *exc):
        self.owner = None
        return self.inner.__exit__(*exc)

    def locked(self):
        return self.inner.locked()

    def held_here(self):
        return self.owner == threading.get_ident()

    def __getattr__(self, name):  # later(), and whatever else the wrapped lock has
        return getattr(self.inner, name)


def record(kind, what):
    relay = RELAY[0]
    RECORD.append((SCENARIO[0], kind, what, bool(relay and relay.lock.held_here())))


class Gateway:
    """A fake Hermes gateway. POST /v1/runs starts run h1, h2, ...; with `hold_posts` it
    waits for `post_gate` (and then fails `fail_posts` times). POST .../approval records
    (run id, choice), waits for `approval_gate` with `hold_approvals`, and raises
    `approval_error` when set. GET answers `status` (default: completed, "Done.")."""

    def __init__(self):
        self.cv = threading.Condition()
        self.reset()

    def reset(self):
        self.posts, self.approvals, self.stops = [], [], []
        self.status = {}
        self.fail_posts = 0
        self.hold_posts = self.hold_approvals = False
        self.post_gate, self.approval_gate = threading.Event(), threading.Event()
        self.in_flight = self.max_in_flight = self.approvals_in = 0
        self.approval_error = None

    def __call__(self, method, path, body=None, timeout=30):
        record("api", f"{method} {path}")
        if method == "POST" and path == "/v1/runs":
            return self.start(body)
        if method == "POST" and path.endswith("/approval"):
            return self.approve(path.split("/")[3], body["choice"])
        if method == "POST" and path.endswith("/stop"):
            self.stops.append(path.split("/")[3])
            return {"status": "stopping"}
        if method == "GET":
            rid = path.rsplit("/", 1)[1]
            return self.status.get(rid, {"status": "completed", "output": "Done."})
        raise SystemExit(f"FAIL unexpected gateway call {method} {path}")

    def start(self, body):
        with self.cv:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.cv.notify_all()
        try:
            if self.hold_posts and not self.post_gate.wait(10):
                raise OSError("the test never opened the gate")
            with self.cv:
                if self.fail_posts:
                    self.fail_posts -= 1
                    raise urllib.error.URLError("hermes down")
                rid = f"h{len(self.posts) + 1}"
                self.posts.append((rid, dict(body)))
            return {"run_id": rid}
        finally:
            with self.cv:
                self.in_flight -= 1
                self.cv.notify_all()

    def approve(self, rid, choice):
        with self.cv:
            self.approvals_in += 1
            self.cv.notify_all()
        if self.hold_approvals and not self.approval_gate.wait(10):
            raise OSError("the test never opened the approval gate")
        if self.approval_error:
            raise self.approval_error
        self.approvals.append((rid, choice))
        return {}

    def wait(self, cond, what, seconds=5):
        with self.cv:
            ok = self.cv.wait_for(cond, seconds)
        check(ok, f"timed out waiting for {what}")


GW = Gateway()


def api(method, path, body=None, timeout=30):
    return GW(method, path, body, timeout)


def fake_read_events(rid, events):
    events.put({"event": "relay.stream_closed"})


m.api, m.read_events = api, fake_read_events


def recording_runner(cmd, **kwargs):
    record("subprocess", " ".join(str(c) for c in cmd))
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


REAL_READ_JOBS = m.read_jobs


def recording_read_jobs(directory):
    record("read_jobs", str(directory))
    return REAL_READ_JOBS(directory)


m.read_jobs = recording_read_jobs

REAL_EXPORT_DIALOG = m.export_dialog


def recording_export_dialog(exchanges, now=None):
    record("file", "dialog.json")  # the conversation file for iris-judge
    return REAL_EXPORT_DIALOG(exchanges, now)


m.export_dialog = recording_export_dialog
os.environ["IRIS_DIALOG_FILE"] = str(TMP / "dialog.json")


def new_relay():
    GW.reset()
    r = m.Relay()
    r.lock = Tracked(r.lock)
    RELAY[0] = r
    r.dispatched = []
    r.local.dispatch = lambda intent, req, started: r.dispatched.append(intent.name)
    r.local.runner = recording_runner
    del LOGS[:]
    return r


def spool(text, origin="wake", **extra):
    """Put a session json and its recording in the spool as the listener does; returns the
    json's path."""
    name = f"{next(COUNTER)}"
    job = m.SPOOL / f"{name}.json"
    job.write_text(
        json.dumps({"text": text, "audio": f"{name}.wav", "origin": origin, **extra})
    )
    (m.SPOOL / f"{name}.wav").write_bytes(b"RIFF")
    return job


def take(r, text, origin="wake", **extra):
    r.take_job(spool(text, origin, **extra))


def announce(r, text):
    job = m.SPOOL / f"{next(COUNTER)}.json"
    job.write_text(json.dumps({"announce": text}))
    r.take_job(job)


def spawn(fn):
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    return t


def bounded(fn, what, seconds=3):
    """fn()'s result, which must come back within `seconds` while the gateway is stuck."""
    box = []

    def run():
        try:
            box.append(fn())
        except BaseException as e:  # noqa: BLE001  # reported by the check below
            box.append(e)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    check(not t.is_alive(), f"{what} blocked behind the gateway")
    check(not isinstance(box[0], BaseException), f"{what} raised {box[0]!r}")
    return box[0]


def wait_for(cond, what, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise SystemExit(f"FAIL timed out waiting for {what}")


def settle(r):
    """Every run has ended (its watcher finished and freed the slot)."""
    wait_for(lambda: not r.runs and not r.waiting, "the runs to end")


def said(r):
    return [item[1] for item in list(r.voice._q)]


QUESTION = "what is the capital of france"


# ---- (a) the reviewer's scenario --------------------------------------------------------


def test_nothing_waits_for_a_slow_gateway():
    r = new_relay()
    GW.hold_posts = True
    first = spawn(lambda: take(r, QUESTION))
    GW.wait(lambda: GW.in_flight == 1, "the first POST to be in flight")
    check(len(r.runs) == 1 and r.slots_used() == 1, f"slot not reserved: {r.runs}")
    # the speaker takes the lock for every item it is about to say
    active = bounded(r.active_runs, "the speaker's active_runs()")
    check(len(active) == 1, f"the reserved run is not counted: {active}")
    # a timer fires and the speaker takes its announcement
    r.timers.add(0.05, "tea")
    wait_for(lambda: "Reminder: tea." in said(r), "the reminder to fire")
    item = bounded(r.voice._next_item, "the speaker taking a timer's announcement")
    check(item is not None and item[0] == 0, f"the speaker took {item}")
    # an announcement from the spool
    bounded(lambda: announce(r, "Dinner is ready."), "taking an announcement")
    check("Dinner is ready." in said(r), f"not queued to be said: {said(r)}")
    # a second spool session is taken (a local command, which needs the lock)
    bounded(lambda: take(r, "pause the music"), "taking a second spool session")
    check(r.dispatched == ["pause"], f"the second session did not run: {r.dispatched}")
    GW.post_gate.set()
    first.join(5)
    check(not first.is_alive(), "the first session never finished")
    check(len(GW.posts) == 1, f"{len(GW.posts)} POSTs for one request")
    settle(r)
    check(not r.runs and r.slots_used() == 0, f"left in the registry: {r.runs}")


def test_a_started_run_replaces_its_reservation():
    r = new_relay()
    GW.hold_posts = True
    first = spawn(lambda: take(r, QUESTION))
    GW.wait(lambda: GW.in_flight == 1, "the POST to be in flight")
    reserved = dict(r.runs)
    check(len(reserved) == 1, f"{reserved}")
    GW.post_gate.set()
    first.join(5)
    wait_for(lambda: "h1" in r.runs or not r.runs, "the run to register")
    (entry,) = reserved.values()
    check(entry["text"] == QUESTION and entry["seq"] == 1, f"{entry}")
    check(any(line.startswith("run h1 (1 in parallel)") for line in LOGS), f"{LOGS}")
    settle(r)


# ---- (b) a stop in the gap ---------------------------------------------------------------


def test_a_stop_in_the_gap_neither_loses_nor_cancels_the_run():
    r = new_relay()
    GW.hold_posts = True
    first = spawn(lambda: take(r, QUESTION))
    GW.wait(lambda: GW.in_flight == 1, "the POST to be in flight")
    m.SPEAKING.touch()
    r.voice.stop()  # a barge-in while she speaks
    check(m.BARGE.exists(), "the barge-in did not register")
    m.BARGE.unlink()
    m.SPEAKING.unlink()
    bounded(lambda: take(r, "stop the music"), "a spoken stop")
    check(len(r.runs) == 1, f"the reservation was lost: {r.runs}")
    check(GW.stops == [], f"a stop cancelled the run: {GW.stops}")
    GW.post_gate.set()
    first.join(5)
    check([rid for rid, _ in GW.posts] == ["h1"], f"{GW.posts}")
    check(r.dispatched == ["pause"], f"the stop was not taken: {r.dispatched}")
    settle(r)  # the run watched, ended and handed its reply on as any other
    wait_for(
        lambda: any(x.startswith("latency:") for x in LOGS), "the reply's latency line"
    )


# ---- (c) the POST fails ------------------------------------------------------------------


def test_a_failed_post_frees_the_slot_and_is_said_once():
    saved, m.MAX_PARALLEL = m.MAX_PARALLEL, 1
    try:
        r = new_relay()
        GW.hold_posts, GW.fail_posts = True, 1
        first = spawn(lambda: take(r, QUESTION))
        GW.wait(lambda: GW.in_flight == 1, "the POST to be in flight")
        bounded(lambda: take(r, "who wrote hamlet"), "a request in the gap")
        check(len(r.waiting) == 1, f"the second request did not queue: {r.waiting}")
        GW.post_gate.set()
        first.join(5)
        check(not first.is_alive(), "the failing session never finished")
        failures = [t for t in said(r) if t == m.FAILED_AT_HERMES]
        check(len(failures) == 1, f"gateway error said {len(failures)} times")
        wait_for(lambda: len(GW.posts) == 1, "the queued request to start")
        check(GW.posts[0][1]["input"].endswith("who wrote hamlet"), f"{GW.posts}")
        settle(r)
        check(r.slots_used() == 0, "a slot was kept")
    finally:
        m.MAX_PARALLEL = saved


def test_a_failed_post_leaves_nothing_reserved():
    r = new_relay()
    GW.fail_posts = 1
    take(r, QUESTION)
    check(r.runs == {} and r.slots_used() == 0, f"a slot was kept: {r.runs}")
    check(said(r).count(m.FAILED_AT_HERMES) == 1, f"{said(r)}")


# ---- (d) the parallel limit --------------------------------------------------------------


def test_reservations_count_against_the_parallel_limit():
    saved, m.MAX_PARALLEL = m.MAX_PARALLEL, 2
    try:
        r = new_relay()
        GW.hold_posts = True
        start = threading.Barrier(3)

        def race(text):
            start.wait(5)
            take(r, text)

        racers = [spawn(lambda t=t: race(t)) for t in ("one", "two", "three")]
        GW.wait(lambda: GW.in_flight == 2, "two POSTs to be in flight")
        wait_for(lambda: len(r.waiting) == 1, "the third request to queue")
        check(r.slots_used() == 2, f"{r.slots_used()} slots")
        GW.post_gate.set()
        for t in racers:
            t.join(5)
        wait_for(lambda: len(GW.posts) == 3, "all three requests to start")
        check(GW.max_in_flight == 2, f"{GW.max_in_flight} POSTs at once")
        settle(r)
    finally:
        m.MAX_PARALLEL = saved


# ---- (e) an approval answered twice ------------------------------------------------------


def approval(r, rid="h9", queued=True):
    """An approval question the speaker has put; `queued` leaves it in the relay's list (an
    answer from a session pops it first, a direct apply_answer is given one that is out)."""
    q = m.new_question(
        "approval", rid, "sess", "Hermes needs your approval. Yes or no?"
    )
    q["spoken_at"], q["announced"] = time.time(), True
    if queued:
        with r.lock:
            r.questions.append(q)
    return q


def test_an_approval_answered_twice_sends_one_post():
    r = new_relay()
    GW.hold_approvals = True
    q = approval(r, queued=False)

    def answer():
        with r.lock:
            r.apply_answer(q, "yes")

    first = spawn(answer)
    GW.wait(lambda: GW.approvals_in == 1, "the approval POST to be in flight")
    bounded(answer, "the second answer")  # decided under the lock, sends nothing
    GW.approval_gate.set()
    first.join(5)
    check(GW.approvals == [("h9", "once")], f"{GW.approvals}")


def test_a_second_spoken_answer_in_the_gap_sends_nothing_more():
    r = new_relay()
    GW.hold_approvals = True
    approval(r)
    first = spawn(lambda: take(r, "no"))
    GW.wait(lambda: GW.approvals_in == 1, "the approval POST to be in flight")
    bounded(lambda: take(r, "no"), "the second no")
    GW.approval_gate.set()
    first.join(5)
    check(GW.approvals == [("h9", "deny")], f"{GW.approvals}")
    wait_for(lambda: len(GW.posts) == 1, "the second no to go on as a request")
    settle(r)


def test_a_refused_yes_asks_again_and_is_sent_again():
    r = new_relay()
    q = approval(r, queued=False)
    GW.approval_error = urllib.error.HTTPError("u", 500, "boom", {}, None)
    with r.lock:
        r.apply_answer(q, "yes")
    check(r.questions == [q] and not q["closed"], "the question was not reopened")
    check(m.APPROVAL_FAILED in said(r), f"{said(r)}")
    GW.approval_error = None
    with r.lock:
        r.apply_answer(q, "yes")
    check(GW.approvals == [("h9", "once")], f"{GW.approvals}")


# ---- (f) the structure: nothing blocks under the lock ------------------------------------


def scenario_launch():
    r = new_relay()
    take(r, QUESTION)
    settle(r)


def scenario_queue_and_drain():
    saved, m.MAX_PARALLEL = m.MAX_PARALLEL, 1
    try:
        r = new_relay()
        take(r, "one")
        take(r, "two")
        wait_for(lambda: len(GW.posts) == 2, "the queued request to start")
        settle(r)
    finally:
        m.MAX_PARALLEL = saved


def scenario_lookup_retry():
    r = new_relay()
    GW.status["h1"] = {"status": "failed", "output": ""}
    req = m.Utterance("who wrote hamlet", "wake", None, None, time.time())
    with r.lock:
        r.start_run(req, fast=False, model="claude-haiku-5-5")
    wait_for(lambda: len(GW.posts) == 2, "the retry on the default model")
    settle(r)


def scenario_approvals():
    r = new_relay()
    approval(r, "a1")
    with r.lock:
        r.answer_question("no")
    lapsed = approval(r, "a2")
    lapsed["spoken_at"] = time.time() - m.YESNO_LAPSE_S - 5
    r.lapse_questions()
    check(lapsed["closed"], "the lapsed question is still open")
    waiting = approval(r, "a3")
    with r.lock:
        r.answer_question("yes")  # a "yes" waits out its grace window
        r.pending_yes["due"] = 0
    check(waiting["closed"], "the answered question is still open")
    r.flush_pending()
    GW.approval_error = urllib.error.HTTPError("u", 500, "boom", {}, None)
    with r.lock:
        r.apply_answer(approval(r, "a4", queued=False), "yes")
    want = [("a1", "deny"), ("a2", "deny"), ("a3", "once")]
    check(sorted(GW.approvals) == want, f"{GW.approvals}")


def scenario_confirm_run():
    r = new_relay()
    q = m.new_question("confirm", "-", "sess-1", "Shall I? Yes or no?")
    q["spoken_at"] = time.time()
    with r.lock:
        r.questions.append(q)
        r.answer_question("yes")
        r.pending_yes["due"] = 0
    r.flush_pending()
    wait_for(lambda: len(GW.posts) == 1, "the confirm run to start")
    check(GW.posts[0][1]["session_id"] == "sess-1", f"{GW.posts}")
    settle(r)


def scenario_held_run():
    os.environ["IRIS_PARALLEL_HERMES"] = "1"
    try:
        r = new_relay()
        req = m.Utterance("what is the weather", "wake", None, None, time.time())
        with r.lock:
            req = r.hold_run(req)
        wait_for(lambda: len(GW.posts) == 1, "the held run to start")
        check(r.adopt_held(req), "the held run was not adopted")
        other = m.Utterance("who wrote hamlet", "wake", None, None, time.time())
        with r.lock:
            other = r.hold_run(other)
        wait_for(lambda: len(GW.posts) == 2, "the second held run to start")
        check(r.stop_held(other), "the second held run was not stopped")
        wait_for(lambda: GW.stops == ["h2"], "the stop to reach the gateway")
        settle(r)
    finally:
        os.environ["IRIS_PARALLEL_HERMES"] = "0"


def scenario_background_report():
    folder = pathlib.Path(os.environ["IRIS_BG_DIR"])
    folder.mkdir(exist_ok=True)
    gone = REAL_POPEN([sys.executable, "-I", "-c", "pass"])
    gone.wait()  # reaped: its pid is a dead worker's
    job = {
        "id": "dead1",
        "kind": "helper",
        "title": "Energy research",
        "status": "running",
        "started_ts": time.time() - 7200,
        "pid": gone.pid,
        "deliver": True,
    }
    (folder / "dead1.json").write_text(json.dumps(job))
    r = new_relay()
    started = []

    def popen(cmd, *args, **kwargs):  # no process is started
        record("subprocess", "Popen " + " ".join(map(str, cmd)))
        started.append(cmd)

    subprocess.Popen = popen
    try:
        take(r, QUESTION)
        settle(r)
    finally:
        subprocess.Popen = REAL_POPEN
    check(len(started) == 1, f"the dead worker's delivery started {len(started)} times")
    check(any("stopped without a result" in t for t in said(r)), f"{said(r)}")
    (folder / "dead1.json").unlink()


def scenario_music_probe():
    r = new_relay()
    take(r, "Ski the song.")  # a bent skip: Soloist is asked whether music plays


SCENARIOS = {
    "launch": (scenario_launch, "api"),
    "queue": (scenario_queue_and_drain, "api"),
    "retry": (scenario_lookup_retry, "api"),
    "approvals": (scenario_approvals, "api"),
    "confirm": (scenario_confirm_run, "api"),
    "held": (scenario_held_run, "api"),
    "background": (scenario_background_report, "read_jobs"),
    "probe": (scenario_music_probe, "subprocess"),
}


def test_nothing_that_can_block_runs_under_the_relay_lock():
    for name, (run, kind) in SCENARIOS.items():
        SCENARIO[0] = name
        run()
        seen = [rec for rec in RECORD if rec[0] == name and rec[1] == kind]
        check(seen, f"{name}: no {kind} call was recorded, the scenario tests nothing")
    SCENARIO[0] = "-"
    check(
        any(rec[1] == "subprocess" and "Popen" in rec[2] for rec in RECORD),
        "the dead worker's delivery process was never started",
    )
    check(
        any(rec[1] == "file" for rec in RECORD),
        "the conversation file was never written, the lock check covers nothing",
    )
    held = [rec for rec in RECORD if rec[3]]
    check(not held, f"blocking calls made with the relay lock held: {held}")


sandbox()
test_nothing_waits_for_a_slow_gateway()
test_a_started_run_replaces_its_reservation()
test_a_stop_in_the_gap_neither_loses_nor_cancels_the_run()
test_a_failed_post_frees_the_slot_and_is_said_once()
test_a_failed_post_leaves_nothing_reserved()
test_reservations_count_against_the_parallel_limit()
test_an_approval_answered_twice_sends_one_post()
test_a_second_spoken_answer_in_the_gap_sends_nothing_more()
test_a_refused_yes_asks_again_and_is_sent_again()
test_nothing_that_can_block_runs_under_the_relay_lock()
print("ok")
