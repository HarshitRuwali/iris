"""Two or three plain commands said in one request ("turn on the lamp and skip the song").
Run: python3 -I services/iris-voice-relay/tests/test_compound.py (from the repo root).

The room gets his words and the recording once, however many parts there are, and the
exchange is remembered once. The parts run in the order said, one after the other. A part
whose handler declines (a bare "play music" with nothing loaded) goes to Hermes alone, with
a note of what already ran and not as a second "You:"; when every part declines the whole
sentence goes to Hermes as said. Everything is stubbed: the handlers record, Hermes is a
fake API, nothing is played; only files in a temporary directory.
"""

import importlib.util
import os
import pathlib
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker

spec = importlib.util.spec_from_file_location(
    "iris_voice_relay",
    pathlib.Path(__file__).resolve().parent.parent / "iris_voice_relay.py",
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
LOGS = []
m.log = LOGS.append
API = []  # the bodies of the runs started at Hermes


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-compound-test-"))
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
    (m.NOTES / "1.wav").write_bytes(b"RIFF")
    return tmp


def fake_api(method, path, body=None, timeout=30):
    API.append(body)
    return {"run_id": f"h{len(API)}"}


class NoWatcher:
    def __init__(self, *args, **kwargs):
        pass

    def run(self):
        pass


m.api, m.RunWatcher = fake_api, NoWatcher


def new_relay(**handlers):
    """A relay whose local handlers are the recorders in `handlers` (name -> reply) and whose
    parts run in real threads. The first handler to run is slow, so a part that ran in a
    thread of its own would finish after the next."""
    r = m.Relay()
    r.ran, r.threads = [], []
    r.local.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn)),
        r.threads[-1].start(),
    )
    r.local.soloist_playing = lambda: True

    def handler(name, reply):
        def run(intent):
            if not r.ran:
                time.sleep(0.15)
            r.ran.append(name)
            return reply

        return run

    for name, reply in handlers.items():
        setattr(r.local, f"do_{name}", handler(name, reply))
    del LOGS[:], API[:]
    return r


def say_to(r, text, origin="wake"):
    r.on_session(text, m.NOTES / "1.wav", origin=origin)
    for t in r.threads:
        t.join(5)
        check(not t.is_alive(), "a relay thread is still running")


def posts(r):
    return list(r.voice._posts.queue)


def queued(r):
    return [item[1] for item in r.voice._q]


def test_his_words_are_posted_once_and_the_parts_run_in_order():
    r = new_relay(lamp_on="Lamp on.", next="Skipped.")
    say_to(r, "Turn on the lamp and skip the song.")
    check(r.ran == ["lamp_on", "next"], f"ran {r.ran}")
    you_posts = [p for p in posts(r) if p[0].startswith("You:")]
    check(
        len(you_posts) == 1, f"his words were posted {len(you_posts)} times: {posts(r)}"
    )
    check(you_posts[0][1] == str(m.NOTES / "1.wav"), "the recording went with them")
    check(
        [p[0] for p in posts(r)] == [you_posts[0][0], "Iris: Lamp on. Skipped."],
        f"{posts(r)}",
    )
    check(
        queued(r) == [], f"a quiet reply was said: {queued(r)}"
    )  # lamp, skip: posted only
    check(len(r.history) == 1, f"remembered {len(r.history)} times: {r.history}")
    check(r.history[0][1] == "Turn on the lamp and skip the song.", f"{r.history}")
    check(r.history[0][2] == "Lamp on. Skipped.", f"{r.history}")
    check(r.pending.tokens == set(), "the claim on .pending was kept")
    # a spoken reply is said, and keeps the claim on .pending until it has been said
    r = new_relay(time="It is noon.", lamp_on="Lamp on.")
    say_to(r, "what time is it and turn on the lamp")
    check(r.ran == ["time", "lamp_on"], f"ran {r.ran}")
    check(queued(r) == ["It is noon."], f"said {queued(r)}")
    check(len(r.pending.tokens) == 1, "released before the reply was said")
    # a single command is as it was
    r = new_relay(lamp_on="Lamp on.")
    say_to(r, "turn on the lamp")
    check(
        [p[0] for p in posts(r)] == ["You: turn on the lamp", "Iris: Lamp on."],
        f"{posts(r)}",
    )


def test_a_part_that_declines_goes_to_hermes_alone_with_a_note():
    r = new_relay(lamp_on="Lamp on.", play=m.DECLINE)
    say_to(r, "Turn on the lamp and play some music")
    check(r.ran == ["lamp_on", "play"], f"ran {r.ran}")
    check(len(API) == 1, f"Hermes got {len(API)} runs")
    asked = API[0]["input"] + " " + API[0]["instructions"]
    check("play some music" in asked, f"the declined part is missing: {asked}")
    check("turn on the lamp" in asked.lower(), f"no note of what ran: {asked}")
    check(
        not API[0]["input"].startswith("Turn on the lamp and"),
        f"the whole sentence went to Hermes: {API[0]['input']}",
    )
    you_posts = [p for p in posts(r) if p[0].startswith("You:")]
    check(
        len(you_posts) == 1, f"his words were posted {len(you_posts)} times: {posts(r)}"
    )
    ((_, run),) = r.runs.items()
    before = len(posts(r))
    run["req"].post_you(r.voice)  # the run's own post, when it finishes
    check(len(posts(r)) == before, "the run posted his words a second time")
    check(run["text"] == "play some music", f"{run['text']!r}")
    check(queued(r) == [], f"a quiet reply was said: {queued(r)}")
    check("Iris: Lamp on." in [p[0] for p in posts(r)], f"{posts(r)}")
    check(len(r.pending.tokens) == 1, "the claim should belong to the Hermes run now")


def test_when_every_part_declines_the_whole_sentence_goes_to_hermes():
    r = new_relay(play=m.DECLINE, lamp_on=m.DECLINE)
    say_to(r, "turn on the lamp and play some music")
    check(r.ran == ["lamp_on", "play"], f"ran {r.ran}")
    check(len(API) == 1, f"Hermes got {len(API)} runs")
    check(API[0]["input"] == "turn on the lamp and play some music", f"{API[0]}")
    you_posts = [p for p in posts(r) if p[0].startswith("You:")]
    check(
        len(you_posts) == 1, f"his words were posted {len(you_posts)} times: {posts(r)}"
    )
    check(queued(r) == [] and r.history == [], f"{queued(r)} {r.history}")


sandbox()
test_his_words_are_posted_once_and_the_parts_run_in_order()
test_a_part_that_declines_goes_to_hermes_alone_with_a_note()
test_when_every_part_declines_the_whole_sentence_goes_to_hermes()
print(
    "ok: commands said together (one post, in order, a declined part alone to Hermes)"
)
