"""Call mode: "I'm on a call" holds every spoken item until "call's over" or the end time.
Run: python3 -I services/iris-voice-relay/tests/test_call_mode.py (from the repo root).

call_start writes SPOOL/.call (the unix time call mode ends) and says nothing; while it is on
Voice.say holds announcements, timers, the morning brief, questions and the rest (queue of at
most CALL_HOLD_MAX, oldest dropped), a session that is not call_end is dropped with its
recording, and call_end or the end time deletes .call and says "While you were on the call:"
and what was held. Everything is stubbed: no audio, no Matrix, no Hermes, no real Soloist.
"""

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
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
COUNTER = [0]
NOW_PLAYING = (
    "Take Me To Church - Hozier\n  {state} | 3:09 / 4:01 | vol 50% | shuffle:on\n"
)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-call-test-"))
    m.SPOOL, m.NOTES = tmp / "spool", tmp / "notes"
    m.SPOOL.mkdir()
    m.NOTES.mkdir()
    names = (".arm", ".speaking", ".barge", ".mic-silent", ".follow", ".duck")
    m.ARM, m.SPEAKING, m.BARGE, m.MIC_SILENT, m.FOLLOW, m.DUCK = (
        m.SPOOL / n for n in names
    )
    m.PENDING, m.CALL, m.CALL_WAKE = (
        m.SPOOL / n for n in (".pending", ".call", ".call-wake")
    )
    m.DATA = tmp
    os.environ["IRIS_BG_DIR"] = str(tmp / "background")
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")  # never a real synthesiser
    os.environ.pop("IRIS_CALL_MAX_MIN", None)


class FakeSoloist:
    """A fake `soloist ctl`: `now` reports a loaded track, playing or paused; every command
    is recorded. Nothing else runs."""

    def __init__(self, state="playing"):
        self.state, self.cmds = state, []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(cmd)
        out = ""
        if cmd[2] == "now":
            out = NOW_PLAYING.format(state=self.state)
        elif cmd[2] == "status":
            out = "soloist: running\n  active device: yes\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def verbs(self):
        return [c[2] for c in self.cmds]


class NoWatcher:
    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL a Hermes call was made: {args}")


m.api, m.RunWatcher = forbidden, NoWatcher


def new_relay(soloist=None):
    """A relay on an empty spool, voice-notes and call state; the local handlers run inline
    on a fake Soloist."""
    for folder in (m.SPOOL, m.NOTES):
        for path in folder.iterdir():
            path.unlink()
    r = m.Relay()
    fake = soloist or FakeSoloist("paused")
    r.local.runner = fake
    r.threads = []
    r.local.spawn = lambda fn: r.threads.append(m.spawn_thread(fn))
    r.fake = fake
    del LOGS[:]
    return r


def serve(r):
    """One serve-loop pass, then wait for the local handler it started (they run in their
    own thread, so the relay's lock is free for them)."""
    r.serve_once()
    while r.threads:
        r.threads.pop().join(timeout=10)


def spool_session(text, origin="wake", wav=False, **extra):
    """A spool json named like the listener's, with a recording when `wav`; `extra` are
    more of the listener's keys ("busy", "wake")."""
    COUNTER[0] += 1
    stamp = 1_700_000_000_000 + COUNTER[0]
    if wav:
        (m.SPOOL / f"{stamp}.wav").write_bytes(b"RIFF")
    body = {"text": text, "audio": f"{stamp}.wav", "origin": origin, **extra}
    path = m.SPOOL / f"{stamp}.json"
    path.write_text(json.dumps(body))
    return path


def spool_announce(text):
    COUNTER[0] += 1
    path = m.SPOOL / f"{1_700_000_000_000 + COUNTER[0]}.json"
    path.write_text(json.dumps({"announce": text}))


def queued(r):
    return [item[1] for item in r.voice._q]


def posts(r):
    return [r.voice._posts.get_nowait()[0] for _ in range(r.voice._posts.qsize())]


def call_until():
    return float(m.CALL.read_text())


