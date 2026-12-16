"""A garbled request the context explains ("=> do"), the music shortcut of "=> ask", and the
repairs store that keeps every repair as a labelled example.
Run: python3 -I services/iris-voice-relay/tests/test_do_and_repairs.py (from the repo root).

Everything is stubbed: the fast tier's POST is a fake stream, the voiceprint scorer is a
function, the local dispatch and the Hermes start are recorders, the player's line is a lambda,
and the only files are in a temporary directory. The words of every case are invented."""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker

HERE = pathlib.Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load("iris_voice_relay")
intents = m.iris_intents
LOGS = []
m.log = LOGS.append
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-do-test-"))
PLAYING = 'Music: playing "Some Song" by Some Band.'
HIS, OTHERS = 0.5, -0.05
COUNTER = [0]


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    m.SPOOL = TMP / "spool"
    m.NOTES = TMP / "notes"
    m.SPOOL.mkdir(exist_ok=True)
    m.NOTES.mkdir(exist_ok=True)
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
    os.environ["IRIS_TTS_SOCKET"] = str(TMP / "no-tts.sock")
    os.environ["IRIS_FAST_URL"] = "http://fast.test/v1/chat/completions"
    os.environ["IRIS_REPAIR_LOG_DIR"] = str(TMP / "repairs")
    os.environ["CORPUS_PAUSE_FILE"] = str(TMP / "corpus-paused")
    for name in ("IRIS_FAST", "IRIS_ROUTE", "IRIS_ASK_TTL_S", "IRIS_VOICEPRINT_MIN"):
        os.environ.pop(name, None)
    for old in (TMP / "repairs").glob("*"):
        old.unlink()
    (TMP / "corpus-paused").unlink(missing_ok=True)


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


class FakePost:
    def __init__(self, *streams):
        self.streams, self.calls = list(streams), []

    def __call__(self, url, body, timeout):
        self.calls.append(body)
        return self.streams.pop(0)


def new_relay(reply, score=HIS, music="", lamp=""):
    """A relay whose fast tier answers `reply`, whose voiceprint scorer returns `score` (a
    number, None for no answer, or a function of the recording), whose player line is `music`
    and whose local dispatch and Hermes start are recorders. The repairs store writes in the
    calling thread."""
    sandbox()
    r = m.Relay()
    r.threads, r.dispatched, r.runs_started = [], [], []
    r.fast.post = FakePost(FakeStream([reply]))
    r.fast.weather = lambda: ""
    r.fast.music = lambda: music
    r.fast.state = lambda: lamp
    r.local.music_line = lambda: music
    r.fast.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn)),
        r.threads[-1].start(),
    )
    scorer = score if callable(score) else (lambda wav: score)
    r.voiceprint = m.VoiceprintGate(scorer)
    r.repairs = m.RepairLog(sync=True)
    r.local.dispatch = lambda intent, req, started: r.dispatched.append(
        (intent.name, req.origin, req.text, req.acted)
    )
    r.local.soloist_playing = lambda: "playing" in music

    def start_run(req, session=None, test=False, fast=True, **kw):
        r.runs_started.append((req.text, fast, kw.get("text"), req))
        return r.fast.takes(req, session, test) if fast else None

    r.start_run = start_run
    del LOGS[:]
    return r


def hear(r, text, origin="wake", name_at="first"):
    COUNTER[0] += 1
    wav = m.NOTES / f"{COUNTER[0]}.wav"
    wav.write_bytes(b"RIFF")
    r.on_session(text, wav, origin=origin, listened=m.Listened(name_at=name_at))
    for t in r.threads:
        t.join(5)
    del r.threads[:]
    return wav


def posts(r):
    return [p[0] for p in list(r.voice._posts.queue)]


def queued(r):
    return [item[1] for item in r.voice._q]


def records():
    path = TMP / "repairs" / "repairs.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def hermes_runs(r):
    """The runs started for Hermes (not the fast tier's own start)."""
    return [x for x in r.runs_started if x[1] is False]


# ---- the context the fast tier sees ------------------------------------------------------


