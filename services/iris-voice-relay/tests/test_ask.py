"""Garbled requests: the fast tier's reference of his usual commands, the "=> ask: <guess>"
route, the "Did you mean ...?" flow, and the not-caught line for an addressed [IGNORE].
Run: python3 -I services/iris-voice-relay/tests/test_ask.py (from the repo root).

Everything is stubbed: the fast tier's POST is a fake stream, the voiceprint scorer is a
function, the local dispatch and the Hermes start are recorders, and the only files are in a
temporary directory."""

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
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-ask-test-"))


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
    for name in ("IRIS_FAST", "IRIS_ROUTE", "IRIS_ASK_TTL_S", "IRIS_VOICEPRINT_MIN"):
        os.environ.pop(name, None)


# ---- the reference ---------------------------------------------------------------------


def test_the_reference_is_built_from_the_command_table():
    text = intents.usual_commands()
    for word in (
        "pause",
        "resume",
        "next",
        "previous",
        "volume up",
        "volume down",
        "play music",
        "play <song>",
        "lamp commands",
        "brighter",
        "dimmer",
        "party",
        "timer for 5 minutes",
        "cancel the timer",
        "what time is it",
        "stop talking",
    ):
        check(word in text.lower(), f"{word!r} is not in the reference: {text}")
    check("lamb" in text and "= lamp" in text, f"no lamp sound-alike: {text}")
    check("person songs" in text and "puzzle songs" in text, f"no bent pause: {text}")
    check(text == intents.usual_commands(), "the reference changed between two calls")
    # about 4 characters a token: the brief's budget is 120 tokens
    check(len(text) <= 480, f"the reference is {len(text)} characters")
    check("\u2014" not in text, "an em dash in the reference")
    check(
        intents.reference_gaps() == [],
        f"intents with no place: {intents.reference_gaps()}",
    )
    # every shown phrase's sample is still mapped to its intent by the matcher
    for _, entries in intents.REFERENCE:
        for name, phrase, sample in entries:
            found = intents.match(sample, "wake")
            check(found is not None and found.name == name, f"{sample!r}: {found}")


def test_a_phrase_the_matcher_lost_and_a_new_intent_are_noticed():
    real = intents.INTENTS
    try:
        intents.INTENTS = real + [("zap", intents.rows(r"zap"), "zap")]
        check(intents.reference_gaps() == ["zap"], f"{intents.reference_gaps()}")
    finally:
        intents.INTENTS = real
    real_match = intents.match
    try:  # a sample the matcher no longer understands is left out of the prompt
        intents.match = lambda s, o="wake", *a, **k: (
            None if s == "cancel the timer" else real_match(s, o, *a, **k)
        )
        check(
            "cancel the timer" not in intents.usual_commands(), "a lost phrase stayed"
        )
        check("pause" in intents.usual_commands(), "the rest went too")
    finally:
        intents.match = real_match


def test_the_sound_alikes_come_from_the_alias_file():
    path = TMP / "aliases.json"
    path.write_text(
        json.dumps(
            {
                "replace": {"lamb": "lamp", "lump": "lamp", "laps": "lamp"},
                "bent": [
                    {
                        "to": "pause the music",
                        "heard": ["person", "puzzle", "whyd"],
                        "objects": ["songs"],
                    }
                ],
            }
        )
    )
    got = intents.sound_alikes(path)
    check(got.startswith("lamb, lump = lamp;"), got)  # two of three, in file order
    check("person songs, puzzle songs = pause the music" in got, got)
    path.write_text(json.dumps({"replace": {}, "bent": []}))
    check(intents.sound_alikes(path) == "", "no entries, a line")
    check(intents.sound_alikes(TMP / "missing.json") == "", "a missing file")


def test_the_prompt_is_constant_and_carries_the_reference_and_the_route():
    prompt = m.fast_prompt()
    check(prompt == m.fast_prompt() == m.fast_prompt(), "the system prompt moved")
    check(intents.usual_commands() in prompt, "the reference is not in the prompt")
    check("=> ask: <guess>" in prompt and "SOUNDS" in prompt, "no ask route")
    os.environ["IRIS_ROUTE"] = "0"
    try:
        check("=> ask" not in m.fast_prompt(), "IRIS_ROUTE=0 offers the route")
    finally:
        os.environ.pop("IRIS_ROUTE")