def start_call(r, text="Iris, I'm on a call"):
    spool_session(text)
    serve(r)
    check(m.CALL.exists(), f"{text!r} did not write .call: {LOGS}")


def test_call_start_writes_the_end_time_and_says_nothing():
    r = new_relay()
    t0 = time.time()
    start_call(r)
    until = call_until()
    check(abs(until - (t0 + 30 * 60)) < 5, f"default is 30 minutes: {until - t0}")
    check(
        m.CALL.read_text().strip().isdigit(),
        f"one line, a number: {m.CALL.read_text()!r}",
    )
    check(not m.CALL.with_name(".call.tmp").exists(), "the temp file stayed")
    check(queued(r) == [], f"call_start spoke: {queued(r)}")
    got = posts(r)
    check(
        got[0].startswith("You: ")
        and got[1].startswith("Iris: Call mode on until ")
        and len(got) == 2,
        f"room lines: {got}",
    )
    want = time.strftime("%H:%M", time.localtime(until))
    check(got[1] == f"Iris: Call mode on until {want}.", got[1])
    check(any(x.startswith("local call_start") for x in LOGS), f"{LOGS}")


def test_a_spoken_length_and_the_env_default():
    r = new_relay()
    t0 = time.time()
    start_call(r, "Iris, I'm on a call for 10 minutes")
    check(abs(call_until() - (t0 + 600)) < 5, "for 10 minutes")
    r.call.release(None)
    start_call(r, "I'm on the phone for twenty five minutes")
    check(abs(call_until() - (time.time() + 1500)) < 5, "for twenty five minutes")
    r.call.release(None)
    start_call(r, "call mode on for 500 minutes")
    check(abs(call_until() - (time.time() + 180 * 60)) < 5, "clamped to 180 minutes")
    r.call.release(None)
    os.environ["IRIS_CALL_MAX_MIN"] = "45"
    start_call(r, "call mode on")
    check(abs(call_until() - (time.time() + 45 * 60)) < 5, "IRIS_CALL_MAX_MIN")
    r.call.release(None)
    for ok_value, want in (("045", 45), (" 30 ", 30), ("1440", 1440)):
        os.environ["IRIS_CALL_MAX_MIN"] = ok_value
        del LOGS[:]
        check(m.call_default_min() == want, f"{ok_value!r} is {want}")
        check(not LOGS, f"{ok_value!r} is valid, nothing is logged: {LOGS}")
    for bad in ("soon", "0", "-5", "1.5", "", "1441", "99999"):
        os.environ["IRIS_CALL_MAX_MIN"] = bad
        del LOGS[:]
        check(m.call_default_min() == 30, f"{bad!r} must give the default")
        check(
            any("IRIS_CALL_MAX_MIN ignored" in x for x in LOGS), f"{bad!r}: no log line"
        )
    del os.environ["IRIS_CALL_MAX_MIN"]
    check(m.call_default_min() == 30, "unset")


def test_music_is_paused_when_it_plays_and_not_resumed():
    r = new_relay(FakeSoloist("playing"))
    start_call(r)
    check("pause" in r.fake.verbs(), f"playing Soloist not paused: {r.fake.verbs()}")
    r.call.release("Okay.")
    check("play" not in r.fake.verbs(), "the music was resumed")
    r = new_relay(FakeSoloist("paused"))
    start_call(r)
    check(
        "pause" not in r.fake.verbs(), f"a paused Soloist was paused: {r.fake.verbs()}"
    )


