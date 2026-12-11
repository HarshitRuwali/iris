"""A spoken reply that nobody can hear still reaches the voice notes room.
Run: python3 -I services/iris-voice-relay/tests/test_speaker_muted.py (from the repo root).

The sink replies play on (IRIS_SINK, else the default sink) is asked with `wpctl get-volume`:
"[MUTED]" or a volume under 0.05 counts as silent, anything else, a failing or missing or
slow wpctl and unreadable output included, as audible. The answer is reused for 10 s. While
the speaker is silent every spoken text reaches the room once, with "(speaker muted) " in
front: a post the exchange makes anyway (local command, Hermes reply, announcement, timer)
gets the note, and a text nothing posts is posted by the speaker. A test session ("test":
true) is neither posted nor checked. Everything is stubbed: `subprocess.run` answers wpctl and
stands in for iris-matrix-send, and no audio is made."""

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile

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
REAL_RUN = subprocess.run
LOGS = []
m.log = LOGS.append
NOTES_ID = "!notes:example.org"
SENT = []  # the message of every post iris-matrix-send was asked for
WPCTL = []  # the argv of every wpctl call
SINK_STATE = {"answer": "Volume: 0.95\n", "code": 0, "raise": None}
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-speaker-muted-test-"))
NOTE = "(speaker muted) "


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def fake_run(cmd, **kwargs):
    """wpctl answers SINK_STATE; iris-matrix-send records the message; nothing else runs."""
    if cmd[0] == "wpctl":
        WPCTL.append(cmd)
        check(
            kwargs.get("timeout") == 0.5, f"wpctl without the 0.5 s timeout: {kwargs}"
        )
        if SINK_STATE["raise"] is not None:
            raise SINK_STATE["raise"]
        return subprocess.CompletedProcess(
            cmd, SINK_STATE["code"], SINK_STATE["answer"], ""
        )
    check(cmd[0] == m.IRIS_MATRIX_SEND, f"unexpected command {cmd}")
    SENT.append(kwargs["input"] if cmd[-1] == "-" else cmd[4])
    return subprocess.CompletedProcess(cmd, 0, "", "")


def sink(answer="Volume: 0.95\n", code=0, error=None, fresh=True):
    """Set what wpctl says; `fresh` forgets the cached check."""
    SINK_STATE.update(answer=answer, code=code)
    SINK_STATE["raise"] = error
    if fresh:
        m.SPEAKER_CHECK["at"] = None


def new_relay():
    """A relay on empty files, the notes room fixed, wpctl and the poster faked, and no
    audio made (the synthesiser fails, so nothing is played)."""
    m.SPOOL = TMP / "spool"
    m.SPOOL.mkdir(exist_ok=True)
    m.FOLLOW, m.PENDING = m.SPOOL / ".follow", m.SPOOL / ".pending"
    m.NOTES = TMP / "notes"
    m.NOTES.mkdir(exist_ok=True)
    m.room_id = lambda: NOTES_ID
    m.WORK_ROOM_FILE = TMP / "work-room"
    m.WORK_ROOM_FILE.unlink(missing_ok=True)
    m.WORK_TERMS_FILE = TMP / "work-terms.json"
    m.WORK_TERMS_FILE.write_text(json.dumps({"terms": []}))
    m.WORK_RUNS = TMP / "work-runs"
    m.WORK_RUNS.mkdir(exist_ok=True)
    m._terms.update(mtime=False, regex=None)
    del SENT[:], WPCTL[:], LOGS[:]
    sink()
    subprocess.run = fake_run
    r = m.Relay()
    r.voice.synthesize = lambda text: (None, 0.0)
    return r


def speak_all(r):
    """The speaker thread's body, until nothing is queued."""
    while r.voice._q:
        r.voice._speak_next()


def drain(r):
    """The poster thread's body, once per queued post."""
    for _ in range(r.voice._posts.qsize()):
        r.voice._post_next()
    return list(SENT)


def done():
    subprocess.run = REAL_RUN


