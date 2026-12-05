"""Run: python3 -I services/iris-voice-relay/tests/test_threads.py (from the repo root).

The relay's background threads must survive failures: a watcher that hits an error still
frees its run slot, the poster keeps posting after a failed send, the speaker cleans up
after a failed turn, and an unreadable spool file is moved aside instead of retried.
Everything is stubbed; no network, no audio, no files outside a temporary directory.
"""

import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker, guarded, is_stub

guard_speaker()  # before the relay loads: no test may reach the desk speaker


spec = importlib.util.spec_from_file_location(
    "iris_voice_relay",
    pathlib.Path(__file__).resolve().parent.parent / "iris_voice_relay.py",
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

REAL_RUN = subprocess.run
REAL_POPEN = subprocess.Popen
REAL_WATCHER = m.RunWatcher
REAL_API = m.api


STARTED = []  # request ids the stub watcher was created for


class StubWatcher:
    """Stands in for the watcher of a request started from the waiting queue."""

    def __init__(self, relay, rid, session, test, seq):
        STARTED.append(rid)

    def run(self):
        pass


def raising(exc):
    def fail(*args, **kwargs):
        raise exc

    return fail


def sandbox():
    os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)
    """Point the relay's control files at a fresh temporary directory."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-relay-test-"))
    for sub in ("spool", "notes"):
        (tmp / sub).mkdir()
    m.SPOOL, m.NOTES = tmp / "spool", tmp / "notes"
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
    os.environ["IRIS_BG_DIR"] = str(tmp / "background")  # never the real one
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")  # never a real synthesiser
    return tmp


def relay_with_run(waiting):
    """A relay with one run in progress (r1) and `waiting` queued, one slot in total."""
    m.MAX_PARALLEL = 1
    m.api = lambda method, path, body=None, timeout=30: (
        {"run_id": "r2"} if method == "POST" else raising(OSError("api down"))()
    )
    m.read_events = lambda rid, events: None
    m.RunWatcher = StubWatcher
    r = m.Relay()
    r.runs["r1"] = {"session": "s1", "text": "first", "seq": 1, "started": time.time()}
    r.waiting.extend(m.Utterance(text) for text in waiting)
    return r


def run_watcher(relay, first_event):
    w = REAL_WATCHER(relay, "r1", "s1", False, 1)
    w.events.put(first_event)
    w.run()


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def test_the_guard_leaves_nothing_real_in_reach():
    """guard_speaker() ran before the relay loaded: the relay's own settings are the guard's,
    a command a test forgot to fake runs a stub, and the real Hermes call fails at once."""
    check(guarded(), "the speaker guard is not in place")
    check(m.DATA.name.startswith("iris-test-data-"), f"IRIS_DATA_DIR is {m.DATA}")
    check(m.API.startswith("http://127.0.0.1:9"), f"HERMES_API is {m.API}")
    check(not m.ENV_FILE.exists(), f"HERMES_ENV_FILE is {m.ENV_FILE}")
    for name in (
        "pw-play",
        "playerctl",
        "soloist",
        "hermes",
        "iris-matrix-send",
        "iris-tts",
    ):
        check(is_stub(name), f"{name} on PATH is not the guard's stub")
    stubs = ([m.IRIS_MATRIX_SEND, "-q"], [m.soloist_bin(), "ctl", "status"], [m.TTS[0]])
    for argv in (["pw-play", "x.wav"], ["playerctl", "-l"], *stubs):
        done = REAL_RUN(argv, capture_output=True, text=True)
        check(done.returncode == 0 and done.stdout == "", f"{argv} is not a stub")
    try:
        REAL_API("GET", "/health")
    except FileNotFoundError:
        return
    raise SystemExit("FAIL a real Hermes call got as far as the network or the key")


def test_watcher_error_frees_slot(first_event, label):
    STARTED.clear()
    r = relay_with_run(["second"])
    run_watcher(r, first_event)
    check("r1" not in r.runs, f"{label}: finished run left in runs")
    check(
        "r2" in r.runs and STARTED == ["r2"],
        f"{label}: waiting request not started",
    )
    check(not r.waiting, f"{label}: waiting queue not drained")
    check(
        r.voice._q and r.voice._q[0][1] == m.LOST_REPLY,
        f"{label}: fallback reply not spoken",
    )


def test_poster_survives_timeout():
    v = m.Voice(list)
    m.room_id = lambda: "!room:example.org"
    sent = []

    def fake_run(cmd, **kwargs):
        # a post's text is on stdin; its recording is the last argument
        sent.append(kwargs["input"] if cmd[-1] == "-" else cmd[-1])
        if len(sent) == 1:
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, 0)

    subprocess.run = fake_run
    try:
        v.post("first", media="/tmp/a.wav")
        v.post("second")
        v._post_next()
        v._post_next()
    finally:
        subprocess.run = REAL_RUN
    check(sent == ["first", "MEDIA:/tmp/a.wav", "second"], f"poster sent {sent}")


def test_speaker_survives_failures():
    v = m.Voice(list)
    subprocess.run = raising(subprocess.TimeoutExpired("tts", 120))
    try:
        v.say("one")
        v._speak_next()
        subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 0)
        subprocess.Popen = raising(OSError("no player"))
        v.say("two")
        v._speak_next()
    finally:
        subprocess.run, subprocess.Popen = REAL_RUN, REAL_POPEN
    check(not m.SPEAKING.exists(), ".speaking left behind after a failed turn")
    check(
        v._speech.acquire(blocking=False), "speech lock still held after a failed turn"
    )
    v._speech.release()


def test_bad_spool_file_moved_aside():
    r = relay_with_run([])
    bad = m.SPOOL / "1.json"
    bad.write_text("{not json")
    r.take_job(bad)
    check(not bad.exists(), "bad spool file still in the spool")
    check(
        (m.NOTES / "1.json.bad").is_file(), "bad spool file not moved to notes as .bad"
    )
    check(len(r.voice._q) == 1, "error should be spoken exactly once")


sandbox()
test_the_guard_leaves_nothing_real_in_reach()
test_watcher_error_frees_slot({"event": "run.completed"}, "api error")
test_watcher_error_frees_slot(5, "non-dict event")
test_poster_survives_timeout()
test_speaker_survives_failures()
test_bad_spool_file_moved_aside()
check(guarded(), "the speaker guard is not in place: a command on PATH is real")
print("ok: watcher, poster, speaker and spool recovery")