def test_held_items_are_not_spoken_and_come_after_the_call_with_the_lead():
    r = new_relay()
    start_call(r)
    posts(r)
    spool_announce("The backup finished.")
    serve(r)
    check(queued(r) == [], f"an announcement was spoken in call mode: {queued(r)}")
    check(posts(r) == ["Iris: The backup finished."], "the room line must still go out")
    item = r.timers.add(1, "stretch")
    r.timers.fire(item)
    r.voice.say("Good morning. Here is your brief.", owner=m.Mark())
    r.voice.say(m.NOT_CAUGHT, 3, None, m.Mark())
    check(queued(r) == [], f"spoken in call mode: {queued(r)}")
    check(posts(r) == ["Iris: Reminder: stretch."], "the timer's room line")
    check(len(r.call.held) == 4, f"held: {r.call.held}")
    spool_session("Iris, call's over")
    serve(r)
    check(not m.CALL.exists(), ".call stayed after call_end")
    want = [
        m.CALL_LEAD,
        "The backup finished.",
        "Reminder: stretch.",
        "Good morning. Here is your brief.",
        m.NOT_CAUGHT,
    ]
    check(queued(r) == want, f"after the call: {queued(r)}")
    check(r.call.held == [], "the held list was not emptied")
    got = posts(r)
    check(got[-1] == "Iris: Call mode off.", f"room line for call_end: {got}")
    check(not any("Okay." in q for q in queued(r)), "Okay. said with items held")
    # said again afterwards: nothing is held now
    r.voice.say("Back to normal.")
    check(queued(r)[-1] == "Back to normal.", "speech after the call is held")


def test_the_queue_keeps_the_newest_ten():
    r = new_relay()
    start_call(r)
    for i in range(12):
        r.voice.say(f"Item {i}.")
    check(len(r.call.held) == m.CALL_HOLD_MAX == 10, f"{len(r.call.held)}")
    check(sum("queue full" in x for x in LOGS) == 2, f"two drops logged: {LOGS}")
    check(not any("Item 0" in x for x in LOGS), "an item's text was logged")
    spool_session("call's over")
    serve(r)
    want = [m.CALL_LEAD] + [f"Item {i}." for i in range(2, 12)]
    check(queued(r) == want, f"{queued(r)}")


def test_the_end_time_ends_call_mode_without_any_request():
    r = new_relay()
    start_call(r)
    r.voice.say("A timer went off.")
    serve(r)  # still on: nothing happens
    check(queued(r) == [] and m.CALL.exists(), "ended early")
    m.CALL.write_text(f"{time.time() - 1:.0f}\n")  # the time passes, nobody says a word
    serve(r)
    check(not m.CALL.exists(), "an expired .call was kept")
    check(queued(r) == [m.CALL_LEAD, "A timer went off."], f"{queued(r)}")
    serve(r)
    check(queued(r) == [m.CALL_LEAD, "A timer went off."], "said twice")
    # an expiry with nothing held says nothing at all
    r = new_relay()
    start_call(r)
    m.CALL.write_text(f"{time.time() - 1:.0f}\n")
    serve(r)
    check(not m.CALL.exists() and queued(r) == [], f"{queued(r)}")
    # an item said after the end time but before the serve loop looked goes out in order
    r = new_relay()
    start_call(r)
    r.voice.say("First.")
    m.CALL.write_text(f"{time.time() - 1:.0f}\n")
    r.voice.say("Second.")
    check(queued(r) == [m.CALL_LEAD, "First.", "Second."], f"{queued(r)}")


def test_a_stale_or_bad_call_file_is_deleted_and_a_future_one_kept():
    for content in ("", "\n", "soon", "nan", "inf", "-inf", "1 2", "1", "1e999"):
        r = new_relay()
        m.CALL.write_text(content)
        check(r.call.until() is None, f"{content!r} is no call mode")
        check(not m.CALL.exists(), f"{content!r}: the bad file was kept")
        r.voice.say("Said as usual.")
        check(queued(r) == ["Said as usual."], f"{content!r}: held")
    future = time.time() + 600
    r = new_relay()
    r.voice.start, r.fast.start_keepalive = (lambda: None), (lambda: None)  # no threads
    m.CALL.write_text(f"{time.time() - 60:.0f}\n")
    r.start()  # a relay restart with a stale .call
    check(not m.CALL.exists(), "a stale .call survived the start")
    m.CALL.write_text(f"{future:.0f}\n")
    r.start()
    check(m.CALL.exists() and any("still on" in x for x in LOGS), f"future: {LOGS}")
    r = m.Relay()
    check(r.call.until() is not None and m.CALL.exists(), "a future .call was dropped")
    r.voice.say("Held after a restart.")
    check(queued(r) == [], "not held after a restart")
    check(call_until() > time.time(), "rewritten")
    check(
        m.call_until("12.5\n", 10) == 12.5 and m.call_until("5", 10) is None, "pure fn"
    )
    check(m.call_until(None, 10) is None and m.call_until("nan", 10) is None, "pure fn")