def test_the_volume_text_is_read_the_way_wpctl_prints_it():
    cases = {
        "Volume: 0.95\n": False,
        "Volume: 0.40 [MUTED]\n": True,
        "Volume: 1.00 [MUTED]": True,
        "Volume: 0.04\n": True,
        "Volume: 0.00\n": True,
        "Volume: 0.05\n": False,
        "Volume: 1.20\n": False,
        "": False,
        "garbage": False,
        "Volume: loud": False,
    }
    for text, silent in cases.items():
        check(m.volume_is_silent(text) is silent, f"{text!r} should be silent={silent}")


def test_the_check_asks_the_sink_and_fails_open():
    new_relay()
    sink("Volume: 0.40 [MUTED]\n")
    check(m.speaker_silent() is True, "a muted sink is silent")
    check(WPCTL == [["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"]], f"{WPCTL}")
    sink("Volume: 0.02\n")
    check(m.speaker_silent() is True, "a sink turned right down is silent")
    sink("Volume: 0.60\n")
    check(m.speaker_silent() is False, "an audible sink is not silent")
    sink("garbage")
    check(m.speaker_silent() is False, "unreadable output counts as audible")
    sink("Volume: 0.00 [MUTED]\n", code=1)
    check(m.speaker_silent() is False, "a failing wpctl counts as audible")
    sink(error=FileNotFoundError("wpctl"))
    check(m.speaker_silent() is False, "a missing wpctl counts as audible")
    sink(error=subprocess.TimeoutExpired("wpctl", 0.5))
    check(m.speaker_silent() is False, "a slow wpctl counts as audible")
    # a named sink is the one that is asked
    old = m.SINK
    m.SINK = "alsa_output.desk"
    try:
        sink("Volume: 0.60\n")
        del WPCTL[:]
        m.speaker_silent()
        check(WPCTL == [["wpctl", "get-volume", "alsa_output.desk"]], f"{WPCTL}")
    finally:
        m.SINK = old
        done()


def test_the_check_is_reused_for_ten_seconds():
    new_relay()
    sink("Volume: 0.40 [MUTED]\n")
    check(m.speaker_silent() and len(WPCTL) == 1, "first check")
    sink("Volume: 0.90\n", fresh=False)  # unmuted, but the answer is still fresh
    for _ in range(5):
        check(m.speaker_silent() is True, "a fresh check was not reused")
    check(len(WPCTL) == 1, f"wpctl called again inside the window: {len(WPCTL)}")
    m.SPEAKER_CHECK["at"] -= m.SPEAKER_CHECK_TTL_S + 1  # the window is over
    check(m.speaker_silent() is False and len(WPCTL) == 2, "an old check was reused")
    done()


def test_a_local_reply_is_posted_once_with_the_note_when_muted():
    r = new_relay()
    sink("Volume: 0.40 [MUTED]\n")
    r.local.finish(m.Utterance("what time is it"), "It is noon.", None)
    speak_all(r)
    sent = drain(r)
    noon = [s for s in sent if "It is noon." in s]
    check(noon == [f"{NOTE}Iris: It is noon."], f"posted {sent}")
    check(
        not any(s.startswith(NOTE + "You") for s in sent), f"his words got it: {sent}"
    )
    check(
        LOGS.count("speaker muted: reply posted to Matrix") == 1
        and not any("noon" in x for x in LOGS),
        f"log: {LOGS}",
    )
    done()


def test_a_hermes_reply_that_is_posted_anyway_gets_the_note_and_no_second_post():
    r = new_relay()
    sink("Volume: 0.00 [MUTED]\n")
    req = m.Utterance("what is the capital of France")
    with r.lock:
        seq = r.register_run("r1", "iris-voice-1", req)
    r.finish_run("r1", "iris-voice-1", "The capital is Paris.", False, seq)
    speak_all(r)
    sent = drain(r)
    paris = [s for s in sent if "Paris" in s and "capital of" not in s]
    check(paris == [f"{NOTE}Iris: The capital is Paris."], f"posted {sent}")
    done()