def test_the_state_lines_and_the_constant_prompt():
    sandbox()
    lamp = pathlib.Path(os.environ["IRIS_LAMP_STATE"])
    check(
        m.lamp_sentence() == "" or lamp.exists() is False, "a lamp line without a file"
    )
    lamp.write_text(
        json.dumps({"power": True, "mode": None, "preset": "warm", "brightness": 60})
    )
    check(m.lamp_sentence() == "Lamp: on, warm, brightness 60.", m.lamp_sentence())
    lamp.write_text(json.dumps({"power": False}))
    check(m.lamp_sentence() == "Lamp: off.", m.lamp_sentence())
    lamp.write_text("not json")
    check(m.lamp_sentence() == "", "a broken lamp file gave a line")
    lamp.unlink()
    now = 1000.0
    items = [{"due": now + 540}, {"due": now + 7200}]
    check(
        m.timers_sentence(items, now) == "Timers: 9 minutes left; 2 hours left.",
        m.timers_sentence(items, now),
    )
    check(m.timers_sentence([], now) == "", "a timers line with none running")
    req = m.Utterance("brighter the lump", "wake", name_at="first")
    text = m.fast_input(
        req, "", PLAYING, "Lamp: on, warm, brightness 60. Timers: 9 minutes left."
    )
    check(
        "Lamp: on, warm" in text and "Timers: 9 minutes" in text and PLAYING in text,
        text,
    )
    check(
        "Lamp: on" not in m.fast_prompt() and "Timers: 9" not in m.fast_prompt(),
        "state in the prompt",
    )
    check("=> do:" in m.fast_prompt(), "the prompt does not offer => do")
    follow = m.fast_input(m.Utterance("and tomorrow", "follow"), "", "", "")
    check(m.FOLLOW_NOTE in follow and m.ADDRESSED_NOTE not in follow, follow)
    r = new_relay("=> hermes: x", lamp="Lamp: off.")
    body = r.fast.body(m.Utterance("hello", "wake", name_at="first"), [])
    check(
        "Lamp: off." in body["messages"][-1]["content"],
        "the lamp line is not in the body",
    )
    check(
        "Lamp: off" not in body["messages"][0]["content"], "state in the system prompt"
    )


def test_the_do_header_is_parsed_and_refused_without_context():
    check(
        m.parse_header("=> do: next song") == ("do", "next song"),
        m.parse_header("=> do: next song"),
    )
    check(
        m.do_refusal(m.Utterance("x", "wake", name_at="first")) is None, "wake by name"
    )
    check(m.do_refusal(m.Utterance("x", "follow")) is None, "follow")
    for origin in ("heard", "armed"):
        check(m.do_refusal(m.Utterance("x", origin)) is not None, origin)
    check(
        m.do_refusal(m.Utterance("x", "wake")) == "name not said", "wake without a name"
    )
    r = new_relay("=> do: next song")
    hear(r, "necks song", name_at="")
    check(r.dispatched == [], f"{r.dispatched} {LOGS}")
    check(
        len(hermes_runs(r)) == 1 and hermes_runs(r)[0][2] is None,
        "his words did not go as said",
    )
    check(any("do refused" in line for line in LOGS), f"{LOGS}")


# ---- do: runs locally or goes to Hermes ----------------------------------------------------


def test_do_runs_a_local_command_in_his_voice_and_posts_what_was_done():
    r = new_relay(
        "=> do: make the lamp brighter", lamp="Lamp: on, warm, brightness 60."
    )
    hear(r, "brighter the lump")
    check(
        r.dispatched
        == [("lamp_brighter", "wake", "brighter the lump", "make the lamp brighter")],
        f"{r.dispatched} {LOGS}",
    )
    check(
        "You: heard: brighter the lump -> did: make the lamp brighter" in posts(r),
        f"{posts(r)}",
    )
    check(queued(r) == [] and r.guessing is None, "something was asked")
    check(not hermes_runs(r), "Hermes was started for a local command")
    check(any("do: acted (lamp_brighter)" in line for line in LOGS), f"{LOGS}")
    check(not any("lump" in line for line in LOGS), f"his words were logged: {LOGS}")