def test_the_ask_route_is_parsed_and_the_guess_cleaned():
    check(
        m.parse_header_say("=> ask: pause the music") == ("ask", "pause the music", ""),
        "header",
    )
    check(m.parse_header_say("`=> ASK: pause the music`")[0] == "ask", "wrapped header")
    check(m.parse_header_say("=> asked")[0] == "unknown", "a longer word is no route")
    check(
        m.guess_words('"Pause the *music*?"') == "Pause the music",
        m.guess_words('"Pause the *music*?"'),
    )
    long = "turn the lamp to a warm cozy colour and then dim it a lot"
    check(m.guess_words(long) == " ".join(long.split()[:8]), m.guess_words(long))
    check(m.guess_words("=> hermes: x\nsecond line") == "second line", "headers kept")
    check(m.guess_words("") == "" and m.guess_words("  ?!  ") == "", "empty guess")
    req = lambda **kw: m.Utterance("t", **kw)
    check(m.ask_refusal(req(origin="wake", name_at="first")) is None, "first")
    check(m.ask_refusal(req(origin="wake", name_at="last")) is None, "last")
    check(m.ask_refusal(req(origin="wake", name_at="alone")) is None, "alone")
    for bad in (
        req(origin="wake", name_at=""),
        req(origin="follow", name_at="first"),
        req(origin="armed"),
        req(origin="heard"),
    ):
        check(m.ask_refusal(bad) is not None, f"offered for {bad.origin} {bad.name_at}")
    check(m.ask_refusal(object()) is not None, "a request of another shape")


# ---- the flow --------------------------------------------------------------------------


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


HIS, OTHERS = 0.5, -0.05
COUNTER = [0]


def new_relay(post=None, score=HIS):
    """A relay whose fast tier posts to `post`, whose voiceprint scorer returns `score`
    and whose local dispatch and Hermes start are recorders."""
    r = m.Relay()
    r.threads, r.dispatched, r.started = [], [], []
    r.fast.post = post or FakePost()
    r.fast.weather = lambda: ""
    r.fast.music = lambda: ""
    r.fast.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn)),
        r.threads[-1].start(),
    )
    r.voiceprint = m.VoiceprintGate(lambda wav: score)
    r.local.dispatch = lambda intent, req, started: r.dispatched.append(
        (intent.name, req.origin, req.text)
    )
    r.local.soloist_playing = lambda: False
    r.start_run = lambda req, session=None, test=False, fast=True, **kw: (
        (r.started.append((req.text, fast)))
        or (r.fast.takes(req, session, test) if fast else None)
    )
    del LOGS[:]
    return r


def hear(r, text, origin="wake", name_at="first", bare=False):
    """A session from the listener with a recording on disk, taken by the relay."""
    COUNTER[0] += 1
    wav = m.NOTES / f"{COUNTER[0]}.wav"
    wav.write_bytes(b"RIFF")
    r.on_session(
        text,
        wav,
        origin=origin,
        bare=bare,
        listened=m.Listened(name_at=name_at),
    )
    for t in r.threads:
        t.join(5)
    del r.threads[:]


def posts(r):
    return [p[0] for p in list(r.voice._posts.queue)]


def queued(r):
    return [item[1] for item in r.voice._q]


def spoken(r):
    """The prompt has been said to its end: the speaker's own call (the mic is armed)."""
    for item in list(r.voice._q):
        if item[2] is not None:
            m.question_asked(item[2])
    del r.voice._q[:]


def ask_for(text="puzzle songs", guess="pause the music", **kw):
    post = FakePost(FakeStream([f"=> ask: {guess}\n"]))
    r = new_relay(post, **kw)
    hear(r, text)
    return r, post


