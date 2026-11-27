"""What other programs hand the relay through the spool: announcements, the mic notice and the
listener's "bare" key.
Run: python3 -I services/iris-voice-relay/tests/test_announce.py (from the repo root).

A spool json file {"announce": text} (written by the background-job skill, say) is not a
session: it is said at once and posted, starts no Hermes run, joins no history and is
deleted; a text that is empty, no string or longer than ANNOUNCE_MAX_CHARS is dropped; with
"test": true it only logs. The control file .mic-silent (written by iris-listen, one word)
makes the room get a line that her microphone went quiet, at most once a minute (posted,
never spoken: he may be on a call), and is deleted even when it cannot be read.
Everything is stubbed: no Hermes, no audio, only files in a temporary directory."""

import importlib.util
import json
import os
import pathlib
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
    os.environ["IRIS_VOICEPRINT_SOCKET"] = "off"  # never the live voiceprint scorer
    spec.loader.exec_module(mod)
    return mod


m = load("iris_voice_relay")
if not isinstance(m.MIC_SILENT, pathlib.Path):
    raise SystemExit("FAIL MIC_SILENT is no longer a control file path")
LOGS = []
m.log = LOGS.append
API_CALLS = []  # (method, path) of every Hermes API call
COUNTER = [0]


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-announce-test-"))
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
    os.environ["IRIS_TTS_SOCKET"] = str(tmp / "no-tts.sock")  # never a real synthesiser


def fake_api(method, path, body=None, timeout=30):
    API_CALLS.append((method, path))
    return {"run_id": f"r{len(API_CALLS)}"}


class NoWatcher:
    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


m.api, m.RunWatcher = fake_api, NoWatcher


def new_relay():
    """A relay on an empty spool and voice-notes (earlier cases leave nothing behind)."""
    for folder in (m.SPOOL, m.NOTES):
        for path in folder.iterdir():
            path.unlink()
    r = m.Relay()
    del API_CALLS[:], LOGS[:]
    return r


def spool_file(content):
    """A spool json (a dict, or any text) named like the listener's: <ms>.json."""
    COUNTER[0] += 1
    path = m.SPOOL / f"{1_700_000_000_000 + COUNTER[0]}.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def queued(r):
    return [item[1] for item in r.voice._q]


def posts(r):
    return [r.voice._posts.get_nowait()[0] for _ in range(r.voice._posts.qsize())]


def nothing_else_happened(r, label):
    check(API_CALLS == [], f"{label}: a Hermes call was made: {API_CALLS}")
    check(r.runs == {} and r.history == [], f"{label}: a run or history entry")
    check(r.waiting == [] and r.questions == [], f"{label}: a request or question")
    check(
        list(m.NOTES.iterdir()) == [],
        f"{label}: voice-notes got {list(m.NOTES.iterdir())}",
    )


def test_an_announcement_is_spoken_and_posted_and_starts_no_run():
    r = new_relay()
    job = spool_file({"announce": "  The energy research is done.  "})
    r.serve_once()
    check(queued(r) == ["The energy research is done."], f"spoken: {queued(r)}")
    check(r.voice._q[0][0] == 0, f"not said at once: seq {r.voice._q[0][0]}")
    check(posts(r) == ["Iris: The energy research is done."], "not posted")
    check(not job.exists(), "the announce file was kept")
    nothing_else_happened(r, "announce")
    check(
        any(x.startswith("announce (") for x in LOGS)
        and not any("energy" in x for x in LOGS),
        f"{LOGS}",
    )
    # it goes ahead of a reply that is held back behind a running request
    r = new_relay()
    r.runs["r1"] = {"session": "s1", "text": "t", "seq": 1, "started": time.time()}
    r.voice.say("A Hermes reply that is held back.", 2)
    spool_file({"announce": "The backup finished."})
    r.serve_once()
    item = r.voice._next_item()
    check(item and item[:2] == (0, "The backup finished."), f"{item}")
    check(r.voice._next_item() is None, "the held-back reply was spoken as well")
    # it is part of neither the conversation nor the next request's context
    check(r.recent_history() == [], f"{r.recent_history()}")
    # a text with markup is cleaned the way every spoken text is
    check(
        m.speech_text("Friday is the deadline.") == "On Friday is the deadline.",
        "guard",
    )