def test_a_request_that_is_not_call_end_is_dropped_in_call_mode():
    r = new_relay()
    start_call(r)
    posts(r)
    kept = set(m.NOTES.iterdir())  # the call_start session's own json
    exchanges = len(r.history)  # and its exchange
    for text, origin in (
        ("Iris, what time is it", "wake"),
        ("pause the music", "follow"),
        ("what time is it", "armed"),
        ("stop the song", "heard"),
        ("Iris, I'm on a call", "wake"),
        ("Iris, call mom", "wake"),
    ):
        job = spool_session(text, origin, wav=True)
        serve(r)
        check(queued(r) == [] and posts(r) == [], f"{text!r}/{origin}: answered")
        check(
            set(m.NOTES.iterdir()) == kept,
            f"{text!r}: recording kept: {list(m.NOTES.iterdir())}",
        )
        check(not job.exists(), "json stayed in the spool")
    check(
        r.runs == {} and len(r.history) == exchanges and r.waiting == [],
        "a request ran",
    )
    check(sum("session dropped" in x for x in LOGS) == 6, f"{LOGS}")
    check(not any("what time" in x for x in LOGS), "the transcript was logged")
    check(
        m.CALL.exists() and "pause" not in r.fake.verbs(),
        "call mode ended or the music was paused",
    )
    # a follow session may end it, and a yes does not answer a question in call mode
    spool_session("call's over", "follow")
    serve(r)
    check(not m.CALL.exists(), "call_end from a follow session did not end call mode")


def test_call_end_with_nothing_held_says_okay():
    r = new_relay()
    start_call(r)
    posts(r)
    spool_session("Iris, I'm off the phone")
    serve(r)
    check(not m.CALL.exists(), ".call stayed")
    check(queued(r) == ["Okay."], f"{queued(r)}")
    check(posts(r)[-1] == "Iris: Call mode off.", "room line")
    # call_end outside call mode is harmless
    spool_session("Iris, call's over")
    serve(r)
    check(not m.CALL.exists(), "a .call appeared")
    # a request is run normally once the call is over
    spool_session("Iris, what time is it")
    serve(r)
    check(any("local time" in x for x in LOGS), f"not run after the call: {LOGS}")


def test_speech_queued_before_the_call_began_is_held_not_played():
    r = new_relay()
    r.voice.say("An old reply.", 4)
    r.voice.say("A timer is done.", 0, None, m.Mark())
    m.SPEAKING.touch()  # she is talking right now
    start_call(r)
    check(m.BARGE.exists(), "what is being said was not stopped")
    check(r.voice._q == [], f"still queued: {queued(r)}")
    check([h[1] for h in r.call.held] == ["An old reply.", "A timer is done."], "held")
    # an item that gets into the queue some other way is moved by the speaker itself
    m.BARGE.unlink()
    m.SPEAKING.unlink()
    r.voice._q.append((0, "Slipped in.", None, None, None))
    check(r.voice._next_item() is None, "the speaker took an item in call mode")
    check(r.voice._q == [], "the speaker left an item queued in call mode")
    check(r.call.held[-1][1] == "Slipped in.", "the item was not held")
    clip = m.Clip()
    r.voice._q.append((0, "With audio.", None, None, clip))
    r.voice._next_item()
    check(clip.dropped, "the audio made for a held item is not marked unwanted")
    check(r.voice._skipped((0, "With audio.", None, None, clip)), "must be skipped")


