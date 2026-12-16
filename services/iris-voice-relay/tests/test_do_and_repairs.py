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
import shutil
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
    r.declines = set()  # intent names whose handler declines (hands the request on)

    def dispatch(intent, req, started):
        r.dispatched.append((intent.name, req.origin, req.text, req.acted))
        if intent.name in r.declines:
            r.hand_to_hermes(req._replace(on_done=None, acted=""))
        elif req.on_done is not None:
            req.on_done("ran")  # the handler ran, as Local.run says

    r.local.dispatch = dispatch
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
    check(r.dispatched == [], "a follow with no scorer answer ran")
    runs = hermes_runs(r)
    check(
        len(runs) == 1 and runs[0][2] is None,
        f"no scorer answer: his words must go to Hermes as said: {r.runs_started}",
    )


def test_do_that_is_no_local_command_goes_to_hermes_with_the_words_heard():
    # a close repair (one word changed) goes with his words after it
    r = new_relay("=> do: what is the weather tomorrow")
    hear(r, "what is the weather tomorow")
    runs = hermes_runs(r)
    check(len(runs) == 1, f"{r.runs_started} {LOGS}")
    check(
        runs[0][2]
        == "what is the weather tomorrow (heard as: what is the weather tomorow)",
        runs[0][2],
    )
    check(r.dispatched == [], "a local command ran")
    check(not runs[0][3].confirmed, "a do carries a confirmation it never got")
    check(
        "You: heard: what is the weather tomorow -> did: what is the weather tomorrow"
        in posts(r),
        f"{posts(r)}",
    )
    check(runs[0][3].posted, "his words would be posted twice")
    check(runs[0][3].fast_s is not None and runs[0][3].route == "hermes", "latency")


def test_a_do_for_hermes_is_held_to_the_repair_limits():
    """The interpreted request goes to Hermes only as a close repair of his words
    (repaired_text); a long rewrite is not sent, his words are, exactly as the hermes route
    sends them."""
    long_rewrite = (
        "delete every backup older than a week and empty the trash folder now"
    )
    r = new_relay(f"=> do: {long_rewrite}")
    hear(r, "and to mullah")
    runs = hermes_runs(r)
    check(len(runs) == 1, f"{r.runs_started} {LOGS}")
    check(runs[0][2] is None, f"an injected rewrite reached Hermes: {runs[0][2]}")
    check(
        not any(long_rewrite in str(x) for x in r.runs_started),
        "the rewrite is in a started run",
    )
    check(any("not a close repair" in line for line in LOGS), f"{LOGS}")
    check(
        not any("-> did:" in p for p in posts(r)),
        f"a rewrite that was not used was posted as done: {posts(r)}",
    )
    got = records()
    check(got == [], f"a request sent as said is no repair: {got}")


