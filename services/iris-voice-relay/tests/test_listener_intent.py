"""Run: python3 -I services/iris-voice-relay/tests/test_listener_intent.py (from the repo root).

Checks the listener's "intent" and "early" keys in the spool json: a valid intent is
dispatched as sent, without waiting on the relay's matcher; an invalid one, or one the
relay's own origin rules refuse, is ignored with a logged reason and the normal path runs;
an intent the matcher would not have found is run and logged by name only; "early" adds
early=yes to the local latency line and nowhere else; a json without the keys behaves as
before. Everything is stubbed: the local handlers are never run (dispatch is a recorder),
and the only files touched are in a temporary directory.
"""

import importlib.util
import json
import os
import pathlib
import re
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
# The module the relay itself uses (load_sibling makes its own copy): the spies below must sit
# on this one, or they never see a call the relay makes.
intents = m.iris_intents
LOGS = []
m.log = LOGS.append
EVENTS = []  # "dispatch", "match" in the order they happened
GATE = []  # non-empty while the yes/no gate (spoken_answer) is looking at a text
REAL_MATCH, REAL_HEARD = intents.match, intents.heard_command
REAL_ANSWER = m.spoken_answer


def spy_match(*args, **kwargs):
    if not GATE:
        EVENTS.append("match")
    return REAL_MATCH(*args, **kwargs)


def spy_heard(*args, **kwargs):
    if not GATE:
        EVENTS.append("match")
    return REAL_HEARD(*args, **kwargs)


def spy_answer(text):
    """The yes/no gate asks heard_command whether a text is a music command, so that one is
    never taken as an answer. That look is not the matcher deciding the request, so it is
    not an event."""
    GATE.append(1)
    try:
        return REAL_ANSWER(text)
    finally:
        GATE.pop()


intents.match, intents.heard_command = spy_match, spy_heard
m.spoken_answer = spy_answer


def matched_before_dispatch():
    """True when the relay's matcher ran before the listener's intent was dispatched."""
    check("dispatch" in EVENTS, f"nothing was dispatched: {EVENTS}")
    return "match" in EVENTS[: EVENTS.index("dispatch")]


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def sandbox():
    os.environ["IRIS_FAST"] = "0"
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-listener-intent-test-"))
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
    return tmp


COUNTER = [0]


def new_relay():
    """A relay whose local dispatch and Hermes start are recorders."""
    r = m.Relay()
    r.dispatched, r.started = [], []

    def dispatch(intent, req, started):
        EVENTS.append("dispatch")
        r.dispatched.append((intent, req))

    r.local.dispatch = dispatch
    r.start_run = lambda req, session=None, test=False, fast=True: r.started.append(
        req.text
    )
    return r


def spool(r, text, origin="wake", **extra):
    """Put a session json in the spool the way the listener does and take it."""
    COUNTER[0] += 1
    name = f"{COUNTER[0]}"
    job = m.SPOOL / f"{name}.json"
    job.write_text(
        json.dumps({"text": text, "audio": f"{name}.wav", "origin": origin, **extra})
    )
    (m.SPOOL / f"{name}.wav").write_bytes(b"RIFF")
    del LOGS[:], EVENTS[:]
    r.take_job(job)


def ignored_lines():
    return [x for x in LOGS if x.startswith("listener intent ignored")]


def differs_lines():
    return [x for x in LOGS if x.startswith("listener intent differs")]


def test_a_valid_intent_is_dispatched_as_sent():
    r = new_relay()
    cases = (
        ("What time is it?", "time", {}),
        ("Set the volume to 40%", "set_volume", {"n": "40"}),
        ("Play Bohemian Rhapsody", "play_named", {"q": "bohemian rhapsody"}),
        ("Play songs by Queen", "play_artist", {"q": "queen"}),
        ("Set a timer for 10 minutes", "timer_set", {"n": "10", "u": "minutes"}),
        ("Timer for half an hour", "timer_set", {"half": "half an hour"}),
        (
            "Remind me in 15 minutes to check the oven",
            "timer_set",
            {"n": "15", "u": "minutes", "what": "check the oven"},
        ),
    )
    for text, name, args in cases:
        spool(r, text, intent={"name": name, "args": args})
        got, req = r.dispatched[-1]
        handler = next(h for n, _, h in intents.INTENTS if n == name)
        check(
            got == intents.Intent(name, handler, args, intents.normalize(text)),
            f"{name}: dispatched {got}",
        )
        check(req.intent == {"name": name, "args": args}, f"{name}: req.intent")
        check(not matched_before_dispatch(), f"{name}: the matcher ran first: {EVENTS}")
        check(ignored_lines() == [], f"{name}: ignored: {LOGS}")
        check(differs_lines() == [], f"{name}: differs: {LOGS}")
    check(r.started == [], "a local intent reached Hermes")
    # an intent with no args key is fine for a command that takes none
    spool(r, "pause the music", intent={"name": "pause"})
    check(r.dispatched[-1][0].name == "pause", "args key is optional")
    # the listener's args are the handler's args: the matcher's are never merged in
    spool(
        r,
        "Set a timer for 10 minutes",
        intent={"name": "timer_set", "args": {"half": "half an hour"}},
    )
    check(
        r.dispatched[-1][0].args == {"half": "half an hour"},
        "args came from the matcher",
    )