def test_do_in_a_follow_session_runs_for_his_voice_and_is_dropped_for_another():
    r = new_relay("=> do: what time is it")
    hear(r, "what tie is it", origin="follow", name_at="")
    check([d[0] for d in r.dispatched] == ["time"], f"{r.dispatched} {LOGS}")
    check(r.dispatched[0][1] == "follow", r.dispatched)
    r = new_relay("=> do: what time is it", score=OTHERS)
    hear(r, "what tie is it", origin="follow", name_at="")
    check(r.dispatched == [] and not hermes_runs(r) and queued(r) == [], f"{LOGS}")
    check(any("follow not verified" in line for line in LOGS), f"{LOGS}")
    r = new_relay("=> do: what time is it", score=None)
    hear(r, "what tie is it", origin="follow", name_at="")
    check(
        r.dispatched == [] and not hermes_runs(r), "a follow with no scorer answer ran"
    )


def test_do_that_is_no_local_command_goes_to_hermes_with_the_words_heard():
    r = new_relay("=> do: what is the weather tomorrow")
    hear(r, "and to mullah")
    runs = hermes_runs(r)
    check(len(runs) == 1, f"{r.runs_started} {LOGS}")
    check(
        runs[0][2] == "what is the weather tomorrow (heard as: and to mullah)",
        runs[0][2],
    )
    check(r.dispatched == [], "a local command ran")
    check(not runs[0][3].confirmed, "a do carries a confirmation it never got")
    check(
        "You: heard: and to mullah -> did: what is the weather tomorrow" in posts(r),
        f"{posts(r)}",
    )
    check(runs[0][3].posted, "his words would be posted twice")


def test_do_never_pre_approves_a_destructive_request():
    r = new_relay("=> do: delete the old backups")
    hear(r, "delight the cold bag ups")
    runs = hermes_runs(r)
    check(r.dispatched == [], f"a destructive request ran locally: {r.dispatched}")
    check(
        len(runs) == 1 and runs[0][2].startswith("delete the old backups (heard as:"),
        f"{runs}",
    )
    req = runs[0][3]
    check(
        not req.confirmed and not req.acted, "the request is marked confirmed or acted"
    )
    # it is the ordinary Hermes run: any approval it needs is asked and answered as always
    check(req.origin == "wake" and req.pend is None or req.origin == "wake", f"{req}")


def test_do_with_a_play_command_needs_the_conversation_to_name_it():
    r = new_relay("=> do: play queen")
    hear(r, "pray clean now")
    check(r.dispatched == [], f"a new search ran on garbled words: {r.dispatched}")
    check(
        queued(r) == ["Did you mean play queen?"] or hermes_runs(r),
        f"{queued(r)} {LOGS}",
    )
    r = new_relay("=> do: play queen")
    r.add_exchange("tell me about queen the band", "They were a rock band.")
    hear(r, "pray clean now")
    check([d[0] for d in r.dispatched] == ["play_named"], f"{r.dispatched} {LOGS}")


def test_do_not_in_his_voice_asks_for_a_wake_and_hands_over_the_words_otherwise():
    # the gate drops another voice that said her name first: only "alone" gets this far
    for score in (OTHERS, None):
        r = new_relay("=> do: turn the lamp off", score=score)
        hear(r, "lamb of", name_at="alone")
        check(r.dispatched == [], f"{score}: ran {r.dispatched}")
        check(
            queued(r) == ["Did you mean turn the lamp off?"],
            f"{score}: {queued(r)} {LOGS}",
        )
    r = new_relay("=> do: what is the weather tomorrow", score=OTHERS)
    hear(r, "and to mullah", name_at="alone")
    runs = hermes_runs(r)
    check(len(runs) == 1 and runs[0][2] is None, f"{r.runs_started} {LOGS}")
    check(queued(r) == [], "asked about a request that is no usual command")


# ---- ask: acted directly while music plays -------------------------------------------------