def test_the_open_question_reminder_is_not_spoken_over_a_call_command():
    for text, spoken in (
        ("Iris, I'm on a call", False),
        ("Iris, call's over", False),
        ("Iris, what time is it", True),
    ):
        r = new_relay()
        q = m.new_question("confirm", "r1", "s1", "Shall I?")
        q["spoken_at"] = time.time()
        r.questions.append(q)
        if "over" in text:
            start_call(r)
            del r.voice._q[:]
            r.call.held.clear()
        spool_session(text)
        serve(r)
        said = any(m.REMINDER == x for x in queued(r))
        check(
            said == spoken,
            f"{text!r}: reminder said={said}, want {spoken}: {queued(r)}",
        )
        check(q["reasks"] == (1 if spoken else 0), f"{text!r}: reasks {q['reasks']}")


def test_the_clips_played_while_a_run_works_wait_for_the_end_of_the_call():
    r = new_relay()
    (m.DATA / "working").mkdir(exist_ok=True)
    (m.DATA / "progress").mkdir(exist_ok=True)
    (m.DATA / "working" / "a.wav").write_bytes(b"RIFF")
    (m.DATA / "progress" / "web.wav").write_bytes(b"RIFF")
    played = []
    real = m.play_clip
    m.play_clip = played.append
    try:
        r.voice.play_working()
        r.voice.play_progress("web")
        check(len(played) == 2, f"clips outside a call: {played}")
        del played[:]
        start_call(r)
        r.voice.play_working()
        r.voice.play_progress("web")
        check(played == [], f"a clip was played in call mode: {played}")
    finally:
        m.play_clip = real


def test_questions_do_not_lapse_during_a_call_and_get_a_fresh_window_after():
    r = new_relay()
    old = time.time() - 10_000
    start_call(r)
    # the call has gone on for a long time: both questions are far past their lapse time
    approval = m.new_question("approval", "run1", "s1", "Allow it?")
    approval["asked_at"] = old
    confirm = m.new_question("confirm", "r2", "s1", "Shall I?")
    confirm["asked_at"], confirm["spoken_at"] = old, old
    r.questions.extend([approval, confirm])
    serve(r)
    serve(r)
    check(len(r.questions) == 2, f"a question lapsed in call mode: {LOGS}")
    check(not approval["closed"], "an approval was denied during the call")
    spool_session("Iris, call's over")
    serve(r)
    serve(r)
    check(len(r.questions) == 2, f"lapsed the moment the call ended: {LOGS}")
    for q in (approval, confirm):
        check(m.lapse_at(q) > time.time() + 100, "no fresh lapse window after the call")
    # outside a call the same old question does lapse (the control)
    r = new_relay()
    lapsed = m.new_question("confirm", "r3", "s1", "Shall I?")
    lapsed["asked_at"], lapsed["spoken_at"] = old, old
    r.questions.append(lapsed)
    serve(r)
    check(r.questions == [], "an old question must lapse outside a call")


def test_only_a_wake_session_starts_call_mode():
    r = new_relay()
    for origin in ("follow", "armed", "heard"):
        req = m.Utterance("I'm on the phone", origin)
        check(r.call_command(req) is None, f"{origin} can start call mode")
        check(intents_match("I'm on the phone", origin) is None, f"match {origin}")
    check(
        r.call_command(m.Utterance("I'm on the phone", "wake")) == "call_start", "wake"
    )
    for origin in ("wake", "follow"):
        check(r.is_call_end(m.Utterance("call's over", origin)), f"call_end {origin}")
    why = m.iris_intents.listener_intent(
        {"name": "call_start", "args": {}}, "I'm on the phone", "follow"
    )[1]
    check(why == "origin", f"a listener call_start for a follow session: {why!r}")
    # through the whole relay: the follow session starts nothing
    m.api = lambda *a, **k: {"run_id": "r1"}
    try:
        spool_session("I'm on the phone", "follow")
        serve(r)
    finally:
        m.api = forbidden
    check(not m.CALL.exists(), "a follow session started call mode")


def intents_match(text, origin):
    return m.iris_intents.match(text, origin)