BAD = (
    ({"name": "bogus"}, "unknown name"),
    ({"name": 5}, "unknown name"),
    ({"args": {}}, "unknown name"),
    ("pause", "not an object"),
    (["pause"], "not an object"),
    ({"name": "pause", "args": 5}, "args not an object"),
    ({"name": "pause", "args": {"q": "x"}}, "unexpected arg"),
    ({"name": "set_volume", "args": {"n": "40", "extra": "1"}}, "unexpected arg"),
    ({"name": "set_volume", "args": {"n": 40}}, "non-string arg"),
    ({"name": "timer_set", "args": {"n": "5", "u": None}}, "non-string arg"),
    ({"name": "play_named", "args": {}}, "bad q"),
    ({"name": "play_artist", "args": {"q": "  "}}, "bad q"),
    ({"name": "set_volume", "args": {}}, "bad n"),
    ({"name": "set_volume", "args": {"n": "150"}}, "bad n"),
    ({"name": "set_volume", "args": {"n": "four"}}, "bad n"),
    ({"name": "timer_set", "args": {}}, "missing duration"),
    ({"name": "timer_set", "args": {"n": "5"}}, "missing duration"),
    ({"name": "timer_set", "args": {"u": "minutes"}}, "missing duration"),
)


def test_an_invalid_intent_falls_back_to_the_matcher():
    r = new_relay()
    for raw, reason in BAD:
        spool(r, "pause the music", intent=raw, early=True)
        want = f"listener intent ignored ({reason})"
        check(ignored_lines() == [want], f"{raw!r}: {ignored_lines()}")
        got, _ = r.dispatched[-1]
        check(
            got == REAL_MATCH("pause the music"),
            f"{raw!r}: the matcher did not decide: {got}",
        )
        check(differs_lines() == [], f"{raw!r}: {LOGS}")
        check(
            not any("pause the music" in x.lower() for x in LOGS),
            f"{raw!r}: transcript in the log: {LOGS}",
        )
    # an unmatched text with a bad intent goes to Hermes, as without the intent
    n = len(r.dispatched)
    spool(r, "check the alerts", intent={"name": "bogus"})
    check(r.started == ["check the alerts"] and len(r.dispatched) == n, "not Hermes's")
    check(ignored_lines() == ["listener intent ignored (unknown name)"], f"{LOGS}")


def test_the_relays_origin_rules_still_apply():
    r = new_relay()
    # a no-wake session may run only the HEARD_OK intents, and only with a media word
    for origin in ("heard", "armed"):
        spool(r, "what time is it", origin, intent={"name": "time"})
        check(
            ignored_lines() == ["listener intent ignored (origin)"], f"{origin}: {LOGS}"
        )
    check(r.dispatched == [] and r.started == [], "a heard session ran something")
    check(any("session dropped" in x for x in LOGS), f"not dropped: {LOGS}")
    for origin in ("heard", "armed"):
        spool(r, "pause", origin, intent={"name": "pause"})
        check(ignored_lines() == ["listener intent ignored (no media word)"], f"{LOGS}")
        check(r.dispatched == [] and r.started == [], f"{origin}: bare pause ran")
    spool(r, "thanks for the music", "heard", intent={"name": "thanks"})
    check(r.dispatched == [], "thanks ran for a heard session")
    # an allowed one is dispatched
    for origin in ("heard", "armed"):
        spool(r, "pause the music", origin, intent={"name": "pause"})
        check(ignored_lines() == [], f"{origin}: {LOGS}")
        check(r.dispatched[-1][0].name == "pause", f"{origin}: not dispatched")
    # a bare "play" needs a wake session
    n = len(r.dispatched)
    spool(r, "play", "follow", intent={"name": "play_music"})
    check(ignored_lines() == ["listener intent ignored (origin)"], f"{LOGS}")
    check(len(r.dispatched) == n and r.started == ["play"], "bare play ran for follow")
    spool(r, "play", "wake", intent={"name": "play_music"})
    check(r.dispatched[-1][0].name == "play_music" and ignored_lines() == [], f"{LOGS}")
    spool(r, "play some music", "follow", intent={"name": "play_music"})
    check(r.dispatched[-1][0].name == "play_music" and ignored_lines() == [], f"{LOGS}")
    # an intent the matcher would also refuse is ignored even though the json says it
    r = new_relay()
    spool(r, "what time is it", "heard", intent={"name": "time"}, early=True)
    check(r.dispatched == [], "heard time ran")


