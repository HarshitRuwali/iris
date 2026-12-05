"""The music duck the listener sets, and the claim on SPOOL/.pending.
Run: python3 -I services/iris-voice-relay/tests/test_duck_pending.py (from the repo root).

.duck: the listener lowers Soloist's volume on a wake and writes the volume it started from
there. A volume command from him takes over: "louder" steps from that value, an absolute
level or a mute applies as asked, and the file is deleted so the listener does not restore
over his choice. Soloist only.

.pending: kept while any wake or follow request is in flight, from the session being taken
until its spoken reply ends, or it is dropped, declined, ignored, answered locally or its
run fails. Reference counted over overlapping requests. Everything is stubbed.
"""

import importlib.util
import json
import os
import pathlib
import subprocess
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
API_BODIES = []


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def raised(exc, fn):
    """The `exc` that `fn()` raises, else None."""
    try:
        fn()
    except exc as e:
        return e
    return None


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-duck-test-"))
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
    os.environ["IRIS_FAST"] = (
        "0"  # the fast tier has its own tests; one test turns it on
    )
    return tmp


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


# ---- .duck ----------------------------------------------------------------------------------

SOLOIST = m.soloist_bin()
NOW = (
    "Take Me To Church - Hozier\n"
    "  playing | 3:09 / 4:01 | vol {vol}% | shuffle:on\n"
    "  from: Crying Sad Mix\n"
)


class FakeSoloist:
    """A fake `soloist ctl`: `vol` is what `ctl now` reports (the ducked level), `active`
    the status line, `fail` a verb whose command exits 1. Commands are recorded."""

    def __init__(self, vol=20, active="yes", fail=None):
        self.vol, self.active, self.fail, self.cmds = vol, active, fail, []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(cmd)
        if cmd[0] == "playerctl":
            return self.playerctl(cmd)
        verb = cmd[2]
        if verb == self.fail:
            return subprocess.CompletedProcess(cmd, 1, "", "no")
        out = {
            "status": f"soloist: running\n  active device: {self.active}\n",
            "now": NOW.format(vol=self.vol),
        }.get(verb, "")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def playerctl(self, cmd):
        if cmd[1] == "-l":
            return subprocess.CompletedProcess(cmd, 0, "spotify", "")
        return subprocess.CompletedProcess(cmd, 0, "0.2", "")

    def volumes(self):
        """The levels set with `soloist ctl volume N`, in order."""
        return [int(c[3]) for c in self.cmds if c[0] == SOLOIST and c[2] == "volume"]

    def playerctl_volumes(self):
        return [c[-1] for c in self.cmds if c[0] == "playerctl" and c[-2] == "volume"]


def local_with(fake):
    r = m.Relay()
    r.local.runner = fake
    return r.local


def write_duck(content):
    m.DUCK.write_text(content) if isinstance(content, str) else m.DUCK.write_bytes(
        content
    )


def test_read_duck_takes_a_percent_and_drops_anything_else():
    check(m.read_duck() is None and not m.DUCK.exists(), "no file")
    for raw, want in (("60", 60), (" 60\n", 60), ("0", 0), ("100", 100), ("07", 7)):
        write_duck(raw)
        check(m.read_duck() == want, f"{raw!r} -> {m.read_duck()}")
        check(m.DUCK.exists(), "reading does not delete a good file")
    del LOGS[:]
    for raw in ("loud", "101", "-5", "6.5", "", "60%", "1 2", b"\xff\xfe\x00", "9999"):
        write_duck(raw)
        check(m.read_duck() is None, f"{raw!r} -> {m.read_duck()}")
        check(not m.DUCK.exists(), f"{raw!r}: the garbage file stays")
    check(len(LOGS) == 9, f"one line each: {LOGS}")
    check(not any("loud" in line for line in LOGS), "the content was logged")
    m.DUCK.mkdir()  # a directory of that name is cleared, never read
    check(m.read_duck() is None and not m.DUCK.exists(), "a directory")