def test_an_addressed_garbled_request_gets_one_question():
    r, post = ask_for("I resist not posting this house", "pause the music")
    check(queued(r) == ["Did you mean pause the music?"], f"{queued(r)} {LOGS}")
    check(
        "You: heard: I resist not posting this house -> asked: pause the music"
        in posts(r),
        f"{posts(r)}",
    )
    check("Iris: Did you mean pause the music?" in posts(r), f"{posts(r)}")
    check(
        r.history[-1][1:]
        == ("I resist not posting this house", "Did you mean pause the music?"),
        f"{r.history}",
    )
    check(r.started == [("I resist not posting this house", True)], f"{r.started}")
    check(
        r.guessing is not None and r.guessing["guess"] == "pause the music", "no guess"
    )
    check(not m.ARM.exists(), "the mic was armed before the question was spoken")
    spoken(r)
    check(m.ARM.exists(), "the mic was not armed once it was spoken")
    check(r.live_guess() is not None, "the guess is not answerable once spoken")
    # the name note is in the request, the system prompt is the constant one
    body = post.calls[0]
    check(
        body["messages"][0]["content"] == m.fast_prompt(), "the system prompt changed"
    )
    last = body["messages"][-1]["content"]
    check(m.ADDRESSED_NOTE in last and last.endswith("this house"), f"{last}")
    check(not any("resist" in line for line in LOGS), f"his words were logged: {LOGS}")


def test_the_guess_is_cut_to_eight_words_and_cleaned():
    r, _ = ask_for("blah", "turn the lamp to a warm cozy colour and then dim it a lot")
    check(
        queued(r) == ["Did you mean turn the lamp to a warm cozy colour?"],
        f"{queued(r)}",
    )


def test_yes_runs_the_guess_locally_with_the_original_origin():
    r, post = ask_for()
    spoken(r)
    hear(r, "yes", name_at="")
    check(
        r.dispatched == [("pause", "wake", "pause the music")],
        f"{r.dispatched} {LOGS}",
    )
    check(r.guessing is None, "the guess stayed after the yes")
    check(len(post.calls) == 1, "the fast tier was asked for the guess")
    check(
        not any(p.startswith("You: pause the music") for p in posts(r)), f"{posts(r)}"
    )
    check("You: yes" in posts(r), f"{posts(r)}")
    # a second yes is no longer an answer to anything
    hear(r, "yes", name_at="")
    check(len(r.dispatched) == 1, f"{r.dispatched}")


def test_a_yes_for_a_guess_that_is_no_command_goes_to_the_fast_tier_unable_to_ask_again():
    post = FakePost(
        FakeStream(["=> ask: what is the weather tomorrow\n"]),
        FakeStream(["=> ask: what is the weather tomorrow\n"]),
    )
    r = new_relay(post)
    hear(r, "wetter tomorrow")
    spoken(r)
    hear(r, "yes please", name_at="")
    check(r.dispatched == [], f"{r.dispatched}")
    # the fast tier took it first, then (its ask refused) Hermes got it as the guess said it
    check(
        r.started[-2:]
        == [
            ("what is the weather tomorrow", True),
            ("what is the weather tomorrow", False),
        ],
        f"{r.started}",
    )
    # the guess carries no name: the fast tier's ask is refused, not asked again
    check(r.guessing is None, "it asked again")
    check(any("fast: ask refused" in line for line in LOGS), f"{LOGS}")


def test_no_and_anything_else_drop_the_guess_in_silence():
    for answer in ("no", "No, don't.", "nope"):
        r, _ = ask_for()
        spoken(r)
        hear(r, answer, name_at="")
        check(r.guessing is None and r.dispatched == [], f"{answer}: {r.dispatched}")
        check(queued(r) == [], f"{answer}: she said {queued(r)}")
        check(r.started == [("puzzle songs", True)], f"{answer}: {r.started}")
    # something else is a new request and supersedes the guess
    r, _ = ask_for()
    spoken(r)
    hear(r, "skip the song", name_at="first")
    check(r.dispatched == [("next", "wake", "skip the song")], f"{r.dispatched}")
    check(r.guessing is None, "the guess outlived a new request")
    check(queued(r) == [], f"{queued(r)}")
    # a long sentence that holds a yes is no answer
    r, _ = ask_for()
    spoken(r)
    hear(r, "yes I would like to hear something else entirely", name_at="")
    check(r.dispatched == [] and r.guessing is None, f"{r.dispatched}")


