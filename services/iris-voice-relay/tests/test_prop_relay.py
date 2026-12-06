"""State-machine properties of the relay's runs, held runs, approvals and background notes.
Run: python3 -I services/iris-voice-relay/tests/test_prop_relay.py (from the repo root).

A generated sequence of events (a request, a run finishing, a failing gateway, a background
job ending, a held run landing and being adopted or stopped, an approval answered and the
gateway refusing it) is applied to the real Relay, one event at a time, on one thread. There
is no race to depend on: the work the relay defers until its lock is released runs when the
lock is released, a held run's start thread is a queue the test empties in the order it
chooses, and the gateway is a fake that decides each reply and, for the "second answer
arrives mid-POST" schedule, answers again from inside the POST. After every event:

  the lock is free       no gateway call, job-file read or process runs with Relay.lock held
  queued work            work queued under the lock runs once, after its release, never under
                         it; the first error is raised, but never in place of the block's own
  no slot leaks          no reservation is left, runs and held runs never exceed MAX_PARALLEL
  nobody is stranded     a queued request waits only while every slot is busy; once every run
                         has finished nothing is queued, held or reserved, and each request
                         started once, failed once or was dropped, never twice
  the time is known      every run's body carries the time now, so the time needs no tool
  a note is told once    an ended background job is marked mentioned exactly when a run that
                         carries its note reached Hermes: never by a held run that was stopped
  approvals              one POST per answer; a refusal is said; a 4xx leaves the question
                         closed, a 5xx on a yes asks it again; a failure is said by its kind
"""

import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import urllib.error

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import prop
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
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-prop-relay-"))
LIMIT = 2  # MAX_PARALLEL while the properties run: small, so every queue fills


class NoWatcher:
    """A run's watcher without a thread: the test finishes runs itself."""

    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


m.RunWatcher = NoWatcher
m.read_events = lambda rid, events: None
m.MAX_PARALLEL = LIMIT


class Gateway:
    """A fake Hermes gateway that records every call and whether the relay lock was held."""

    def __init__(self):
        self.world = None

    def reset(self, world):
        self.world = world
        self.posts = []  # (run id, body) of the runs it started
        self.stops = []
        self.approvals = []  # (run id, choice)
        self.calls = []  # (kind, relay lock held)
        self.fail_posts = 0
        self.approval_replies = []  # "ok", an HTTP status, or "net": the next replies
        self.on_approval = None  # called inside the approval POST (a second answer)

    def held(self):
        return self.world.relay.lock.held_here()

    def __call__(self, method, path, body=None, timeout=30):
        self.calls.append((f"api {method} {path}", self.held()))
        if method == "POST" and path == "/v1/runs":
            if self.fail_posts:
                self.fail_posts -= 1
                raise urllib.error.URLError("hermes down")
            rid = f"h{len(self.posts) + 1}"
            self.posts.append((rid, json.loads(json.dumps(body))))
            return {"run_id": rid}
        if method == "POST" and path.endswith("/stop"):
            self.stops.append(path.split("/")[3])
            return {"status": "stopping"}
        if method == "POST" and path.endswith("/approval"):
            return self.approval(path.split("/")[3], body["choice"])
        raise SystemExit(f"FAIL unexpected gateway call {method} {path}")

    def approval(self, rid, choice):
        self.approvals.append((rid, choice))
        if self.on_approval:
            hook, self.on_approval = self.on_approval, None
            hook()
        reply = self.approval_replies.pop(0) if self.approval_replies else "ok"
        if reply == "net":
            raise urllib.error.URLError("unreachable")
        if reply != "ok":
            raise urllib.error.HTTPError("u", reply, "refused", {}, None)
        return {}


GW = Gateway()
m.api = GW
REAL_READ_JOBS = m.read_jobs


def recording_read_jobs(directory):
    GW.calls.append(("read_jobs", GW.world.relay.lock.held_here()))
    return REAL_READ_JOBS(directory)


m.read_jobs = recording_read_jobs