def test_do_never_stands_in_for_his_yes_or_pre_approves_anything():
    # a question is open (a guess waiting for his answer): the do does nothing of its own
    r = new_relay("=> ask: turn the lamp off")
    hear(r, "lamb of")
    check(r.guessing is not None, "no guess was open")
    r.fast.post = FakePost(FakeStream(["=> do: yes"]))
    r.dispatched.clear()
    del r.runs_started[:]
    hear(r, "yez shore thing", name_at="first")
    check(r.dispatched == [], f"a do acted while a question was open: {r.dispatched}")
    check(
        any("do: refused (a question is open" in line for line in LOGS)
        or r.guessing is None,
        f"{LOGS}",
    )
    # a do that reads as a yes or a no is refused even with nothing open
    for word in ("yes", "no", "yes please"):
        r = new_relay(f"=> do: {word}")
        hear(r, "yez pliz now", name_at="first")
        check(r.dispatched == [], f"{word}: a do ran: {r.dispatched}")
        check(
            any("it reads as a yes or no" in line for line in LOGS),
            f"{word}: {LOGS}",
        )
        runs = hermes_runs(r)
        check(
            len(runs) == 1 and runs[0][2] is None,
            f"{word}: his words must go as said: {r.runs_started}",
        )
    # an open approval question (the run's own) blocks a do the same way
    r = new_relay("=> do: next song", music=PLAYING)
    with r.lock:
        q = m.new_question("confirm", "r1", "s1", "Delete the files. Yes or no?")
        r.add_question(q)
    hear(r, "necks song", name_at="first")
    check(r.dispatched == [], f"a do ran over an open approval: {r.dispatched}")
    # a destructive request goes the ordinary Hermes way: nothing confirmed, nothing acted
    r = new_relay("=> do: delete the old backups")
    hear(r, "delete the old back ups")
    runs = hermes_runs(r)
    check(r.dispatched == [], f"a destructive request ran locally: {r.dispatched}")
    check(len(runs) == 1, f"{r.runs_started} {LOGS}")
    req = runs[0][3]
    check(
        not req.confirmed and not req.acted, "the request is marked confirmed or acted"
    )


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
    for score in (OTHERS,):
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
    # no scorer answer is not a low score: his words go to Hermes as said (wake and follow)
    for origin, name_at in (("wake", "alone"), ("follow", "")):
        r = new_relay("=> do: turn the lamp off", score=None)
        hear(r, "lamb of", origin=origin, name_at=name_at)
        runs = hermes_runs(r)
        check(r.dispatched == [] and queued(r) == [], f"{origin}: {LOGS}")
        check(
            len(runs) == 1 and runs[0][2] is None,
            f"{origin}: no scorer answer must hand his words over: {r.runs_started}",
        )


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
    # do, local: a paraphrase is no label
    r = new_relay("=> do: make the lamp brighter")
    hear(r, "brighter the lump")
    got = records()[-1]
    check(
        (got["how"], got["intent"], got["outcome"]) == ("do", "lamp_brighter", "ran"),
        got,
    )
    check(
        got["understood"] == "make the lamp brighter"
        and got["label_text"] == ""
        and got["label_ok"] is False,
        f"a paraphrase became a label: {got}",
    )
    # do, to Hermes: intent hermes, never a label, written when the run ends
    r = new_relay("=> do: what is the weather tomorrow")
    count = len(records())
    hear(r, "what is the weather tomorow")
    check(len(records()) == count, "written before Hermes answered")
    runs = hermes_runs(r)
    runs[0][3].on_done("ran")
    got = records()[-1]
    check(
        (got["how"], got["intent"], got["understood"], got["outcome"])
        == ("do", "hermes", "what is the weather tomorrow", "ran"),
        got,
    )
    check(got["label_ok"] is False, f"a do handed to Hermes is a label: {got}")
    for outcome in ("no_answer", "failed"):
        r = new_relay("=> do: what is the weather tomorrow")
        hear(r, "what is the weather tomorow")
        hermes_runs(r)[0][3].on_done(outcome)
        check(records()[-1]["outcome"] == outcome, records()[-1])
        check(records()[-1]["label_ok"] is False, records()[-1])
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
        hear(r, "lamp of")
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
    hear(r, "lamp of")
    spoken(r)
    r.voiceprint.score = lambda wav: OTHERS
    hear(r, "yes", name_at="")
    check(records()[-1]["outcome"] == "refused", f"{records()[-1]}")
    # no answer in time
    try:
        r = new_relay("=> ask: turn the lamp off")
        os.environ["IRIS_ASK_TTL_S"] = "0.2"
        hear(r, "lamp of")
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
            r.repairs.note(
                req,
                m.Repair("do", "c", "next", "c"),
                "ran",
                "none",
                None,
                lambda: (True, 0.5),
            )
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
    r.local.dispatch = lambda intent, req, started: req.on_done and req.on_done("ran")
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