def test_held_items_come_back_in_arrival_order_ahead_of_new_speech():
    r = new_relay()
    start_call(r)
    for seq, text in ((5, "Five."), (2, "Two."), (7, "Seven."), (0, "Zero.")):
        r.voice.say(text, seq)
    spool_session("Iris, call's over")
    serve(r)
    check(
        queued(r) == [m.CALL_LEAD, "Five.", "Two.", "Seven.", "Zero."], f"{queued(r)}"
    )
    check({item[0] for item in r.voice._q} == {0}, "re-queued by request number")


def test_an_item_arriving_while_the_call_ends_is_never_stranded():
    import threading

    for _ in range(5):
        r = new_relay()
        start_call(r)
        said = []
        gate = threading.Event()

        def worker(r=r, said=said, gate=gate):
            gate.set()
            for i in range(300):
                r.voice.say(f"x{i}")
                said.append(f"x{i}")

        t = threading.Thread(target=worker)
        t.start()
        gate.wait()
        r.call.release("Okay.")
        t.join()
        texts = [x for x in queued(r) if x not in (m.CALL_LEAD, "Okay.")]
        check(r.call.held == [], f"stranded: {r.call.held}")
        check(
            texts == sorted(set(texts), key=lambda x: int(x[1:])), "order or duplicate"
        )
        check(
            not texts or texts[-1] == "x299",
            f"the last item went missing: {texts[-3:]}",
        )
        check(
            not ("Okay." in queued(r) and m.CALL_LEAD in queued(r)),
            "Okay. said although items were held",
        )


def test_a_call_start_that_cannot_write_its_file_is_posted_not_spoken():
    r = new_relay()
    good = m.CALL
    m.CALL = m.SPOOL / "no-such-dir" / ".call"
    try:
        spool_session("Iris, I'm on a call")
        serve(r)
    finally:
        m.CALL = good
    check(queued(r) == [], f"the failure was spoken: {queued(r)}")
    got = [x for x in posts(r) if x.startswith("Iris:")]
    check(got and "could not start" in got[0], f"not posted: {got}")
    check(any("could not write .call" in x for x in LOGS), f"{LOGS}")


def test_a_dropped_firm_wake_posts_one_notice_every_two_minutes():
    r = new_relay()
    start_call(r)
    posts(r)
    m.CALL_WAKE.touch()
    serve(r)
    want = time.strftime("%H:%M", time.localtime(call_until()))
    check(
        posts(r) == [f"Iris: Still in call mode until {want}. Say: Iris, call's over."],
        "notice",
    )
    check(not m.CALL_WAKE.exists() and queued(r) == [], "file kept or notice spoken")
    m.CALL_WAKE.touch()
    serve(r)
    check(
        posts(r) == [] and not m.CALL_WAKE.exists(), "a second notice within 2 minutes"
    )
    r.call_notice_at = time.time() - m.CALL_NOTICE_EVERY_S - 1
    m.CALL_WAKE.touch()
    serve(r)
    check(len(posts(r)) == 1, "no notice after 2 minutes")
    # no call, no notice
    r.call.release(None)
    r.call_notice_at = 0.0
    m.CALL_WAKE.touch()
    serve(r)
    check(posts(r) == [] and not m.CALL_WAKE.exists(), "a notice outside call mode")