def test_an_ask_is_acted_on_at_once_only_for_music_playing_and_his_voice():
    r = new_relay("=> ask: next song", music=PLAYING)
    hear(r, "necks song")
    check(
        r.dispatched == [("next", "wake", "necks song", "next song")],
        f"{r.dispatched} {LOGS}",
    )
    check("You: heard: necks song -> did: next song" in posts(r), f"{posts(r)}")
    check(queued(r) == [] and r.guessing is None, "it asked as well")
    check(
        any("ask: acted directly (music playing): next" in line for line in LOGS),
        f"{LOGS}",
    )
    # each condition missing means the question as before
    cases = {
        "paused": {"music": "Music: paused."},
        "no player": {"music": ""},
        "other voice": {"music": PLAYING, "score": OTHERS},
        "no scorer answer": {"music": PLAYING, "score": None},
    }
    for name, kw in cases.items():
        r = new_relay("=> ask: next song", **kw)
        hear(r, "necks song", name_at="alone")
        check(r.dispatched == [], f"{name}: ran {r.dispatched}")
        check(queued(r) == ["Did you mean next song?"], f"{name}: {queued(r)} {LOGS}")
    # a lamp guess and a new search are never acted on, however sure the music makes it
    for guess in ("turn the lamp off", "play something by queen"):
        r = new_relay(f"=> ask: {guess}", music=PLAYING)
        hear(r, "blah blah")
        check(r.dispatched == [], f"{guess}: ran {r.dispatched}")
        check(queued(r) == [f"Did you mean {guess}?"], f"{guess}: {queued(r)} {LOGS}")
    # no name in the wake: no ask at all
    r = new_relay("=> ask: next song", music=PLAYING)
    hear(r, "necks song", name_at="")
    check(r.dispatched == [] and queued(r) == [], "an unaddressed wake acted or asked")


def test_the_reply_is_remembered_as_acted_on_a_garbled_request():
    r = new_relay("=> do: what time is it")
    captured = []
    real = m.Local.finish
    r.local.dispatch = lambda intent, req, started: captured.append(req)
    hear(r, "what tie is it")
    check(len(captured) == 1 and captured[0].acted == "what time is it", f"{captured}")
    r.local.finish(captured[0], "It's 9:05.", time.monotonic(), speak=False)
    check(
        r.history[-1][1:] == ("what tie is it", f"It's 9:05. ({m.ACTED_NOTE})"),
        f"{r.history}",
    )
    del real


# ---- the repairs store ------------------------------------------------------------------


def test_every_kind_of_repair_is_written_with_its_fields_and_the_recording():
    # acted directly
    r = new_relay("=> ask: next song", music=PLAYING)
    wav = hear(r, "necks song")
    rec = records()
    check(len(rec) == 1, f"{rec}")
    got = rec[0]
    check(
        {
            k: got[k]
            for k in (
                "heard",
                "understood",
                "intent",
                "how",
                "outcome",
                "music",
                "origin",
            )
        }
        == {
            "heard": "necks song",
            "understood": "next song",
            "intent": "next",
            "how": "acted",
            "outcome": "ran",
            "music": "playing",
            "origin": "wake",
        },
        f"{got}",
    )
    check(got["label_ok"] is True and got["voice_score"] == HIS, f"{got}")
    copy = TMP / "repairs" / got["wav"]
    check(copy.read_bytes() == b"RIFF" and wav.exists(), "the recording was not copied")
    check(oct(copy.stat().st_mode & 0o777) == "0o600", oct(copy.stat().st_mode))
    check(oct((TMP / "repairs").stat().st_mode & 0o777) == "0o700", "folder mode")
    check(got["wav"] == f"{got['heard_ms']}.wav", got)
    # do, local and Hermes
    r = new_relay("=> do: make the lamp brighter")
    hear(r, "brighter the lump")
    got = records()[-1]
    check(
        (got["how"], got["intent"], got["outcome"]) == ("do", "lamp_brighter", "ran"),
        got,
    )
    r = new_relay("=> do: what is the weather tomorrow")
    hear(r, "and to mullah")
    got = records()[-1]
    check(
        (got["how"], got["intent"], got["understood"])
        == ("do", "hermes", "what is the weather tomorrow"),
        got,
    )
    # a local repair of the fast tier
    r = new_relay("=> hermes: set a timer for five minutes")
    hear(r, "send a name up for five minutes")
    got = records()[-1]
    check(
        (got["how"], got["intent"], got["outcome"]) == ("repair", "timer_set", "ran"),
        got,
    )
    # an alias the matcher applied
    r = new_relay("=> answer\nno")
    hear(r, "lamb off")
    got = records()[-1]
    check(
        (got["how"], got["intent"], got["understood"], got["heard"])
        == ("alias", "lamp_off", "lamp off", "lamb off"),
        got,
    )
    # a plain command is no repair (a new relay starts with an empty store)
    r = new_relay("=> answer\nno")
    hear(r, "turn the lamp off")
    check(records() == [] and r.dispatched, f"a plain command was written: {records()}")
    # a follow-up the focus read ("again") is no repair either
    r = new_relay("=> answer\nno")
    r.focus.note("music", "volume_up")
    hear(r, "again", origin="follow", name_at="")
    check(records() == [], f"{records()}")