def test_louder_and_quieter_step_from_the_stored_volume_and_delete_it():
    for sign, step, want in (
        ("up", "do_volume_up", 70),
        ("down", "do_volume_down", 50),
    ):
        fake = FakeSoloist(vol=20)  # ducked to 20, from 60
        write_duck("60")
        reply = getattr(local_with(fake), step)(None)
        check(reply == f"Volume set to {want}.", f"{sign}: {reply}")
        check(fake.volumes() == [want], f"{sign}: {fake.volumes()}")
        check(not m.DUCK.exists(), f"{sign}: .duck is still there")
        # not ducked: from the current level, as before
        fake = FakeSoloist(vol=20)
        getattr(local_with(fake), step)(None)
        check(
            fake.volumes() == [30 if sign == "up" else 10], f"{sign}: {fake.volumes()}"
        )
    write_duck("95")
    fake = FakeSoloist(vol=10)
    local_with(fake).do_volume_up(None)
    check(fake.volumes() == [100], f"clamped: {fake.volumes()}")
    write_duck("5")
    fake = FakeSoloist(vol=1)
    local_with(fake).do_volume_down(None)
    check(fake.volumes() == [0], f"clamped: {fake.volumes()}")


def test_an_absolute_level_or_a_mute_applies_as_asked_and_deletes_the_file():
    write_duck("60")
    fake = FakeSoloist(vol=20)
    local = local_with(fake)
    check(
        local.do_set_volume(type("I", (), {"args": {"n": "35"}}))
        == "Volume set to 35.",
        "",
    )
    check(fake.volumes() == [35] and not m.DUCK.exists(), f"{fake.volumes()}")
    # a mute remembers the volume the music was ducked from, so "unmute" brings it back
    write_duck("60")
    fake = FakeSoloist(vol=20)
    local = local_with(fake)
    check(local.do_mute(None) == "Muted.", "muted")
    check(fake.volumes() == [0] and not m.DUCK.exists(), f"{fake.volumes()}")
    check(local.premute == 0.6, f"premute {local.premute}")
    check(local.do_unmute(None) == "Unmuted." and fake.volumes() == [0, 60], "unmute")
    # a mute with no duck remembers the current level, as before
    fake = FakeSoloist(vol=40)
    local = local_with(fake)
    local.do_mute(None)
    check(local.premute == 0.4, f"premute {local.premute}")


def test_a_garbage_duck_is_ignored_and_deleted_on_a_volume_command():
    for raw in ("loud", "250", ""):
        write_duck(raw)
        fake = FakeSoloist(vol=20)
        local_with(fake).do_volume_up(None)
        check(fake.volumes() == [30], f"{raw!r}: stepped from the current level")
        check(not m.DUCK.exists(), f"{raw!r}: the garbage file stays")


def test_the_duck_is_for_soloist_only_and_a_failed_command_leaves_it():
    write_duck("60")
    fake = FakeSoloist(vol=20, active="no")  # playerctl plays: not Soloist
    local = local_with(fake)
    check(isinstance(local.backend(), m.PlayerctlPlayer), "playerctl backend")
    local.do_volume_up(None)
    check(fake.volumes() == [], "Soloist was not driven")
    check(m.DUCK.read_text() == "60", "the duck was touched for another player")
    local.do_set_volume(type("I", (), {"args": {"n": "35"}}))
    local.do_mute(None)
    check(m.DUCK.read_text() == "60", "absolute and mute leave it too")
    # the command fails: his choice did not happen, the listener restores as planned
    fake = FakeSoloist(vol=20, fail="volume")
    err = raised(m.SoloistError, lambda: local_with(fake).do_volume_up(None))
    check(err is not None, "the failing volume command did not raise")
    check(m.DUCK.exists(), "a failed command deleted the duck")
    m.DUCK.unlink()


def test_a_volume_command_from_a_session_steps_from_the_duck_end_to_end():
    fake = FakeSoloist(vol=20)
    r = new_relay()
    r.local.runner = fake
    write_duck("60")
    hear(r, "turn it up")
    check(fake.volumes() == [70], f"{fake.volumes()} {LOGS[-3:]}")
    check(not m.DUCK.exists(), "deleted")
    # a session that is no volume command leaves .duck alone
    write_duck("60")
    hear(r, "what time is it")
    check(m.DUCK.read_text() == "60", "a time question touched the duck")
    m.DUCK.unlink()


# ---- .pending -------------------------------------------------------------------------------


class NoWatcher:
    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


def fake_api(method, path, body=None, timeout=30):
    if method == "POST" and path == "/v1/runs":
        API_BODIES.append(dict(body))
        return {"run_id": f"r{len(API_BODIES)}"}
    return {}


m.api, m.RunWatcher = fake_api, NoWatcher