def test_a_text_that_cannot_be_said_is_dropped():
    bad = {
        "empty": "",
        "empty (blanks)": "   \n ",
        "too long": "x" * (m.ANNOUNCE_MAX_CHARS + 1),
        "not a string": 42,
        "not a string (list)": ["Hello there."],
        "not a string (null)": None,
    }
    for reason, text in bad.items():
        r = new_relay()
        job = spool_file({"announce": text})
        r.serve_once()
        check(queued(r) == [] and posts(r) == [], f"{reason}: spoken or posted")
        check(not job.exists(), f"{reason}: the file stayed in the spool")
        want = f"announce dropped ({reason.split(' (')[0]})"
        check(want in LOGS, f"{reason}: want {want!r} in {LOGS}")
        check(not any("xxxx" in x for x in LOGS), f"{reason}: the text was logged")
        nothing_else_happened(r, reason)
    # the limit itself is fine
    r = new_relay()
    spool_file({"announce": "y" * m.ANNOUNCE_MAX_CHARS})
    r.serve_once()
    check(
        len(queued(r)) == 1 and len(posts(r)) == 1, "a 300 character text was dropped"
    )
    # a file that is not json is still moved aside, as before
    r = new_relay()
    job = spool_file("{not json")
    r.serve_once()
    check(not job.exists() and (m.NOTES / (job.name + ".bad")).exists(), "quarantine")
    # a session file is still a session (no "announce" key)
    r = new_relay()
    job = spool_file(
        {"text": "Iris, what time is it", "audio": "gone.wav", "origin": "wake"}
    )
    r.serve_once()
    check(any(x.startswith("session (") for x in LOGS), f"not a session: {LOGS}")
    deadline = time.time() + 5
    while time.time() < deadline and not any(x.startswith("local time") for x in LOGS):
        time.sleep(0.02)
    check(
        any(x.startswith("local time") for x in LOGS),
        f"the command did not run: {LOGS}",
    )
    check(
        (m.NOTES / job.name).exists(), "the session json was not moved to voice-notes"
    )


def test_a_test_announcement_only_logs():
    r = new_relay()
    job = spool_file({"announce": "Hello there.", "test": True})
    r.serve_once()
    check("test: announce" in LOGS, f"{LOGS}")
    check(
        queued(r) == [] and posts(r) == [], "a test announcement was spoken or posted"
    )
    check(not job.exists(), "the test file was kept")
    nothing_else_happened(r, "test announce")
    check(not any(x.startswith("announce (") for x in LOGS), f"{LOGS}")


UNMUTED = "my microphone went quiet and the listener unmuted it"
SILENT = "my microphone is giving me silence (muted, or the speakerphone is off)"


def test_the_mic_notice_is_posted_for_both_words_and_never_spoken():
    check(m.MIC_NOTICES == {"unmuted": UNMUTED, "silent": SILENT}, f"{m.MIC_NOTICES}")
    for word, text in (
        ("unmuted\n", UNMUTED),
        ("silent\n", SILENT),
        ("  Unmuted \n", UNMUTED),
    ):
        r = new_relay()
        m.MIC_SILENT.write_text(word)
        r.serve_once()
        check(
            queued(r) == [],
            f"{word!r}: spoken, though he may be on a call: {queued(r)}",
        )
        check(posts(r) == [f"Iris (mic): {text}"], f"{word!r}: not posted")
        check(not m.MIC_SILENT.exists(), f"{word!r}: the control file stayed")
        nothing_else_happened(r, word)
    r = new_relay()  # no file, no notice
    r.serve_once()
    check(queued(r) == [] and posts(r) == [], "a notice without a file")
    check(m.MIC_SILENT.parent == m.SPOOL, f"{m.MIC_SILENT}")
    for text in m.MIC_NOTICES.values():
        check(chr(0x2014) not in text, "an em dash in a notice")


def test_the_mic_notice_is_posted_at_most_once_a_minute():
    r = new_relay()
    m.MIC_SILENT.write_text("silent\n")
    r.serve_once()
    check(len(posts(r)) == 1, "the first notice was not posted")
    for word in ("silent", "unmuted", "silent"):  # any word within the minute
        m.MIC_SILENT.write_text(word + "\n")
        r.serve_once()
        check(not m.MIC_SILENT.exists(), "the file stayed after a held-back notice")
    check(posts(r) == [] and queued(r) == [], f"posted again: {posts(r)}")
    check(sum("held back" in x for x in LOGS) == 3, f"{LOGS}")
    r.mic_notice_at = time.time() - m.MIC_NOTICE_EVERY_S - 1  # a minute has passed
    m.MIC_SILENT.write_text("unmuted\n")
    r.serve_once()
    check(posts(r) == [f"Iris (mic): {UNMUTED}"], "not posted after a minute")
    check(m.MIC_NOTICE_EVERY_S == 60, f"{m.MIC_NOTICE_EVERY_S}")
    # a word she does not know is deleted, says nothing and uses up no minute
    r = new_relay()
    for junk in ("", "banana\n", "silent unmuted"):
        m.MIC_SILENT.write_text(junk)
        r.serve_once()
        check(not m.MIC_SILENT.exists(), f"{junk!r}: the file stayed")
    check(queued(r) == [] and posts(r) == [], "an unknown word was posted")
    check(sum("unknown word" in x for x in LOGS) == 3, f"{LOGS}")
    m.MIC_SILENT.write_text("silent\n")
    r.serve_once()
    check(len(posts(r)) == 1, "an unknown word used up the minute")