def test_a_streamed_reply_is_posted_whole_once_after_its_sentences_were_said():
    r = new_relay()
    sink("Volume: 0.00 [MUTED]\n")
    req = m.Utterance("tell me about Paris")
    with r.lock:
        seq = r.register_run("r1", "iris-voice-1", req)
    stream = m.ReplyStream(r, "r1", seq)
    stream.hand(
        "Paris is in France."
    )  # said while the reply arrives, before it is posted
    speak_all(r)
    check(SENT == [] and r.voice._posts.qsize() == 0, "a streamed sentence was posted")
    r.finish_run("r1", "iris-voice-1", "Paris is in France.", False, seq, stream=stream)
    speak_all(r)
    sent = [s for s in drain(r) if "Paris is in" in s]
    check(sent == [f"{NOTE}Iris: Paris is in France."], f"posted {sent}")
    done()


def test_an_announcement_and_a_timer_are_posted_once_with_the_note():
    r = new_relay()
    sink("Volume: 0.40 [MUTED]\n")
    path = m.SPOOL / "1700000000001.json"
    path.write_text(json.dumps({"announce": "The backup finished."}))
    r.serve_once()
    speak_all(r)
    sent = drain(r)
    check(sent == [f"{NOTE}Iris: The backup finished."], f"announce: {sent}")
    r = new_relay()
    sink("Volume: 0.40 [MUTED]\n")
    r.voice.say("Your 5 minute timer is done.")
    r.voice.post(
        "Iris: Your 5 minute timer is done.", spoken="Your 5 minute timer is done."
    )
    speak_all(r)
    sent = drain(r)
    check(sent == [f"{NOTE}Iris: Your 5 minute timer is done."], f"timer: {sent}")
    done()


def test_a_spoken_text_nothing_posts_is_posted_by_the_speaker():
    r = new_relay()
    sink("Volume: 0.40 [MUTED]\n")
    r.say_failure(RuntimeError("secret detail"))  # said as FAILED_HERE, posted nowhere
    r.voice.say(m.SLOW_NOTICE)
    speak_all(r)
    sent = drain(r)
    check(
        sent == [f"{NOTE}Iris: {m.FAILED_HERE}", f"{NOTE}Iris: {m.SLOW_NOTICE}"],
        f"posted {sent}",
    )
    check(not any("secret detail" in x for x in LOGS if x.startswith("speaker")), "log")
    # the same line said twice is posted twice: nothing stands for either
    r.voice.say(m.SLOW_NOTICE)
    r.voice.say(m.SLOW_NOTICE)
    speak_all(r)
    check(len(drain(r)) == 4, f"posted {SENT}")
    done()


def test_nothing_extra_happens_when_the_speaker_is_audible():
    r = new_relay()
    sink("Volume: 0.80\n")
    r.local.finish(m.Utterance("what time is it"), "It is noon.", None)
    r.voice.say(m.SLOW_NOTICE)
    speak_all(r)
    sent = drain(r)
    check(sent == ["You: what time is it", "Iris: It is noon."], f"posted {sent}")
    check("speaker muted: reply posted to Matrix" not in LOGS, f"log: {LOGS}")
    done()


def test_a_test_session_is_neither_posted_nor_checked():
    r = new_relay()
    sink("Volume: 0.00 [MUTED]\n")
    req = m.Utterance("what is the capital of France")
    with r.lock:
        seq = r.register_run("r1", "iris-voice-1", req)
    r.finish_run("r1", "iris-voice-1", "The capital is Paris.", True, seq)
    path = m.SPOOL / "1700000000002.json"
    path.write_text(json.dumps({"announce": "The backup finished.", "test": True}))
    r.serve_once()
    speak_all(r)
    check(drain(r) == [] and WPCTL == [], f"posted {SENT}, asked {WPCTL}")
    check(r.voice._q == [], "a test session was queued to be spoken")
    done()


if __name__ == "__main__":
    os.environ["IRIS_FAST"] = "0"
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok speaker muted")