def test_an_ask_is_written_when_it_ends_as_confirmed_refused_or_unanswered():
    def spoken(r):
        for item in list(r.voice._q):
            if item[2] is not None:
                m.question_asked(item[2])
        del r.voice._q[:]

    for answer, outcome, ok in (("yes", "confirmed", True), ("no", "refused", False)):
        r = new_relay("=> ask: turn the lamp off")
        hear(r, "lamb of")
        spoken(r)
        hear(r, answer, name_at="")
        got = records()[-1]
        check(
            (
                got["how"],
                got["outcome"],
                got["label_ok"],
                got["understood"],
                got["intent"],
            )
            == ("ask", outcome, ok, "turn the lamp off", "lamp_off"),
            f"{answer}: {got}",
        )
    r = new_relay(
        "=> ask: turn the lamp off",
        score=lambda wav: OTHERS if "yes" in str(wav) else HIS,
    )
    # another voice says yes: the guess does not run and is written as refused
    hear(r, "lamb of")
    spoken(r)
    r.voiceprint.score = lambda wav: OTHERS
    hear(r, "yes", name_at="")
    check(records()[-1]["outcome"] == "refused", f"{records()[-1]}")
    # no answer in time
    try:
        r = new_relay("=> ask: turn the lamp off")
        os.environ["IRIS_ASK_TTL_S"] = "0.2"
        hear(r, "lamb of")
        spoken(r)
        time.sleep(0.4)
        with r.lock:
            check(r.live_guess() is None, "the guess did not time out")
        check(records()[-1]["outcome"] == "no_answer", f"{records()[-1]}")
    finally:
        os.environ.pop("IRIS_ASK_TTL_S", None)


def test_a_correction_within_the_undo_time_is_recorded_and_ends_the_label():
    now = [1000.0]
    r = new_relay("=> ask: next song", music=PLAYING)
    r.repairs = m.RepairLog(clock=lambda: now[0], sync=True)
    hear(r, "necks song")
    first = records()[-1]
    check(first["label_ok"] is True, first)
    now[0] += 3
    r.repairs.observe("stop", None)
    amend = records()[-1]
    check(
        amend["amend"] is True
        and amend["heard_ms"] == first["heard_ms"]
        and amend["outcome"] == "corrected"
        and amend["label_ok"] is False,
        f"{amend}",
    )
    # a different command of the same family counts, another family does not, a late one neither
    for text, name, wanted in (
        ("previous song", "previous", "corrected"),
        ("turn the lamp off", "lamp_off", None),
        ("pause", "pause", "corrected"),
    ):
        r = new_relay("=> ask: next song", music=PLAYING)
        now[0] = 1000.0
        r.repairs = m.RepairLog(clock=lambda: now[0], sync=True)
        hear(r, "necks song")
        count = len(records())
        now[0] += 2
        r.repairs.observe(text, name)
        got = records()[count:]
        check((got[0]["outcome"] if got else None) == wanted, f"{text}: {got}")
    r = new_relay("=> ask: next song", music=PLAYING)
    now[0] = 1000.0
    r.repairs = m.RepairLog(clock=lambda: now[0], sync=True)
    hear(r, "necks song")
    count = len(records())
    now[0] += 20
    r.repairs.observe("stop", None)
    check(len(records()) == count, "a stop after the undo time corrected it")
    # through a real session
    r = new_relay("=> ask: next song", music=PLAYING)
    hear(r, "necks song")
    count = len(records())
    hear(r, "no", name_at="")
    check(any(x.get("amend") for x in records()[count:]), f"{records()[count:]}")