def test_the_music_state_is_the_one_at_decision_time():
    """The record says what the player did when the request was decided, not what it did
    because of the command (a pause that ran is "playing" there)."""
    r = new_relay("=> ask: pause the music", music=PLAYING)
    line = [PLAYING]
    r.local.music_line = lambda: line[0]
    plain = r.dispatched.append

    def dispatch(intent, req, started):
        line[0] = (
            "Music: paused."  # the command took effect before the record is queued
        )
        plain((intent.name,))
        req.on_done("ran")

    r.local.dispatch = dispatch
    hear(r, "pours the music")
    check(r.dispatched, f"nothing ran: {LOGS}")
    got = records()[-1]
    check(got["music"] == "playing", f"the state after the action was recorded: {got}")
    # an ask answered later keeps the state when it was asked
    r = new_relay("=> ask: turn the lamp off", music=PLAYING)
    line = [PLAYING]
    r.local.music_line = lambda: line[0]
    hear(r, "lamp of")
    line[0] = "Music: paused."
    for item in list(r.voice._q):
        if item[2] is not None:
            m.question_asked(item[2])
    hear(r, "yes", name_at="")
    check(records()[-1]["how"] == "ask", records()[-1])
    check(records()[-1]["music"] == "playing", records()[-1])


def note_with(log, voice, text="necks song", understood="next song", fresh=True):
    if fresh:
        sandbox()
    COUNTER[0] += 1
    wav = m.NOTES / f"{COUNTER[0]}.wav"
    wav.write_bytes(b"RIFF")
    req = m.Utterance(text, "wake", wav, None, time.time())
    log.note(
        req,
        m.Repair("do", understood, "next", m.label_text_of(text, understood)),
        "ran",
        "playing",
        None,
        voice,
    )
    return req


def test_only_his_voice_is_kept_in_the_store():
    """Another voice, a low score, no scorer answer and a scorer that breaks all leave no
    record and no audio; his voice leaves both; the scorer is asked in the writer."""
    for name, voice in (
        ("another voice", lambda: (False, -0.05)),
        ("no answer", lambda: (None, None)),
        ("no check", None),
        ("a broken scorer", lambda: 1 / 0),
    ):
        log = m.RepairLog(sync=True)
        note_with(log, voice)
        check(records() == [], f"{name}: a record was written: {records()}")
        check(
            not list((TMP / "repairs").glob("*.wav")),
            f"{name}: audio was copied",
        )
    log = m.RepairLog(sync=True)
    req = note_with(log, lambda: (True, 0.5))
    got = records()
    check(len(got) == 1 and got[0]["voice_score"] == 0.5, f"{got}")
    check((TMP / "repairs" / got[0]["wav"]).read_bytes() == b"RIFF", "no audio")
    check(req.wav.exists(), "the spool copy was moved")
    # every kind of record the relay makes is checked: alias, repair, ask
    for text, reply, how in (
        ("lamb off", "=> answer\nno", "alias"),
        (
            "send a name up for five minutes",
            "=> hermes: set a timer for five minutes",
            "repair",
        ),
    ):
        r = new_relay(reply, score=OTHERS)
        hear(r, text, name_at="alone" if how == "repair" else "first")
        check(
            not [x for x in records() if x["how"] == how],
            f"{how}: another voice was kept: {records()}",
        )
    r = new_relay("=> answer\nno", score=None)
    hear(r, "lamb off")
    check(
        not [x for x in records() if x["how"] == "alias"],
        "an alias with no scorer answer was kept",
    )
    r = new_relay("=> ask: turn the lamp off")
    hear(r, "lamp of")
    r.voiceprint.score = lambda wav: OTHERS
    r.voiceprint.scores.clear()
    r.voiceprint.verified.clear()
    with r.lock:
        r.drop_guess("test")
    check(
        not [x for x in records() if x["how"] == "ask"],
        f"an ask of another voice was kept: {records()}",
    )


def test_a_label_is_close_to_what_was_said_never_a_paraphrase():
    cases = (
        # (heard, understood, label)
        ("necks song", "next song", "next song"),
        (
            "uh no not that what's the time right now",
            "what's the time right now",
            "what's the time right now",
        ),
        ("brighter the lump", "make the lamp brighter", ""),
        ("make it fist teen", "make the timer fifteen minutes", ""),
    )
    for heard, understood, label in cases:
        got = m.label_text_of(heard, understood)
        check(got == label, f"{heard!r} -> {understood!r}: {got!r}, wanted {label!r}")
    # the file keeps both, and a paraphrase is never label_ok
    log = m.RepairLog(sync=True)
    note_with(log, lambda: (True, 0.5), "brighter the lump", "make the lamp brighter")
    got = records()[-1]
    check(
        got["understood"] == "make the lamp brighter"
        and got["label_text"] == ""
        and got["label_ok"] is False,
        got,
    )
    # an alias rewrite is close verbatim
    r = new_relay("=> answer\nno")
    hear(r, "lamb off")
    got = records()[-1]
    check(got["label_text"] == "lamp off" and got["label_ok"] is True, got)