def new_relay():
    r = m.Relay()
    r.local.runner = forbidden
    r.threads = []
    # handlers and the fast tier run in threads of their own, which a test joins
    r.local.spawn = r.fast.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn, daemon=True)),
        r.threads[-1].start(),
    )
    del LOGS[:], API_BODIES[:]
    m.PENDING.unlink(missing_ok=True)
    return r


def pending():
    return m.PENDING.exists()


def hear(r, text, origin="wake", test=False, **kw):
    r.on_session(text, pathlib.Path("/nonexistent.wav"), origin=origin, test=test, **kw)
    for t in r.threads:
        t.join(10)


def speak_all(r):
    """The speaker says every queued item (nothing is played), and tells its owner."""
    while r.voice._q:
        item = r.voice._q.pop(0)
        if item[3] is not None:
            item[3].spoken(item[2] is not None)


def only_run(r):
    ((rid, run),) = r.runs.items()
    return rid, run


def test_pending_is_held_from_pickup_until_a_local_reply_has_been_spoken():
    r = new_relay()
    r.local.runner = FakeSoloist()
    plain_spawn = r.local.spawn
    r.local.spawn = lambda fn: r.pending_during.append(pending()) or plain_spawn(fn)
    r.pending_during = []
    hear(r, "what time is it")
    check(
        r.pending_during == [True],
        f"pending when the handler started: {r.pending_during}",
    )
    check(len(r.voice._q) == 1 and pending(), "the reply is waiting to be spoken")
    speak_all(r)
    check(not pending() and not r.pending.tokens, "released once the reply was spoken")
    # a quiet command (the music) says nothing: released as soon as it ran
    hear(r, "pause the music")
    check(not pending(), "a quiet local command left it")


def test_pending_follows_a_hermes_request_until_its_reply_ends():
    r = new_relay()
    hear(r, "check the alerts in the homelab")
    rid, run = only_run(r)
    check(pending(), "a run in flight")
    r.finish_run(
        rid, run["session"], "All quiet. Nothing is firing.", False, run["seq"]
    )
    check(len(r.voice._q) >= 1 and pending(), "the reply is being spoken")
    speak_all(r)
    check(not pending(), "the reply ended")


def test_a_reply_that_says_nothing_or_is_ignored_releases_it():
    r = new_relay()
    hear(r, "turn on the lights in the kitchen")
    rid, run = only_run(r)
    r.finish_run(rid, run["session"], "Done.", False, run["seq"])
    check(r.voice._q == [] and not pending(), "'Done.' is posted, not spoken")
    hear(r, "that is what she said at the party")
    rid, run = only_run(r)
    r.finish_run(rid, run["session"], "[IGNORE]", False, run["seq"])
    check(r.voice._q == [] and not pending(), "[IGNORE] says nothing")


def test_an_ignored_request_after_a_bare_wake_holds_it_until_the_line_is_spoken():
    r = new_relay()
    hear(r, "that is what she said at the party", bare=True)
    rid, run = only_run(r)
    r.finish_run(rid, run["session"], "[IGNORE]", False, run["seq"])
    check([i[1] for i in r.voice._q] == [m.NOT_CAUGHT] and pending(), "being said")
    speak_all(r)
    check(not pending(), "released after the not-caught line")


def test_overlapping_requests_are_counted():
    r = new_relay()
    hear(r, "check the alerts in the homelab")
    hear(r, "check my mail for anything urgent", origin="follow")
    check(len(r.runs) == 2 and len(r.pending.tokens) == 2, f"{r.pending.tokens}")
    (a, run_a), (b, run_b) = r.runs.items()
    r.finish_run(a, run_a["session"], "All quiet.", False, run_a["seq"])
    speak_all(r)
    check(pending() and len(r.pending.tokens) == 1, "one request is still in flight")
    r.finish_run(b, run_b["session"], "[IGNORE]", False, run_b["seq"])
    check(not pending() and not r.pending.tokens, "the last one released it")
    for token in (r.pending.claim(), r.pending.claim()):
        token.release()
        token.release()  # twice is once
    check(not pending() and not r.pending.tokens, "released twice counts once")