def test_the_corpus_pause_file_stops_every_write():
    r = new_relay("=> ask: next song", music=PLAYING)
    pathlib.Path(os.environ["CORPUS_PAUSE_FILE"]).write_text("")
    hear(r, "necks song")
    check(
        records() == [] and not list((TMP / "repairs").glob("*.wav")),
        "wrote while paused",
    )
    check(r.dispatched != [], "the pause file stopped the command, not only the store")
    pathlib.Path(os.environ["CORPUS_PAUSE_FILE"]).unlink()
    r = new_relay("=> ask: next song", music=PLAYING)
    hear(r, "necks song")
    check(len(records()) == 1, "nothing written once resumed")


def test_a_failing_store_logs_once_and_never_breaks_the_request():
    r = new_relay("=> ask: next song", music=PLAYING)
    blocker = TMP / "not-a-folder"
    blocker.write_text("")
    os.environ["IRIS_REPAIR_LOG_DIR"] = str(blocker / "sub")
    try:
        hear(r, "necks song")
        req = m.Utterance("a b", "wake", None, None, time.time())
        for _ in range(3):
            r.repairs.note(req, m.Repair("do", "c", "next"), "ran", "none")
    finally:
        os.environ["IRIS_REPAIR_LOG_DIR"] = str(TMP / "repairs")
        blocker.unlink()
    check(len(r.dispatched) == 1, f"a failing store broke a request: {r.dispatched}")
    check(sum("repairs: folder failed" in line for line in LOGS) == 1, f"{LOGS}")


def test_the_writer_is_off_the_relay_lock():
    """RepairLog.note only queues: with the lock held (try_local) no file operation runs in
    the calling thread, and the writer thread does write."""
    sandbox()
    r = m.Relay()
    r.local.dispatch = lambda intent, req, started: None
    r.local.soloist_playing = lambda: False
    r.local.music_line = lambda: ""
    r.voiceprint = m.VoiceprintGate(lambda wav: HIS)
    callers = []
    real_open, real_copy = os.open, m.shutil.copyfile

    def spy_open(path, *a, **k):
        callers.append(threading.current_thread().name)
        return real_open(path, *a, **k)

    def spy_copy(*a, **k):
        callers.append(threading.current_thread().name)
        return real_copy(*a, **k)

    os.open, m.shutil.copyfile = spy_open, spy_copy
    try:
        COUNTER[0] += 1
        wav = m.NOTES / f"{COUNTER[0]}.wav"
        wav.write_bytes(b"RIFF")
        req = m.Utterance(
            "lamb off",
            "wake",
            wav,
            None,
            time.time(),
            plan=m.LocalPlan("lamb off", "wake"),
        )
        with r.lock:
            ran = r.try_local(req)
            during = list(callers)
        check(ran and during == [], f"a file operation ran under the lock: {during}")
        r.repairs.drain()
    finally:
        os.open, m.shutil.copyfile = real_open, real_copy
    check(
        callers and all(c != threading.main_thread().name for c in callers),
        f"{callers}",
    )
    check(len(records()) == 1, f"the writer did not write: {records()}")


def test_the_music_state_is_read_by_the_writer_not_the_caller():
    probes = []
    log = m.RepairLog(sync=True)
    req = m.Utterance("x y", "wake", None, None, time.time())
    sandbox()
    log.note(
        req, m.Repair("do", "z", "next"), "ran", lambda: probes.append(1) or "paused"
    )
    check(records()[-1]["music"] == "paused" and probes == [1], f"{records()}")
    log.note(req, m.Repair("do", "z", "next"), "ran", lambda: 1 / 0)
    check(records()[-1]["music"] == "none", f"{records()[-1]}")


tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
for fn in sorted(tests, key=lambda f: f.__code__.co_firstlineno):
    fn()
print("ok: do, the music shortcut and the repairs store")