def test_the_guess_times_out():
    os.environ["IRIS_ASK_TTL_S"] = "0.2"
    try:
        r, _ = ask_for()
        spoken(r)
        time.sleep(0.4)
        hear(r, "yes", name_at="")
        check(r.dispatched == [], f"a yes after the time ran the guess: {r.dispatched}")
        check(r.guessing is None, "the guess stayed")
        check(any("timed out" in line for line in LOGS), f"{LOGS}")
        # the housekeeping drops a stale guess too
        r, _ = ask_for()
        spoken(r)
        time.sleep(0.4)
        with r.lock:
            r.expire_questions()
        check(r.guessing is None, "expire_questions kept it")
        # a prompt that was never spoken cannot be answered, and is skipped once dropped
        r, _ = ask_for()
        check(r.live_guess() is None and r.guessing is not None, "unspoken")
        hear(r, "yes", name_at="")
        check(r.dispatched == [], f"an unheard prompt took a yes: {r.dispatched}")
    finally:
        os.environ.pop("IRIS_ASK_TTL_S")
    check(m.ask_ttl_s() == m.ASK_TTL_DEFAULT_S == 12, "the default is not 12 s")


def test_an_armed_yes_answers_inside_the_time_and_a_heard_one_never_does():
    r, _ = ask_for()
    spoken(r)
    hear(r, "yes", origin="armed", name_at="")
    check(r.dispatched == [("pause", "wake", "pause the music")], f"{r.dispatched}")
    r, _ = ask_for()
    spoken(r)
    hear(r, "yes", origin="heard", name_at="")
    check(r.dispatched == [] and r.guessing is not None, f"{r.dispatched}")
    # an armed session that is no yes or no leaves the guess for its time
    r, _ = ask_for()
    spoken(r)
    hear(r, "what a day", origin="armed", name_at="")
    check(r.dispatched == [], f"{r.dispatched}")


def test_ask_is_never_offered_without_her_name_or_for_heard_and_armed():
    cases = (
        ("wake", ""),  # a sound-alike wake, "Friday", an older listener
        ("follow", ""),
        ("follow", "first"),
    )
    for origin, name_at in cases:
        post = FakePost(FakeStream(["=> ask: pause the music\n"]))
        r = new_relay(post)
        hear(r, "puzzle songs please now", origin=origin, name_at=name_at)
        check(r.guessing is None, f"{origin}/{name_at}: a guess was put")
        check(queued(r) == [], f"{origin}/{name_at}: she said {queued(r)}")
        check(
            any("fast: ask refused" in line for line in LOGS),
            f"{origin}/{name_at}: {LOGS}",
        )
        # the request went to Hermes with his own words, not the guess
        check(
            r.started
            and r.started[-1][1] is False
            and "pause the music" not in r.started[-1][0],
            f"{origin}/{name_at}: {r.started}",
        )
        body = post.calls[0]["messages"][-1]["content"]
        check(m.ADDRESSED_NOTE not in body, f"{origin}/{name_at}: the note was sent")
    # heard and armed sessions never reach the fast tier at all
    for origin in ("heard", "armed"):
        post = FakePost(FakeStream(["=> ask: pause the music\n"]))
        r = new_relay(post)
        hear(r, "puzzle songs please now", origin=origin, name_at="first")
        check(post.calls == [] and r.guessing is None, f"{origin}: {post.calls}")
    # an empty guess is refused too
    post = FakePost(FakeStream(["=> ask:\n"]))
    r = new_relay(post)
    hear(r, "mumble mumble here")
    check(r.guessing is None and queued(r) == [], f"{queued(r)}")


def test_stop_and_hold_still_work_while_a_guess_is_open():
    r, _ = ask_for()
    spoken(r)
    r.barge_session = lambda req: req.text == "stop"
    hear(r, "stop", name_at="")
    check(r.dispatched == [] and r.guessing is not None, f"{r.dispatched}")
    check(r.live_guess() is not None, "stop dropped the guess")


# ---- the not-caught line ----------------------------------------------------------------


def finish_ignored(r, rid, run):
    r.finish_run(rid, run["session"], "[IGNORE]", False, run["seq"])


def with_hermes_run(text, name_at, score=HIS, origin="wake"):
    """A relay with a run for `text` that went to Hermes (the fast tier replied => hermes)."""
    post = FakePost(FakeStream(["=> hermes\n"]))
    r = new_relay(post, score=score)
    r.start_run = m.Relay.start_run.__get__(r)
    r.fast.takes = lambda *a, **k: False  # straight to Hermes
    m.api = lambda method, path, body=None, timeout=30: {"run_id": "r1"}
    saved = m.RunWatcher
    m.RunWatcher = type(
        "NoWatcher",
        (),
        {"__init__": lambda self, *a, **k: None, "run": lambda self: None},
    )
    try:
        hear(r, text, origin=origin, name_at=name_at)
    finally:
        m.RunWatcher = saved
    ((rid, run),) = r.runs.items()
    return r, rid, run