def test_an_unreadable_mic_file_is_deleted_and_never_read_twice():
    r = new_relay()  # bad bytes: deleted in the pass that failed to read it
    m.MIC_SILENT.write_bytes(b"\xff\xfe\x00")
    for _ in range(3):
        r.serve_once()
    check(not m.MIC_SILENT.exists(), "an unreadable file was kept")
    check(sum("mic notice unreadable" in x for x in LOGS) == 1, f"read again: {LOGS}")
    check(posts(r) == [] and queued(r) == [], "an unreadable file was reported")
    r = new_relay()  # an empty directory of that name is removed
    m.MIC_SILENT.mkdir()
    r.serve_once()
    check(not m.MIC_SILENT.exists(), "a directory kept the name")
    r = new_relay()  # a directory that cannot be removed is looked at once a minute
    m.MIC_SILENT.mkdir()
    (m.MIC_SILENT / "keep").write_text("x")
    for _ in range(5):
        r.serve_once()
    check(
        sum("mic notice unreadable" in x for x in LOGS) == 1, f"read each pass: {LOGS}"
    )
    check(sum("cannot remove .mic-silent" in x for x in LOGS) == 1, f"{LOGS}")
    (m.MIC_SILENT / "keep").unlink()
    r.serve_once()
    check(m.MIC_SILENT.exists(), "looked again before the minute was over")
    r.mic_retry_at = 0.0
    r.serve_once()
    check(not m.MIC_SILENT.exists(), "never removed once it could be")


def test_the_bare_key_of_a_session_is_read():
    """iris-listen's "bare": true marks the command that followed an acknowledged bare
    wake; the key is absent otherwise. It reaches the request the run is started for."""
    text = "All the songs for me."
    for extra, want in (({"bare": True}, True), ({}, False), ({"bare": False}, False)):
        r = new_relay()
        spool_file({"text": text, "audio": "gone.wav", "origin": "wake", **extra})
        r.serve_once()
        check(not LOGS or not any("error" in x for x in LOGS), f"{LOGS}")
        (run,) = r.runs.values()
        check(run["you"].bare is want, f"{extra}: bare is {run['you'].bare}")
        check(run["you"].text == text and run["you"].origin == "wake", f"{run['you']}")
        check(API_CALLS and API_CALLS[0] == ("POST", "/v1/runs"), f"{API_CALLS}")
    # on_session itself: the keyword, and a default of False for every old caller
    r = new_relay()
    seen = []
    r.handle_conversation = seen.append
    r.on_session(text, None)
    r.on_session(text, None, bare=True)
    check([req.bare for req in seen] == [False, True], f"{seen}")
    check(m.Utterance("x").bare is False, "Utterance.bare must default to False")


def test_the_heard_ms_key_of_a_session_is_read():
    """iris-listen's "heard_ms" (unix ms at which his speech ended) reaches the request;
    a json without it, or with something that is no number, gives 0."""
    text = "All the songs for me."
    for extra, want in (
        (
            {"heard_ms": 1_790_000_000_123, "spooled_ms": 1_790_000_001_500},
            1_790_000_000_123,
        ),
        ({}, 0),
        ({"heard_ms": "soon"}, 0),
        ({"heard_ms": -1}, 0),
    ):
        r = new_relay()
        spool_file({"text": text, "audio": "gone.wav", "origin": "wake", **extra})
        r.serve_once()
        check(not any("error" in x for x in LOGS), f"{LOGS}")
        (run,) = r.runs.values()
        check(run["you"].heard_ms == want, f"{extra}: heard_ms {run['you'].heard_ms}")
    check(m.Utterance("x").heard_ms == 0, "Utterance.heard_ms must default to 0")


sandbox()
test_an_announcement_is_spoken_and_posted_and_starts_no_run()
test_a_text_that_cannot_be_said_is_dropped()
test_a_test_announcement_only_logs()
test_the_mic_notice_is_posted_for_both_words_and_never_spoken()
test_the_mic_notice_is_posted_at_most_once_a_minute()
test_an_unreadable_mic_file_is_deleted_and_never_read_twice()
test_the_bare_key_of_a_session_is_read()
test_the_heard_ms_key_of_a_session_is_read()
print("ok: announcements, the mic notice and the bare key of a session")
