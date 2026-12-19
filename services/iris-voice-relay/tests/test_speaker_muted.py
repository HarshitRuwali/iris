"""A spoken reply that nobody can hear still reaches the voice notes room.
Run: python3 -I services/iris-voice-relay/tests/test_speaker_muted.py (from the repo root).

The sink replies play on (IRIS_SINK, else the default sink) is asked with `wpctl get-volume`:
"[MUTED]" or a volume under 0.05 counts as silent, and so does a card whose own playback
switch is off or whose playback volume is at the minimum (iris_speaker, read through libasound;
a speakerphone with a bogus dB range gets 0 at any sink volume under 100 %). Anything else, a
failing or missing or slow wpctl, a card that cannot be read and unreadable output included,
counts as audible. The answer is reused for 10 s. While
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
HW = {"speaker": None, "asked": []}  # what the card's mixer says (None: cannot be read)
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-speaker-muted-test-"))
NOTE = "(speaker muted) "


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


SINK_NAME = "alsa_output.usb-Example_Speakerphone-00.analog-stereo"
STATUS = f" ├─ Sinks:\n │  *   35. {SINK_NAME} [vol: 1.00]\n"


def fake_run(cmd, **kwargs):
    """wpctl behaves like WirePlumber 0.5: `get-volume` takes a node id or an @DEFAULT_...@
    alias and refuses a node name, `status -n` lists the nodes. The answer comes from
    SINK_STATE; iris-matrix-send records the message; nothing else runs."""
    if cmd[0] == "wpctl":
        WPCTL.append(cmd)
        check(
            kwargs.get("timeout") == 0.5, f"wpctl without the 0.5 s timeout: {kwargs}"
        )
        if SINK_STATE["raise"] is not None:
            raise SINK_STATE["raise"]
        if cmd[1] == "status":
            return subprocess.CompletedProcess(cmd, 0, STATUS, "")
        target = cmd[2]
        if not (target.isdigit() or target.startswith("@")):
            return subprocess.CompletedProcess(cmd, 1, "", "is not a valid number")
        return subprocess.CompletedProcess(
            cmd, SINK_STATE["code"], SINK_STATE["answer"], ""
        )
    check(cmd[0] == m.IRIS_MATRIX_SEND, f"unexpected command {cmd}")
    SENT.append(kwargs["input"] if cmd[-1] == "-" else cmd[4])
    return subprocess.CompletedProcess(cmd, 0, "", "")


def fake_hw_read(sink="", timeout=None, **kwargs):
    """iris_speaker.read: the card's mixer is never opened by a test."""
    HW["asked"].append((sink, timeout))
    return HW["speaker"]


def card(**kw):
    """A hardware reading: the EMEET with its soft-mixer rule and PCM 40 unless told."""
    base = {
        "card": 2,
        "element": "PCM",
        "value": 40,
        "vmin": 0,
        "vmax": 100,
        "switch": True,
        "db_min": 0,
        "db_max": 39,
        "soft_mixer": True,
    }
    base.update(kw)
    return m.iris_speaker.Speaker(**base)


def sink(answer="Volume: 0.95\n", code=0, error=None, fresh=True, hw=None):
    """Set what wpctl says and what the card's mixer says; `fresh` forgets the cached check."""
    HW["speaker"] = hw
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
    del SENT[:], WPCTL[:], LOGS[:], HW["asked"][:]
    m.iris_speaker.reset()
    sink()
    subprocess.run = fake_run
    m.iris_speaker.read = fake_hw_read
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
    # a named sink (IRIS_SINK is a node name) is asked by its id: wpctl refuses a name
    old = m.SINK
    m.SINK = SINK_NAME
    try:
        sink("Volume: 0.00 [MUTED]\n")
        del WPCTL[:]
        check(m.speaker_silent() is True, "a muted named sink is silent")
        asked = [c for c in WPCTL if c[1] == "get-volume"]
        check(asked == [["wpctl", "get-volume", "35"]], f"{WPCTL}")
        check(
            not any(SINK_NAME in c[2:] for c in WPCTL), f"a name reached wpctl: {WPCTL}"
        )
        sink("Volume: 0.60\n")
        check(m.speaker_silent() is False, "an audible named sink is not silent")
        check(
            len([c for c in WPCTL if c[1] == "status"]) == 1,
            "the id is looked up once, not on every check",
        )
        # a name wpctl does not list counts as audible
        m.SINK = "alsa_output.unlisted"
        sink("Volume: 0.00 [MUTED]\n")
        check(m.speaker_silent() is False, "an unlisted sink name fails open")
    finally:
        m.SINK = old
        done()


def test_the_hardware_is_silent_whatever_pipewire_says():
    # the measured failure: sink 0.95, not muted, and the card's PCM at 0
    new_relay()
    sink("Volume: 0.95\n", hw=card(value=0, soft_mixer=False))
    check(m.speaker_silent() is True, "a hardware PCM at its minimum is silent")
    check(HW["asked"] == [("", m.SPEAKER_HW_TIMEOUT_S)], f"asked {HW['asked']}")
    sink("Volume: 0.95\n", hw=card(switch=False))
    check(m.speaker_silent() is True, "a playback switch that is off is silent")
    sink("Volume: 0.95\n", hw=card(value=40))
    check(m.speaker_silent() is False, "PCM 40 with the soft mixer is audible")
    sink("Volume: 0.95\n", hw=card(switch=None, value=100, soft_mixer=False))
    check(
        m.speaker_silent() is False,
        "a card with no switch and its volume up is audible",
    )
    sink("Volume: 0.95\n", hw=None)
    check(m.speaker_silent() is False, "a card that cannot be read counts as audible")
    sink("Volume: 0.95\n", hw=card(value=0))
    m.iris_speaker.read = lambda *a, **k: (_ for _ in ()).throw(OSError("mixer"))
    try:
        check(m.speaker_silent() is False, "a failing reader counts as audible")
    except OSError:
        check(False, "a failing hardware read reached the caller")
    done()


def test_the_hardware_is_not_asked_when_wpctl_already_says_silent_or_fails():
    new_relay()
    sink("Volume: 0.40 [MUTED]\n", hw=card(value=0))
    check(
        m.speaker_silent() is True and HW["asked"] == [],
        "a muted sink needs no mixer read",
    )
    sink("Volume: 0.40\n", code=1, hw=card(value=0))
    check(
        m.speaker_silent() is False and HW["asked"] == [], "a failing wpctl fails open"
    )
    done()


def test_a_hardware_silent_speaker_posts_the_reply_with_the_note():
    r = new_relay()
    sink("Volume: 0.95\n", hw=card(value=0, soft_mixer=False))
    r.local.finish(m.Utterance("what time is it"), "It is noon.", None)
    speak_all(r)
    sent = drain(r)
    noon = [x for x in sent if "It is noon." in x]
    check(noon == [f"{NOTE}Iris: It is noon."], f"posted {sent}")
    check(LOGS.count("speaker muted: reply posted to Matrix") == 1, f"log: {LOGS}")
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