def test_an_ignored_addressed_request_says_not_caught():
    for name_at in ("first", "last", "alone"):
        r, rid, run = with_hermes_run("puzzle songs please", name_at)
        finish_ignored(r, rid, run)
        check(queued(r) == [m.NOT_CAUGHT], f"{name_at}: {queued(r)}")
        check(
            posts(r) == ["You: puzzle songs please", f"Iris: {m.NOT_CAUGHT}"],
            f"{name_at}: {posts(r)}",
        )
        check(any("ignored after an addressed request" in l for l in LOGS), f"{LOGS}")
        check(r.history == [], f"{name_at}: remembered {r.history}")
        check(not any("puzzle" in l for l in LOGS), f"his words were logged: {LOGS}")


def test_an_ignored_request_stays_silent_when_she_was_not_addressed_or_he_was_not_heard():
    silent = (
        ("name not said", {"name_at": "", "score": HIS}),
        ("short text", {"name_at": "first", "score": HIS, "text": "puzzles"}),
        # a name alone is never judged by the gate, so another voice reaches Hermes
        ("not his voice", {"name_at": "alone", "score": OTHERS}),
        ("no scorer answer", {"name_at": "first", "score": None}),
        ("a follow session", {"name_at": "first", "score": HIS, "origin": "follow"}),
    )
    for label, kw in silent:
        text = kw.pop("text", "puzzle songs please")
        r, rid, run = with_hermes_run(text, **kw)
        finish_ignored(r, rid, run)
        check(queued(r) == [] and posts(r) == [], f"{label}: {queued(r)} {posts(r)}")
        check(any("ignored as background audio" in l for l in LOGS), f"{label}: {LOGS}")


def test_the_gate_remembers_the_recordings_it_scored_as_his():
    asked = []
    gate = m.VoiceprintGate(lambda wav: asked.append(wav) or HIS)
    req = m.Utterance(
        "play the song", "wake", m.NOTES / "x.wav", None, time.time(), name_at="first"
    )
    check(gate.rejects(req, lambda: False) is False, "his voice was rejected")
    check(gate.his_voice(req) is True and len(asked) == 1, f"scored again: {asked}")
    other = req._replace(wav=m.NOTES / "y.wav")
    check(gate.his_voice(other) is True and len(asked) == 2, "an unscored recording")
    low = m.VoiceprintGate(lambda wav: OTHERS)
    check(low.his_voice(req) is False, "another voice was his")
    check(
        m.VoiceprintGate(lambda wav: None).his_voice(req) is False, "no answer was his"
    )
    check(gate.his_voice(req._replace(wav=None)) is False, "no recording was his")


sandbox()
test_the_reference_is_built_from_the_command_table()
test_a_phrase_the_matcher_lost_and_a_new_intent_are_noticed()
test_the_sound_alikes_come_from_the_alias_file()
test_the_prompt_is_constant_and_carries_the_reference_and_the_route()
test_the_ask_route_is_parsed_and_the_guess_cleaned()
test_an_addressed_garbled_request_gets_one_question()
test_the_guess_is_cut_to_eight_words_and_cleaned()
test_yes_runs_the_guess_locally_with_the_original_origin()
test_a_yes_for_a_guess_that_is_no_command_goes_to_the_fast_tier_unable_to_ask_again()
test_no_and_anything_else_drop_the_guess_in_silence()
test_the_guess_times_out()
test_an_armed_yes_answers_inside_the_time_and_a_heard_one_never_does()
test_ask_is_never_offered_without_her_name_or_for_heard_and_armed()
test_stop_and_hold_still_work_while_a_guess_is_open()
test_an_ignored_addressed_request_says_not_caught()
test_an_ignored_request_stays_silent_when_she_was_not_addressed_or_he_was_not_heard()
test_the_gate_remembers_the_recordings_it_scored_as_his()
print("ok: the reference, the ask route and its flow, the not-caught line")