def test_a_disagreeing_intent_runs_and_is_logged_by_name():
    r = new_relay()
    spool(r, "check the alerts", intent={"name": "time"})
    check(r.dispatched[-1][0].name == "time", "the listener's intent did not run")
    check(
        differs_lines() == ["listener intent differs (listener=time relay=none)"],
        f"{LOGS}",
    )
    check(r.started == [], "went to Hermes")
    spool(r, "pause the music", intent={"name": "next"})
    check(r.dispatched[-1][0].name == "next", "the matcher won")
    check(
        differs_lines() == ["listener intent differs (listener=next relay=pause)"],
        f"{LOGS}",
    )
    check(not matched_before_dispatch(), f"matcher decided before dispatch: {EVENTS}")
    check(
        not any("alerts" in x or "pause the music" in x for x in LOGS),
        f"transcript in the log: {LOGS}",
    )
    # a heard session: the relay side is heard_command
    spool(r, "turn the music up", "heard", intent={"name": "pause"})
    check(
        differs_lines() == ["listener intent differs (listener=pause relay=volume_up)"],
        f"{LOGS}",
    )


def test_a_test_session_only_logs_the_listeners_intent():
    r = new_relay()
    spool(r, "check the alerts", test=True, intent={"name": "time"})
    check(r.dispatched == [] and r.started == [], "a test session ran something")
    check(any("test: local time would run do_time" in x for x in LOGS), f"{LOGS}")
    # the line names the spool file it came from, last, so iris-probe can tell it apart
    check(
        any(
            re.fullmatch(r"test: local time would run do_time, not run \[\d+\]", x)
            for x in LOGS
        ),
        f"no session id on the test line: {LOGS}",
    )


def started_line(req):
    """The latency line a local reply to `req` logs."""
    del LOGS[:]
    m.LocalMark(time.monotonic() - 0.4, req).on_audio(0.1)
    lines = [x for x in LOGS if x.startswith("latency:")]
    check(len(lines) == 1, f"want one latency line: {LOGS}")
    return lines[0]


def test_early_marks_the_local_latency_line():
    r = new_relay()
    heard = int((time.time() - 1.0) * 1000)
    spool(r, "what time is it", intent={"name": "time"}, early=True, heard_ms=heard)
    req = r.dispatched[-1][1]
    check(req.early is True, "early was not read")
    line = started_line(req)
    check(
        re.fullmatch(
            r"latency: local first_audio=\d+\.\d\d path=local listen=\d+\.\d\d early=yes",
            line,
        ),
        f"format: {line!r}",
    )
    spool(r, "what time is it", intent={"name": "time"}, heard_ms=heard)
    req = r.dispatched[-1][1]
    check(req.early is False, "early without the key")
    check("early" not in started_line(req), "early=yes on a session that was not early")
    # early without an intent still counts (the listener closed early on a text it sent
    # no intent for); anything but a plain true is nothing
    spool(r, "what time is it", early=True)
    check(r.dispatched[-1][1].early is True, "early alone was dropped")
    for extra in (
        {"intent": {"name": "time"}, "early": "yes"},
        {"intent": {"name": "time"}, "early": 1},
        {"intent": {"name": "time"}, "early": None},
    ):
        spool(r, "what time is it", **extra)
        check(r.dispatched[-1][1].early is False, f"early read from {extra}")
    # only a local line carries it
    req = m.Utterance("x", at=time.time(), early=True)
    check("early" not in m.latency_tags(req, "hermes"), "early on a hermes line")
    check(
        "early" not in m.latency_tags(req._replace(route="lookup")), "early on lookup"
    )
    check(list(m.latency_tags(req, "local")) == ["path", "early"], "tag order")
    check(m.latency_tags(m.Utterance("x"), "local") == {"path": "local"}, "plain local")
    tags = m.latency_tags(req._replace(heard_ms=1), "local")
    check(list(tags) == ["path", "listen", "early"], f"early is not last: {tags}")