def test_a_record_is_made_only_when_the_handler_ran():
    r = new_relay("=> hermes: set a timer for five minutes")
    r.declines.add("timer_set")
    hear(r, "send a name up for five minutes")
    check(records() == [], f"a declined handler was recorded as ran: {records()}")
    check(len(hermes_runs(r)) == 1, "the declined command did not reach Hermes")
    check(hermes_runs(r)[0][3].on_done is None, "Hermes would record it again")


def test_a_correction_for_a_record_not_yet_written_is_not_lost():
    """The writer is started on the first item; a stop that arrives while the record is
    still queued is written after it, so the amendment finds its record."""
    now = [1000.0]
    gate = threading.Event()
    log = m.RepairLog(clock=lambda: now[0])
    sandbox()
    real = log.write

    def slow(item):
        gate.wait(5)
        real(item)

    log.write = slow
    req = note_with(log, lambda: (True, 0.5))
    now[0] += 1
    log.observe("stop", None)
    gate.set()
    log.drain()
    got = records()
    check(
        [bool(x.get("amend")) for x in got] == [False, True],
        f"the amendment was lost or came first: {got}",
    )
    # one writer however many threads note at once
    log = m.RepairLog(clock=lambda: now[0])
    sandbox()
    threads = [
        threading.Thread(
            target=note_with,
            args=(log, lambda: (True, 0.5), "necks song", "next song", False),
        )
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    log.drain()
    check(
        len(records()) == 8,
        f"a record was lost with 8 threads noting: {len(records())}",
    )
    del req


def test_the_audio_cap_and_a_missing_source():
    sandbox()
    os.environ["IRIS_REPAIR_LOG_MAX_GB"] = "0.000000003"  # 3 bytes
    try:
        log = m.RepairLog(sync=True)
        note_with(log, lambda: (True, 0.5))
        note_with(log, lambda: (True, 0.5), "again song", "next song", fresh=False)
        got = records()
        check(len(got) == 2 and [x["wav"] for x in got] == ["", ""], f"{got}")
        check(not list((TMP / "repairs").glob("*.wav")), "copied above the cap")
        check(sum("audio cap" in line for line in LOGS) == 1, f"{LOGS}")
    finally:
        os.environ.pop("IRIS_REPAIR_LOG_MAX_GB", None)
    # the source is gone: the record has no wav name
    sandbox()
    log = m.RepairLog(sync=True)
    req = note_with(log, lambda: (True, 0.5))
    req.wav.unlink()
    sandbox()
    for old in (TMP / "repairs").glob("*"):
        old.unlink()
    log.note(
        req,
        m.Repair("do", "next song", "next", "next song"),
        "ran",
        "none",
        None,
        lambda: (True, 0.5),
    )
    check(records()[-1]["wav"] == "", f"a wav name for a missing file: {records()[-1]}")


def test_the_store_folder_is_made_private_once():
    sandbox()
    deep = TMP / "newroot" / "a" / "b"
    os.environ["IRIS_REPAIR_LOG_DIR"] = str(deep)
    calls = []
    real = os.chmod
    os.chmod = lambda *a, **k: (calls.append(str(a[0])), real(*a, **k))[1]
    try:
        log = m.RepairLog(sync=True)
        note_with(log, lambda: (True, 0.5), fresh=False)
        first = [c for c in calls if "newroot" in c and not c.endswith(".part")]
        note_with(log, lambda: (True, 0.5), fresh=False)
        second = [c for c in calls if "newroot" in c and not c.endswith(".part")]
    finally:
        os.chmod = real
        os.environ["IRIS_REPAIR_LOG_DIR"] = str(TMP / "repairs")
    check(len(first) == 3, f"each new folder is chmodded once as made: {first}")
    check(second == first, f"chmod on every write: {second}")
    for path in (TMP / "newroot", TMP / "newroot" / "a", deep):
        check(oct(path.stat().st_mode & 0o777) == "0o700", f"{path}")
    shutil.rmtree(TMP / "newroot", True)


def test_the_held_run_is_stopped_once_and_every_how_is_known():
    for how in ("alias", "repair", "ask", "acted", "do"):
        check(how in m.REPAIR_HOWS, f"{how} is not in REPAIR_HOWS")
    for reply, music, text in (
        ("=> ask: next song", PLAYING, "necks song"),
        ("=> do: make the lamp brighter", "", "brighter the lump"),
    ):
        r = new_relay(reply, music=music)
        calls = []
        r.stop_held = lambda req, calls=calls, real=r.stop_held: (
            calls.append(1),
            real(req),
        )[1]
        hear(r, text)
        check(r.dispatched, f"{reply}: nothing ran {LOGS}")
        check(len(calls) <= 2, f"{reply}: stop_held called {len(calls)} times")
    # the ask route: the fast tier's hand-over and its closing no-op, never the action too
    r = new_relay("=> ask: next song", music=PLAYING)
    calls = []
    r.stop_held = lambda req: (calls.append(1), False)[1]
    hear(r, "necks song")
    check(len(calls) == 2, f"the ask route stopped the held run {len(calls)} times")


def test_a_do_run_reports_how_it_ended_to_the_store():
    for reply, failed, want in (
        ("It is sunny.", False, "ran"),
        ("[IGNORE]", False, "no_answer"),
        ("The run ended as failed.", True, "failed"),
    ):
        r = new_relay("=> do: what is the weather tomorrow")
        hear(r, "what is the weather tomorow")
        req = hermes_runs(r)[0][3]
        r.runs["run-x"] = {"req": req}
        r.run_outcome("run-x", reply, failed)
        got = records()[-1]
        check(got["outcome"] == want and got["intent"] == "hermes", got)
        check(got["label_ok"] is False, got)
    # a stopped request has no outcome
    r = new_relay("=> do: what is the weather tomorrow")
    hear(r, "what is the weather tomorow")
    count = len(records())
    req = hermes_runs(r)[0][3]
    req = req._replace(pend=m.PendingToken(r.pending))
    req.pend.cancelled = True
    r.runs["run-y"] = {"req": req}
    r.run_outcome("run-y", "It is sunny.", False)
    check(len(records()) == count, "a stopped run was recorded")


def test_an_alias_the_listener_sent_is_recorded_too():
    r = new_relay("=> answer\nno")
    COUNTER[0] += 1
    wav = m.NOTES / f"{COUNTER[0]}.wav"
    wav.write_bytes(b"RIFF")
    r.on_session(
        "lamb off",
        wav,
        origin="wake",
        listened=m.Listened(
            name_at="first", intent={"name": "lamp_off", "args": {}}, early=True
        ),
    )
    for t in r.threads:
        t.join(5)
    check([d[0] for d in r.dispatched] == ["lamp_off"], f"{r.dispatched} {LOGS}")
    got = records()
    check(
        len(got) == 1
        and got[0]["how"] == "alias"
        and got[0]["understood"] == "lamp off",
        f"a listener intent that rewrote the words was not recorded: {got}",
    )


def test_nothing_is_done_when_the_request_is_overtaken_while_the_voice_is_scored():
    """The scorer takes time: a stop or a newer session that came meanwhile wins."""

    def newer(r):
        def score(wav):
            r.latest_session_at = time.time() + 100
            return HIS

        return score

    def stopped(r):
        def score(wav):
            r.runs_started[0][3].pend.cancelled = True
            return HIS

        return score

    for name, make in (("newer session", newer), ("stop", stopped)):
        for reply, music, text in (
            ("=> do: make the lamp brighter", "", "brighter the lump"),
            ("=> do: what is the weather tomorrow", "", "what is the weather tomorow"),
            ("=> ask: next song", PLAYING, "necks song"),
        ):
            r = new_relay(reply, music=music)
            r.voiceprint = m.VoiceprintGate(make(r))
            hear(r, text, name_at="alone")  # alone: the gate does not score it first
            check(
                r.dispatched == [],
                f"{name}, {reply}: acted after being overtaken: {r.dispatched}",
            )
            check(
                not hermes_runs(r) and queued(r) == [],
                f"{name}, {reply}: {r.runs_started} {queued(r)}",
            )
            check(not records(), f"{name}, {reply}: recorded {records()}")


def test_a_do_to_hermes_adopts_the_held_run_and_keeps_the_latency_line():
    r = new_relay("=> do: what is the weather tomorrow")
    adopted, stopped = [], []
    held = type("H", (), {})()
    r.adopt_held = lambda req: (adopted.append(req), True)[1]
    r.stop_held = lambda req: (stopped.append(req), False)[1]
    # the held run carries his raw words: the do that only leaves words out may adopt it
    req = m.Utterance(
        "uh what is the weather tomorrow", "wake", None, None, time.time()
    )
    req = req._replace(held=held, fast_s=0.4)
    r.hand_do_to_hermes(req, "what is the weather tomorrow", "none")
    check(len(adopted) == 1 and not stopped, f"{adopted} {stopped}")
    check(adopted[0].fast_s == 0.4 and adopted[0].route == "hermes", adopted[0])
    check(adopted[0].spec == "adopted", adopted[0])
    # no scorer answer: the same held run is adopted, not stopped and restarted
    del adopted[:]
    r.hand_raw(req)
    check(len(adopted) == 1 and not stopped, f"{adopted} {stopped}")
    # a do that changes words stops the held run (it has the raw words) and starts afresh
    del adopted[:]
    req = req._replace(text="what is the weather tomorow")
    r.hand_do_to_hermes(req, "what is the weather tomorrow", "none")
    check(not adopted and len(stopped) == 1, f"{adopted} {stopped}")
    run = hermes_runs(r)[-1]
    check(
        run[3].spec == "" and run[3].fast_s == 0.4 and run[3].route == "hermes", run[3]
    )


def test_a_value_he_did_not_say_is_not_acted_on():
    # "fifteen" is in his words: it runs; a count that is not is asked
    r = new_relay("=> do: set a timer for fifteen minutes")
    hear(r, "set a timer for fifteen minutes uh")
    check([d[0] for d in r.dispatched] == ["timer_set"], f"{r.dispatched} {LOGS}")
    r = new_relay("=> do: set a timer for fifteen minutes")
    hear(r, "send a name up for fist teen")
    check(r.dispatched == [], f"an invented value ran: {r.dispatched}")
    check(
        queued(r) == ["Did you mean set a timer for fifteen minutes?"], f"{queued(r)}"
    )
    r = new_relay("=> ask: set the volume to fifty", music=PLAYING)
    hear(r, "set the volume to fif tea")
    check(r.dispatched == [], f"an invented level ran at once: {r.dispatched}")


def test_unmute_is_never_acted_on_and_a_play_query_matches_whole_words():
    r = new_relay("=> do: unmute", music=PLAYING)
    hear(r, "on mute")
    check(r.dispatched == [], f"{r.dispatched}")
    r = new_relay("=> ask: unmute", music=PLAYING)
    hear(r, "on mute")
    check(r.dispatched == [], f"{r.dispatched}")
    r = new_relay("=> do: play queen")
    r.add_exchange("a queenly thing", "ok")
    hear(r, "pray clean now")
    check(
        r.dispatched == [],
        f"a query that is part of a word was grounded: {r.dispatched}",
    )


def test_the_prompt_example_for_a_local_command_is_a_local_command():
    prompt = m.FAST_PROMPT
    marker = "is => do: "
    start = prompt.index("Examples:")
    first = prompt[prompt.index(marker, start) + len(marker) :].split(";")[0]
    found = intents.match(first.strip().rstrip("."), "wake")
    check(found is not None, f"the lead example matches no local intent: {first!r}")
    check("fist teen" not in prompt, "the old example is still in the prompt")


tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
for fn in sorted(tests, key=lambda f: f.__code__.co_firstlineno):
    fn()
print("ok: do, the music shortcut and the repairs store")