def test_requests_that_are_dropped_declined_or_failed_release_it():
    r = new_relay()
    # filler only
    hear(r, "um okay")
    check(not pending(), "filler")
    # a "no" to an approval is only an answer: the run that asked has its own claim
    r.questions.append(m.new_question("approval", "r9", "iris-voice-9", "Run it?"))
    r.questions[0]["spoken_at"] = time.time()
    hear(r, "no")
    check(not pending() and r.questions == [], "an approval answer")
    # a "no" to a question of hers goes into the session as a run of its own, spoken
    r.questions.append(m.new_question("confirm", "r9", "iris-voice-9", "Delete it?"))
    r.questions[0]["spoken_at"] = time.time()
    hear(r, "no")
    check(pending() and len(r.runs) == 1, "the answer's run is in flight")
    # a handler that declines hands the request to Hermes: still in flight
    r = new_relay()
    r.local.runner = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "none")
    r.local.do_play = lambda intent: m.DECLINE
    hear(r, "play some music")
    check(pending() and len(r.runs) == 1, f"declined, now Hermes's: {LOGS}")
    # the run cannot be started
    r = new_relay()

    def down(method, path, body=None, timeout=30):
        raise OSError("hermes down")

    m.api = down
    try:
        err = raised(OSError, lambda: hear(r, "check the alerts in the homelab"))
        check(err is not None, "take_job reports it: the error reaches it")
        check(not pending(), f"a run that could not start: {LOGS}")
        # the same from the fast tier's thread (hand_to_hermes reports it itself)
        req = m.Utterance("check the alerts", "wake", pend=r.pending.claim())
        check(pending(), "opened")
        r.hand_to_hermes(req)
        check(not pending(), f"a hand-over that could not start: {LOGS}")
    finally:
        m.api = fake_api


def test_pending_belongs_to_wake_and_follow_requests_only():
    r = new_relay()
    hear(r, "check the alerts in the homelab", test=True)
    check(not pending() and not r.pending.tokens, "a test session")
    for origin in ("heard", "armed"):
        hear(r, "stop the song", origin=origin)
        check(not pending() and not r.pending.tokens, f"{origin}: no token")
    hear(r, "check the alerts in the homelab", origin="follow")
    check(pending(), "a follow request")


def test_the_fast_tier_answer_a_drop_and_a_hand_over_release_it():
    os.environ["IRIS_FAST"] = "1"
    os.environ["IRIS_FAST_URL"] = "http://fast.test/v1/chat/completions"
    os.environ["IRIS_PARALLEL_HERMES"] = "0"
    try:

        class Stream:
            def __init__(self, text):
                chunk = {"choices": [{"delta": {"content": text}}]}
                self.lines = [
                    f"data: {json.dumps(chunk)}\n".encode(),
                    b"data: [DONE]\n",
                ]
                self.status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def readline(self):
                return self.lines.pop(0) if self.lines else b""

        def relay_for(text):
            r = new_relay()
            r.fast.post = lambda url, body, timeout: Stream(text)
            r.fast.weather = lambda: ""
            return r

        r = relay_for("=> answer\nIt is four.")
        hear(r, "what is two plus two")
        check(pending() and r.voice._q, "the answer is being spoken")
        speak_all(r)
        check(not pending(), "the fast answer ended")
        # a drop that stands (a follow session, long enough, no name)
        r = relay_for("=> drop\n")
        hear(r, "we should book the flight for next monday morning", origin="follow")
        check(not pending() and API_BODIES == [], f"a drop: {LOGS}")
        # to Hermes: in flight until its reply is spoken
        r = relay_for("=> hermes\n")
        hear(r, "check the alerts in the homelab")
        check(pending() and len(r.runs) == 1, "handed over")
    finally:
        os.environ["IRIS_FAST"] = "0"
        del os.environ["IRIS_PARALLEL_HERMES"]


def test_a_cut_reply_releases_it():
    r = new_relay()
    hear(r, "tell me about the history of the roman empire")
    rid, run = only_run(r)
    r.finish_run(
        rid, run["session"], "It was big. It was old. It fell.", False, run["seq"]
    )
    check(pending() and r.voice._q, "being said")
    owner = r.voice._q[0][3]
    r.voice._drop_rest(owner)  # he talked over her: the rest is dropped, never spoken
    check(owner.cut, "cut")
    owner.spoken()  # the piece that was playing ends
    check(not pending(), "a reply he cut released it")


def confirm_question(r):
    """An open, spoken question of hers (kind confirm) in session s7."""
    q = m.new_question("confirm", "r7", "s7", "Restart it? Yes or no?")
    r.add_question(q)
    q["spoken_at"] = time.time() - 1
    return q