def test_call_end_gets_past_the_voiceprint_gate_in_call_mode():
    """In a busy room a wake that does not score as his voice is dropped before anything
    runs. In call mode "call's over" is the one command that must get through, so the gate
    does not judge it; everything else is dropped in call mode as before, and outside call
    mode the gate judges "call's over" like any other session."""
    r = new_relay()
    start_call(r)
    scores = []

    def not_his_voice(wav):
        scores.append(wav)
        return -0.3

    r.voiceprint = m.VoiceprintGate(not_his_voice)
    for origin in ("wake", "follow"):
        spool_session("what time is it", origin, wav=True, busy=5)
        serve(r)
        check(m.CALL.exists() and queued(r) == [], f"{origin}: another command ran")
    check(
        len(scores) == 2, f"other sessions were not judged by the gate: {len(scores)}"
    )
    scores.clear()
    spool_session("Iris, call's over", "wake", wav=True, busy=5)
    serve(r)
    check(not m.CALL.exists(), f"the gate dropped call's over: {LOGS[-4:]}")
    check(scores == [], "the gate judged call's over")
    check(queued(r) == ["Okay."], f"{queued(r)}")
    # a follow-up "call's over" in a busy room gets through too
    r.voiceprint = m.VoiceprintGate(
        lambda wav: 0.5
    )  # his voice, to start the next call
    start_call(r)
    r.voiceprint = m.VoiceprintGate(not_his_voice)
    spool_session("call's over", "follow", wav=True, busy=5)
    serve(r)
    check(not m.CALL.exists(), f"a follow-up call's over was dropped: {LOGS[-4:]}")
    # outside call mode the gate judges it like any other session
    del r.voice._q[:]
    spool_session("Iris, call's over", "wake", wav=True, busy=5)
    serve(r)
    check(
        len(scores) == 1 and queued(r) == [], f"scored {len(scores)}, said {queued(r)}"
    )
    check(any("dropped, not his voice" in line for line in LOGS), f"{LOGS[-4:]}")


def test_the_call_start_phrase_wins_over_what_the_far_end_says_next():
    r = new_relay()
    t0 = time.time()
    start_call(r, "Iris, I'm on a call for 10 minutes yeah so anyway he said")
    check(abs(call_until() - (t0 + 600)) < 5, "the spoken length after the phrase")
    check(r.runs == {}, "a Hermes run was started")


def test_the_announced_end_is_the_minute_in_the_call_file():
    # Started 0.6 s before a minute boundary: rounding the end time to whole seconds for the
    # file moves it into the next minute. start() must return the value it wrote, because
    # that is what the reply ("Call mode on until HH:MM.") formats.
    real = m.time.time
    base = (int(real()) // 60) * 60 + 59.6
    r = new_relay()
    try:
        m.time.time = lambda: base
        until = r.call.start(30)
    finally:
        m.time.time = real
    written = int(m.CALL.read_text())
    check(until == written, f"start() returned {until}, the file holds {written}")
    check(
        time.strftime("%H:%M", time.localtime(until))
        == time.strftime("%H:%M", time.localtime(written)),
        "announced and written minutes differ",
    )
    m.CALL.unlink(missing_ok=True)


sandbox()
test_call_start_writes_the_end_time_and_says_nothing()
test_a_spoken_length_and_the_env_default()
test_music_is_paused_when_it_plays_and_not_resumed()
test_held_items_are_not_spoken_and_come_after_the_call_with_the_lead()
test_the_queue_keeps_the_newest_ten()
test_the_end_time_ends_call_mode_without_any_request()
test_a_stale_or_bad_call_file_is_deleted_and_a_future_one_kept()
test_a_request_that_is_not_call_end_is_dropped_in_call_mode()
test_call_end_with_nothing_held_says_okay()
test_speech_queued_before_the_call_began_is_held_not_played()
test_the_open_question_reminder_is_not_spoken_over_a_call_command()
test_the_clips_played_while_a_run_works_wait_for_the_end_of_the_call()
test_questions_do_not_lapse_during_a_call_and_get_a_fresh_window_after()
test_only_a_wake_session_starts_call_mode()
test_held_items_come_back_in_arrival_order_ahead_of_new_speech()
test_an_item_arriving_while_the_call_ends_is_never_stranded()
test_a_call_start_that_cannot_write_its_file_is_posted_not_spoken()
test_a_dropped_firm_wake_posts_one_notice_every_two_minutes()
test_call_end_gets_past_the_voiceprint_gate_in_call_mode()
test_the_call_start_phrase_wins_over_what_the_far_end_says_next()
test_the_announced_end_is_the_minute_in_the_call_file()
print("ok: call mode (start, hold, release, expiry, stale file, dropped requests)")