class World:
    """One relay, the gateway, the deferred threads and the bookkeeping of the run."""

    def __init__(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="w-", dir=TMP))
        for name in ("spool", "notes", "background"):
            (self.dir / name).mkdir()
        m.SPOOL, m.NOTES = self.dir / "spool", self.dir / "notes"
        (m.ARM, m.SPEAKING, m.BARGE, m.MIC_SILENT, m.FOLLOW, m.DUCK, m.PENDING) = (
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
        os.environ["IRIS_BG_DIR"] = str(self.dir / "background")
        os.environ["IRIS_PARALLEL_HERMES"] = "1"
        os.environ["IRIS_FAST"] = "0"
        self.relay = r = m.Relay()
        GW.reset(self)
        r.local.runner = self.runner
        r.thunks = []
        r.fast.spawn = r.thunks.append
        r.local.spawn = lambda fn: fn()
        r.local.dispatch = lambda intent, req, started: None
        self.requests = []  # texts handed to start_run
        self.held = []  # (req) holding a run
        self.bg = 0
        self.failed_posts = 0
        self.jobs = {}  # id -> path

    def runner(self, cmd, **kwargs):
        GW.calls.append(("subprocess", self.relay.lock.held_here()))
        import subprocess

        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def request(self, text, origin="wake"):
        return m.Utterance(text, origin, None, None, time.time())

    def run_thunks(self):
        """The threads the relay deferred (a held run's start or stop), in the order made."""
        while self.relay.thunks:
            self.relay.thunks.pop(0)()

    def live(self):
        return sorted(k for k in self.relay.runs if not k.startswith("starting-"))


def start_quietly(w, call):
    """Run `call()`; a gateway failure is raised out of the lock block for the caller to say
    (the serve loop does), so it is only counted here."""
    try:
        call()
    except urllib.error.URLError:
        w.failed_posts += 1


def ev_say(w, ev):
    req = w.request(f"question number {len(w.requests)}")
    w.requests.append(req.text)

    def start():
        with w.relay.lock:
            w.relay.start_run(req, fast=False)

    start_quietly(w, start)


def ev_bent(w, ev):
    # a bent skip: the relay asks Soloist whether music plays (a process), before its lock
    w.requests.append("bent")
    wav = pathlib.Path("/nonexistent.wav")
    start_quietly(
        w, lambda: w.relay.on_session("Ski the song.", wav, origin="wake", test=False)
    )


def ev_listened(w, ev):
    # the listener matched a command itself: the relay checks its own matcher afterwards
    # (note_drift, which may ask Soloist), once the lock is released
    w.requests.append("listened")
    listened = m.Listened(intent={"name": "next", "args": {}})
    wav = pathlib.Path("/nonexistent.wav")
    w.relay.on_session(
        "Ski the song.", wav, origin="wake", test=False, listened=listened
    )


def ev_done(w, ev):
    live = w.live()
    if live:
        rid = live[ev[1] % len(live)]
        run = w.relay.runs[rid]
        w.relay.finish_run(rid, run["session"], "Done.", False, run["seq"])


def ev_fail(w, ev):
    GW.fail_posts += ev[1]


def ev_job(w, ev):
    w.bg += 1
    job = {
        "id": f"job{w.bg}",
        "title": f"title{w.bg}",
        "status": ev[1],
        "started_ts": time.time() - 99,
    }
    path = pathlib.Path(os.environ["IRIS_BG_DIR"]) / f"job{w.bg}.json"
    path.write_text(json.dumps(job))
    w.jobs[job["id"]] = path


def ev_hold(w, ev):
    req = w.request(f"held question {len(w.requests)}")
    w.requests.append(req.text)
    with w.relay.lock:
        held_req = w.relay.hold_run(req)
    if held_req.held is not None:
        w.held.append(held_req)


def ev_land(w, ev):
    w.run_thunks()


def ev_decide(w, ev):
    """Adopt or stop a held run (the start lands first: adopt waits for it, a stop follows
    it)."""
    if not w.held:
        return
    req = w.held.pop(ev[1] % len(w.held))
    w.run_thunks()
    if ev[0] == "adopt":
        w.relay.adopt_held(req)
    else:
        w.relay.stop_held(req)
    w.run_thunks()


EVENTS = {
    "say": ev_say,
    "bent": ev_bent,
    "listened": ev_listened,
    "done": ev_done,
    "fail": ev_fail,
    "job": ev_job,
    "hold": ev_hold,
    "land": ev_land,
    "adopt": ev_decide,
    "stop": ev_decide,
}


def apply_event(w, ev):
    """Apply one event to the world; the kind is the first item of `ev`."""
    EVENTS[ev[0]](w, ev)


def told_jobs(w):
    """job id -> how many runs that reached Hermes carry its note: posted, not stopped and
    not a held run still undecided (a held run tells Hermes nothing until it is adopted)."""
    told = {}
    stopped = set(GW.stops) | {h.rid for h in w.relay.held}
    for rid, body in GW.posts:
        if rid in stopped:
            continue
        for jid in w.jobs:
            if (
                f"{jid}," in body["instructions"]
                or f"{jid} " in body["instructions"]
                or f"({jid}" in body["instructions"]
            ):
                told[jid] = told.get(jid, 0) + 1
    return told


def invariants(w, after):
    r = w.relay
    bad = [c for c in GW.calls if c[1]]
    if bad:
        return f"after {after}: a blocking call ran with the relay lock held: {bad}"
    if any(k.startswith("starting-") for k in r.runs):
        return f"after {after}: a slot is still reserved: {sorted(r.runs)}"
    if r.slots_used() > LIMIT:
        return (
            f"after {after}: {len(r.runs)} runs and {len(r.held)} held exceed {LIMIT}"
        )
    if r.waiting and r.slots_used() < LIMIT and not GW.fail_posts:
        return f"after {after}: {len(r.waiting)} queued while a slot is free"
    for rid, body in GW.posts:
        if "It is now" not in json.dumps(body):
            return (
                f"after {after}: run {rid} was started without the time: {sorted(body)}"
            )
    told = told_jobs(w)
    for jid, path in w.jobs.items():
        record = json.loads(path.read_text())
        mentioned = record.get("mentioned") is True
        # two held runs that overlap (a second wake while the first is still held) must
        # not both name a job that ended: the second leaves out what the first carries
        if told.get(jid, 0) > 1:
            return f"after {after}: {jid} was told to Hermes {told[jid]} times"
        if mentioned != (told.get(jid, 0) >= 1) and record["status"] != "running":
            return f"after {after}: {jid} mentioned={mentioned} but told {told.get(jid, 0)} times"
    return None


def gen_events(rng):
    pool = (
        [("say",)] * 8
        + [("done", i) for i in range(4)] * 3
        + [("bent",), ("listened",)] * 2
        + [("fail", 1)] * 3
        + [("job", "done"), ("job", "failed"), ("job", "running")]
        + [("hold",)] * 3
        + [("land",), ("adopt", 0), ("adopt", 1), ("stop", 0), ("stop", 1)] * 2
    )
    return [rng.choice(pool) for _ in range(rng.randint(2, 24))]


def relay_keeps_its_invariants(events):
    w = World()
    for i, ev in enumerate(events):
        apply_event(w, ev)
        why = invariants(w, f"event {i} {ev}")
        if why:
            return why
    # drain: land and settle every held run, finish every run, nothing may be left behind
    GW.fail_posts = 0
    for req in list(w.held):
        apply_event(w, ("stop", 0))
    for _ in range(40):
        if not w.live() and not w.relay.waiting:
            break
        apply_event(w, ("done", 0))
    r = w.relay
    if r.runs or r.waiting or r.held:
        return f"left behind: runs {sorted(r.runs)}, {len(r.waiting)} queued, {len(r.held)} held"
    why = invariants(w, "the end")
    if why:
        return why
    return None


def test_no_slot_leaks_nothing_is_stranded_and_the_lock_is_never_held_during_io():
    prop.forall(
        gen_events,
        relay_keeps_its_invariants,
        cases=300,
        name="runs, held runs and the queue keep their invariants and never do I/O under the lock",
    )


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def test_a_job_that_ended_is_told_by_one_of_two_overlapping_held_runs():
    """A second wake while the first request is still held: both held runs start after the
    job ended, and the second must leave out what the first already carries, whichever is
    taken up, stopped or decided first. The generated runs above reach this order only now
    and then, so the orders are also written out here."""
    orders = [
        [("hold",), ("job", "done"), ("hold",), ("adopt", 0), ("adopt", 0)],
        [("job", "done"), ("hold",), ("hold",), ("adopt", 1), ("adopt", 0)],
        [("job", "failed"), ("hold",), ("hold",), ("stop", 0), ("adopt", 0)],
        [("job", "done"), ("hold",), ("land",), ("hold",), ("adopt", 0), ("stop", 0)],
        [("job", "done"), ("hold",), ("hold",), ("stop", 0), ("stop", 0), ("say",)],
    ]
    for events in orders:
        why = relay_keeps_its_invariants(events)
        check(why is None, f"{events}: {why}")
    # the job is told once: by the run that was taken up
    w = World()
    for ev in orders[0]:
        apply_event(w, ev)
    check(told_jobs(w) == {"job1": 1}, f"told {told_jobs(w)}")
    # when the run that carries it is stopped, the next request tells it
    w = World()
    for ev in orders[2] + [("say",)]:
        apply_event(w, ev)
    check(told_jobs(w) == {"job1": 1}, f"after a stop: told {told_jobs(w)}")


# ---- work queued under the lock runs after it ---------------------------------------------------
def gen_later(rng):
    """Queued jobs, each (nested jobs it queues, whether it raises); and whether the block
    itself raises."""

    def job(depth):
        kids = [job(depth + 1) for _ in range(rng.randint(0, 2))] if depth < 2 else []
        return (kids, rng.random() < 0.25)

    return [job(0) for _ in range(rng.randint(0, 4))], rng.random() < 0.3


def queued_work_runs_once_after_the_release(case):
    jobs, block_raises = case
    lock, ran = m.RelayLock(), []

    def make(spec, name):
        kids, raises = spec

        def work():
            ran.append((name, lock.held_here()))
            if not raises:
                for k, kid in enumerate(kids):
                    lock.later(make(kid, f"{name}.{k}"))
            else:
                raise ValueError(name)

        return work

    class Block(Exception):
        pass

    error = None
    try:
        with lock:
            for k, spec in enumerate(jobs):
                lock.later(make(spec, str(k)))
            if ran:
                return "queued work ran before the lock was released"
            if block_raises:
                raise Block()
    except Block:
        error = "block"
    except ValueError as e:
        error = ("work", str(e))
    if any(held for _, held in ran):
        return f"queued work ran with the lock held: {ran}"
    names = [n for n, _ in ran]
    want_ran, want_errors = simulate(jobs)
    if names != want_ran:
        return f"work ran {names}, the model says {want_ran}"
    if block_raises:
        return error == "block" or f"the block's own error was masked by {error}"
    want = ("work", want_errors[0]) if want_errors else None
    return error == want or f"raised {error}, the model says {want}"


def simulate(jobs):
    """(names in the order they run, names of the jobs that raised, in order): the queue is
    run oldest first; a job that queues more while the lock is free runs them at once, inside
    itself, so a failing one stops its parent's remaining work."""
    ran, errors = [], []

    def run(spec, name):
        ran.append(name)
        kids, raises = spec
        if raises:
            raise ValueError(name)
        for k, kid in enumerate(kids):
            run(kid, f"{name}.{k}")

    for k, spec in enumerate(jobs):
        try:
            run(spec, str(k))
        except ValueError as e:
            errors.append(e.args[0])
    return ran, errors


def test_work_queued_under_the_lock_runs_once_after_its_release_and_its_first_error_is_raised():
    prop.forall(
        gen_later,
        queued_work_runs_once_after_the_release,
        cases=300,
        name="RelayLock.later runs the work once, after the release",
        shrinks=False,
    )


# ---- a failing gateway never costs a slot --------------------------------------------------
def gen_failing_starts(rng):
    return [rng.choice(["ok", "ok", "fail"]) for _ in range(rng.randint(1, 9))]


def failed_posts_free_their_slot(pattern):
    """Each request either starts or fails once; the failure frees its slot at once."""
    w = World()
    r = w.relay
    started = finished = 0
    for i, outcome in enumerate(pattern):
        GW.fail_posts = 1 if outcome == "fail" else 0
        before = len(GW.posts)
        apply_event(
            w, ("say",)
        )  # a failed POST is counted, as the serve loop would say it
        started += len(GW.posts) - before
        why = invariants(w, f"request {i} ({outcome})")
        if why:
            return why
        if len(r.runs) != started - finished:
            return f"after request {i} ({outcome}): {len(r.runs)} slots held, {started - finished} runs"
        if len(r.runs) == LIMIT:  # keep room for the next request
            apply_event(w, ("done", 0))
            finished += 1
    return None


def test_a_failed_post_frees_its_slot_and_leaves_nothing_reserved():
    prop.forall(
        gen_failing_starts,
        failed_posts_free_their_slot,
        cases=120,
        name="a failed POST frees its reserved slot",
    )


# ---- approvals -----------------------------------------------------------------------------
def approval_question(w, rid="h9"):
    q = m.new_question(
        "approval", rid, "sess", "Hermes needs your approval. Yes or no?"
    )
    q["spoken_at"], q["announced"] = time.time(), True
    return q


def said(r):
    return [item[1] for item in list(r.voice._q)]


def gen_approval_case(rng):
    """(answer, gateway reply, a second answer arrives while the POST is out, answer again
    afterwards)."""
    return (
        rng.choice(["yes", "no"]),
        rng.choice(["ok", 404, 409, 500, 503, "net"]),
        rng.random() < 0.4,
        rng.random() < 0.5,
    )


def answer_approval(w, q, answer, reply, mid):
    """Answer the approval question `q` once, the gateway replying `reply` (and, with `mid`,
    a second answer for it arriving while the POST is out)."""
    r = w.relay
    r.questions.append(q)
    GW.approval_replies = [reply]
    if mid:
        GW.on_approval = lambda: r.apply_answer(q, answer)
    r.questions.remove(q)
    q["closed"] = True
    try:
        with r.lock:
            r.apply_answer(q, answer)
    except urllib.error.URLError:
        if reply != "net":
            raise


def refusal_problem(r, q, answer, reply):
    """What is wrong with how a refusal (or none) was said and followed, or None."""
    refused = reply not in ("ok", "net")
    line = said(r).count(m.APPROVAL_FAILED)
    if refused and line != 1:
        return f"a refused answer ({reply}) was said {line} times"
    if not refused and line:
        return f"{reply!r}: a refusal was said although the gateway took it"
    reopened = refused and answer == "yes" and reply >= 500
    if reopened != (q in r.questions and not q["closed"]):
        return f"reply {reply} to {answer}: reopened={q in r.questions}, closed={q['closed']}"
    if refused and not reopened and q in r.questions:
        return f"reply {reply}: a closed question is open again"
    return None


def second_answer_problem(r, q, answer, reply):
    """Answering again sends exactly when the question was asked again, or None."""
    reopened = reply not in ("ok", "net") and answer == "yes" and reply >= 500
    r.questions[:] = [x for x in r.questions if x is not q]
    before = len(GW.approvals)
    GW.approval_replies = ["ok"]
    with r.lock:
        r.apply_answer(q, answer)
    sent = len(GW.approvals) - before
    if sent != (1 if reopened else 0):
        return f"reply {reply}: a second answer after it sent {sent} POSTs, reopened={reopened}"
    return None


def approval_follows_the_gateway(case):
    answer, reply, mid, again = case
    w = World()
    q = approval_question(w)
    answer_approval(w, q, answer, reply, mid)
    if any(c[1] for c in GW.calls):
        return f"the approval POST ran with the lock held: {GW.calls}"
    if len(GW.approvals) != 1:
        return (
            f"{len(GW.approvals)} POSTs for one answer (second answer mid-POST: {mid})"
        )
    found = refusal_problem(w.relay, q, answer, reply)
    if found or not again:
        return found
    return second_answer_problem(w.relay, q, answer, reply)


def test_an_approval_answer_is_posted_once_and_a_refusal_follows_its_status():
    prop.forall(
        gen_approval_case,
        approval_follows_the_gateway,
        cases=200,
        name="an approval answer is sent once, a refusal is said, a 5xx yes asks again",
        shrinks=False,
    )


# ---- a failure is said by its kind -----------------------------------------------------------
GATEWAY_FAILURES = [
    lambda: urllib.error.URLError("down"),
    lambda: urllib.error.HTTPError("u", 502, "bad", {}, None),
    lambda: ConnectionResetError("reset"),
    lambda: TimeoutError("slow"),
]
LOCAL_FAILURES = [
    lambda: ValueError("bad"),
    lambda: KeyError("k"),
    lambda: RuntimeError("bug"),
]


def gen_failure(rng):
    gateway = rng.random() < 0.5
    pool = GATEWAY_FAILURES if gateway else LOCAL_FAILURES
    return gateway, rng.randrange(len(pool)), rng.choice(["start", "listener"])


def raising(make):
    def fail(*args, **kwargs):
        raise make()

    return fail


def start_and_say_failure(w, make, gateway):
    """Start a run whose start fails with `make()`: a gateway failure comes out of the POST,
    a local one out of the relay's own code. The serve loop's handler says it."""
    r = w.relay
    real_api = m.api
    if gateway:
        m.api = raising(make)
    else:
        r.draft_body = raising(make)
    try:
        with r.lock:
            r.start_run(w.request("what time is it in tokyo"), fast=False)
    except Exception as e:  # noqa: BLE001  # the serve loop's handler
        r.say_failure(e)
    finally:
        m.api = real_api


def failure_is_said_by_its_kind(case):
    gateway, which, where = case
    w = World()
    make = (GATEWAY_FAILURES if gateway else LOCAL_FAILURES)[which]
    if where == "start":
        start_and_say_failure(w, make, gateway)
    else:
        w.relay.say_failure(make())
    want = m.FAILED_AT_HERMES if gateway else m.FAILED_HERE
    got = [x for x in said(w.relay) if x in (m.FAILED_AT_HERMES, m.FAILED_HERE)]
    return got == [want] or f"said {got}, want [{want!r}] ({case})"


def test_a_failure_is_said_by_its_kind():
    prop.forall(
        gen_failure,
        failure_is_said_by_its_kind,
        cases=120,
        name="'went wrong reaching Hermes' is said only for a gateway or network failure",
        shrinks=False,
    )


prop.run_all(globals(), "test_prop_relay")
shutil.rmtree(TMP, ignore_errors=True)