def test_a_yes_to_her_own_question_holds_it_through_the_grace_and_into_the_run():
    r = new_relay()
    confirm_question(r)
    hear(r, "Yes.")
    check(r.pending_yes and API_BODIES == [], "the yes waits for a veto")
    check(pending(), "the grace window: the wake session's claim went, hers took over")
    check(len(r.pending.tokens) == 1, f"{r.pending.tokens}")
    r.pending_yes["due"] = 0
    r.flush_pending()
    rid, run = only_run(r)
    check(len(API_BODIES) == 1 and pending(), "the confirm run is in flight")
    check(run["req"].pend is not None, "the run carries the claim")
    check(len(r.pending.tokens) == 1, "one claim, not two")
    r.finish_run(rid, run["session"], "Done.", False, run["seq"])
    check(not pending(), "released when the run's reply ended")
    # a veto in the grace window: the "No." run carries the same claim
    r = new_relay()
    confirm_question(r)
    hear(r, "Yes.")
    hear(r, "No.")
    check(pending() and len(r.pending.tokens) == 1, f"{r.pending.tokens}")
    rid, run = only_run(r)
    r.finish_run(rid, run["session"], "Done.", False, run["seq"])
    check(not pending(), "vetoed, run over")
    # a yes to a Hermes approval has no run of ours to carry: nothing is held back
    r = new_relay()
    r.questions.append(m.new_question("approval", "r9", "iris-voice-9", "Run it?"))
    r.questions[0]["spoken_at"] = time.time() - 1
    hear(r, "Yes.")
    check(r.pending_yes and not pending(), "no claim kept for an approval")
    r.pending_yes["due"] = 0
    r.flush_pending()
    check(not pending() and not r.pending.tokens, "and none left over")


def apply_answer_locked(r, q, ans, pend=None):
    """apply_answer as its callers make it: under the lock. The run's POST goes out as the
    lock is released, so that is where a failure of it is raised."""
    with r.lock:
        r.apply_answer(q, ans, pend)


def apply_failing(r, q, ans, pend=None):
    """The OSError that applying the answer raises when Hermes is down (else None)."""
    return raised(OSError, lambda: apply_answer_locked(r, q, ans, pend))


def test_a_confirm_run_that_cannot_start_releases_the_claim():
    r = new_relay()
    q = confirm_question(r)

    def down(method, path, body=None, timeout=30):
        raise OSError("hermes down")

    m.api = down
    try:
        for ans in ("no", "yes"):
            err = apply_failing(r, q, ans)
            check(err is not None, f"{ans}: the failure reaches the caller")
            check(not pending() and not r.pending.tokens, f"{ans}: claim leaked")
        # a yes whose claim was taken in the grace window: released too
        err = apply_failing(r, q, "yes", r.pending.claim())
        check(err is not None and not pending(), "the grace claim leaked")
    finally:
        m.api = fake_api


def test_a_reply_he_cuts_off_releases_it_while_the_run_goes_on():
    r = new_relay()
    hear(r, "tell me about the history of the roman empire")
    other = r.pending.claim()  # a second request in flight: its claim stays
    rid, run = only_run(r)
    stream = m.ReplyStream(r, rid, run["seq"], pend=run["req"].pend)
    stream.feed("It was big. It was old. It fell. ")
    check(r.voice._q and not stream.done, "being said, the run goes on")
    owner = r.voice._q[0][3]
    check(owner is stream and pending(), "claimed until he cuts it")
    r.voice._drop_rest(owner)  # "stop": the speaker drops the rest
    check(owner.cut and rid in r.runs, "cut, and the Hermes run is still going")
    check(
        r.pending.tokens == {other}, f"only the cut request let go: {r.pending.tokens}"
    )
    r.finish_run(rid, run["session"], "It was big. It fell.", False, run["seq"], stream)
    check(r.pending.tokens == {other}, "the run ending does not release twice")
    other.release()
    check(not pending(), "and the file goes with the last")


def test_a_session_that_raises_releases_it():
    r = new_relay()
    r.handle_conversation = lambda req: (_ for _ in ()).throw(RuntimeError("boom"))
    err = raised(RuntimeError, lambda: hear(r, "check the alerts in the homelab"))
    check(err is not None, "the error was swallowed")
    check(not pending(), "left behind by a failing session")