def test_a_json_without_the_keys_behaves_as_before():
    r = new_relay()
    for text, origin in (
        ("Iris, pause the music.", "wake"),
        ("what is the volume 40 percent", "wake"),
        ("Set volume to 40 percent", "follow"),
        ("louder", "heard"),
        ("louder music", "heard"),
        ("play", "wake"),
        ("play", "follow"),
        ("check the alerts", "wake"),
    ):
        before = len(r.dispatched)
        started = len(r.started)
        spool(r, text, origin)
        want = (
            intents.heard_command(text)
            if origin in ("heard", "armed")
            else intents.match(text, origin)
        )
        del EVENTS[:]
        if want is None:
            check(
                len(r.dispatched) == before, f"{text!r}: dispatched {r.dispatched[-1]}"
            )
            check(
                len(r.started) == started + (origin in m.WAKE_ORIGINS),
                f"{text!r} ({origin}): Hermes start differs",
            )
            continue
        got, req = r.dispatched[-1]
        check(got == want, f"{text!r}: {got} != {want}")
        check(req.intent is None and req.early is False, f"{text!r}: {req}")
    check(ignored_lines() == [] and differs_lines() == [], f"intent lines: {LOGS}")
    # and the Utterance defaults leave the line as it was
    check(started_line(m.Utterance("x")).endswith("path=local"), "plain local line")


sandbox()
test_a_valid_intent_is_dispatched_as_sent()
test_an_invalid_intent_falls_back_to_the_matcher()
test_the_relays_origin_rules_still_apply()
test_a_disagreeing_intent_runs_and_is_logged_by_name()
test_a_test_session_only_logs_the_listeners_intent()
test_early_marks_the_local_latency_line()
test_a_json_without_the_keys_behaves_as_before()
print(
    "ok: the listener's intent and early keys (dispatch, validation, origin rules, drift, latency)"
)


def test_validation_matches_what_the_patterns_produce():
    """Timer and name arguments the relay's patterns would never produce are refused, and
    the intent's text is normalised like match()'s, so a handler sees the same text."""
    for args, why in (
        ({"n": "\u00b2", "u": "minutes"}, "bad duration"),
        ({"n": "5", "u": "xyz"}, "bad duration"),
        ({"half": "no"}, "bad half"),
        ({"half": "half an hour", "n": "5"}, "bad half"),
        ({"n": "5"}, "missing duration"),
    ):
        got, reason = intents.listener_intent(
            {"name": "timer_set", "args": args}, "x", "wake"
        )
        check(got is None and reason == why, f"{args}: {reason!r}")
    for args in (
        {"n": "five", "u": "minutes"},
        {"n": "10", "u": "secs"},
        {"half": "half an hour"},
    ):
        got, reason = intents.listener_intent(
            {"name": "timer_set", "args": args}, "x", "wake"
        )
        check(got is not None, f"{args} refused: {reason}")
    long_q = {"q": "a" * (intents.Q_MAX + 1)}
    got, reason = intents.listener_intent(
        {"name": "play_named", "args": long_q}, "x", "wake"
    )
    check(got is None and reason == "bad q", f"long q: {reason!r}")
    got, _ = intents.listener_intent(
        {"name": "goodbye", "args": {}}, "Good Night.", "wake"
    )
    check(
        got.text == intents.normalize("Good Night."),
        f"text not normalised: {got.text!r}",
    )

    class LampOnly:  # the handler's only dependency for "good night"
        def run_lamp(self, *args):
            self.args = args

    lamp = LampOnly()
    check(
        m.Local.do_goodbye(lamp, got) == "Sleep well.", "goodbye on a listener intent"
    )
    check(lamp.args == ("off",), "good night switches the lamp off")


test_validation_matches_what_the_patterns_produce()
print("ok: listener intent validation follows the patterns")