def test_the_pending_limit_is_set_by_the_env_and_the_default_is_120_seconds():
    check(m.PENDING_MAX_S == 120 and m.pending_max_s() == 120, "the default changed")
    for junk in ("junk", "0", "-5", "nan", ""):
        os.environ["IRIS_PENDING_MAX_S"] = junk
        try:
            check(m.pending_max_s() == 120, f"{junk!r} gets the default")
        finally:
            del os.environ["IRIS_PENDING_MAX_S"]
    r = new_relay()
    token = r.pending.claim()
    token.born = time.time() - 10
    r.pending.sweep(time.time())
    check(r.pending.tokens == {token}, "a request of 10 s expired under the default")
    os.environ["IRIS_PENDING_MAX_S"] = "3"
    try:
        del LOGS[:]
        r.pending.sweep(time.time())
        check(not r.pending.tokens, "a request of 10 s did not expire at 3 s")
        check("pending: 1 request(s) expired after 3 s" in LOGS, f"{LOGS}")
    finally:
        del os.environ["IRIS_PENDING_MAX_S"]
    token = r.pending.claim()
    token.born = time.time() - 121
    del LOGS[:]
    r.pending.sweep(time.time())
    check("pending: 1 request(s) expired after 120 s" in LOGS, f"{LOGS}")


def test_a_request_that_never_ends_expires():
    r = new_relay()
    old, fresh = r.pending.claim(), r.pending.claim()
    old.born = time.time() - m.PENDING_MAX_S - 1
    r.pending.sweep(time.time())
    check(pending() and r.pending.tokens == {fresh}, "only the old one expires")
    check(any("expired" in line for line in LOGS), f"{LOGS}")
    fresh.release()
    check(not pending(), "and the file goes with the last")


def test_a_pending_file_that_cannot_be_written_is_logged_not_raised():
    r = new_relay()
    good = m.PENDING
    m.PENDING = m.SPOOL / "gone" / ".pending"
    try:
        token = r.pending.claim()
        token.release()
    finally:
        m.PENDING = good
    check(
        any("cannot update .pending: FileNotFoundError" in l for l in LOGS), f"{LOGS}"
    )


def test_the_relay_removes_a_stale_pending_file_at_start():
    m.PENDING.write_text("")
    m.SPEAKING.write_text("")
    plain = (m.api_key, m.room_id, m.Relay, m.device_id)

    class Stop(Exception):
        pass

    class Fake:
        def start(self):
            pass

        def serve(self):
            raise Stop

    m.api_key, m.room_id, m.Relay, m.device_id = (
        lambda: "k",
        lambda: "r",
        Fake,
        lambda: "d",
    )
    try:
        check(raised(Stop, m.main) is not None, "main reached serve")
    finally:
        m.api_key, m.room_id, m.Relay, m.device_id = plain
    check(not m.PENDING.exists() and not m.SPEAKING.exists(), "stale files")


sandbox()
test_read_duck_takes_a_percent_and_drops_anything_else()
test_louder_and_quieter_step_from_the_stored_volume_and_delete_it()
test_an_absolute_level_or_a_mute_applies_as_asked_and_deletes_the_file()
test_a_garbage_duck_is_ignored_and_deleted_on_a_volume_command()
test_the_duck_is_for_soloist_only_and_a_failed_command_leaves_it()
test_a_volume_command_from_a_session_steps_from_the_duck_end_to_end()
test_pending_is_held_from_pickup_until_a_local_reply_has_been_spoken()
test_pending_follows_a_hermes_request_until_its_reply_ends()
test_a_reply_that_says_nothing_or_is_ignored_releases_it()
test_an_ignored_request_after_a_bare_wake_holds_it_until_the_line_is_spoken()
test_overlapping_requests_are_counted()
test_requests_that_are_dropped_declined_or_failed_release_it()
test_pending_belongs_to_wake_and_follow_requests_only()
test_the_fast_tier_answer_a_drop_and_a_hand_over_release_it()
test_a_cut_reply_releases_it()
test_a_yes_to_her_own_question_holds_it_through_the_grace_and_into_the_run()
test_a_confirm_run_that_cannot_start_releases_the_claim()
test_a_reply_he_cuts_off_releases_it_while_the_run_goes_on()
test_a_session_that_raises_releases_it()
test_a_request_that_never_ends_expires()
test_the_pending_limit_is_set_by_the_env_and_the_default_is_120_seconds()
test_a_pending_file_that_cannot_be_written_is_logged_not_raised()
test_the_relay_removes_a_stale_pending_file_at_start()
print("ok: the music duck (.duck) and the claim on .pending")
