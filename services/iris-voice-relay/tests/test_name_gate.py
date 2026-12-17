"""The relay's half of the wake rule: where her name stood decides who the voiceprint judges.
Run: python3 -I services/iris-voice-relay/tests/test_name_gate.py (from the repo root).

The listener's spool json carries "name_at" ("alone", "first" or "last") for a wake by her
name. The relay reads it: a name that stands first or last is judged against his voice in any
room, busy or quiet, except a first-position name whose command is a local one (skip, pause,
lamp, timers), which anyone may run and which stays fast; a name that stands alone is never
judged for its position; a session with no key (an older listener, a sound-alike, "Friday")
is judged as before; IRIS_VOICEPRINT_NAME=0 turns only this rule off; no answer from the
scorer lets a session through. Everything is stubbed: the scorer is a function, the local
handlers and the Hermes start are recorders, and the only files are in a temporary directory.
"""

import atexit
import importlib.util
import json
import os
import pathlib
import shutil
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
intents = m.iris_intents
LOGS = []
m.log = LOGS.append
MATCHED = []  # the origin of every call of the relay's own matcher
REAL_MATCH = intents.match


def spy_match(*args, **kwargs):
    MATCHED.append(args[1])
    return REAL_MATCH(*args, **kwargs)


intents.match = spy_match


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


# ---- the rule, as a table --------------------------------------------------------------

# (name_at, a local command?, room) -> is the session judged by the voiceprint? Written
# out, not computed, so the table is the rule. "" is a json with no name_at.
JUDGED = [
    ("", False, "quiet", False),
    ("", True, "quiet", False),
    ("alone", False, "quiet", False),
    ("alone", True, "quiet", False),
    ("first", False, "quiet", True),
    ("first", True, "quiet", False),  # a local command stays fast
    ("last", False, "quiet", True),
    ("last", True, "quiet", True),  # only the first position is exempt
    # a busy room judges every wake, as before
    ("", False, "busy", True),
    ("", True, "busy", True),
    ("alone", False, "busy", True),
    ("alone", True, "busy", True),
    ("first", False, "busy", True),
    ("first", True, "busy", True),
    ("last", False, "busy", True),
    ("last", True, "busy", True),
]
HIS, OTHERS = (
    0.5,
    -0.05,
)  # his short commands scored about 0.5, other voices about -0.05


def wake(name_at, room):
    return m.Utterance(
        "play the song",
        "wake",
        pathlib.Path("/nonexistent.wav"),
        None,
        time.time(),
        busy=3 if room == "busy" else 0,
        name_at=name_at,
    )


def judge(name_at, local, room, score, scorer_up=True):
    """(dropped, times scored, times the local check ran) for one row."""
    asked, looked = [], []

    def scorer(wav):
        asked.append(wav)
        return score if scorer_up else None

    gate = m.VoiceprintGate(scorer)
    dropped = gate.rejects(wake(name_at, room), local=lambda: looked.append(1) or local)
    return dropped, len(asked), len(looked)


def test_the_table():
    for name_at, local, room, judged in JUDGED:
        row = f"name_at={name_at!r} local={local} {room}"
        dropped, asked, looked = judge(name_at, local, room, OTHERS)
        check(asked == (1 if judged else 0), f"{row}: scored {asked} times")
        check(dropped == judged, f"{row}: other voice dropped={dropped}")
        dropped, asked, _ = judge(name_at, local, room, HIS)
        check(not dropped, f"{row}: his own voice was dropped")
        check(asked == (1 if judged else 0), f"{row}: his voice scored {asked} times")
        dropped, asked, _ = judge(name_at, local, room, OTHERS, scorer_up=False)
        check(not dropped, f"{row}: no answer from the scorer dropped the session")
        # the local check is only asked when the first position and a quiet room make it
        # matter: it is the one place the relay matches the command, so never for nothing
        needed = name_at == "first" and room == "quiet"
        _, _, looked = judge(name_at, local, room, OTHERS)
        check(looked == (1 if needed else 0), f"{row}: local check ran {looked} times")


def test_a_drop_for_the_name_does_not_hold_the_room():
    """A mention of her name by another voice in a quiet room is no evidence of a TV: the
    ten minute hold of a busy room is not started, so his next wake is not judged."""
    now, asked = [100.0], []

    def scorer(wav):
        asked.append(wav)
        return OTHERS

    gate = m.VoiceprintGate(scorer, clock=lambda: now[0])
    check(gate.rejects(wake("last", "quiet")), "the name drop did not drop")
    check(gate.busy_until == 0.0, "a name drop started the busy hold")
    check(gate.rejects(wake("first", "quiet"), local=lambda: False), "first")
    check(gate.busy_until == 0.0, "a name drop started the busy hold")
    asked.clear()
    check(not gate.rejects(wake("", "quiet")), "a later wake with no key was dropped")
    check(not gate.rejects(wake("alone", "quiet")), "a later bare wake was dropped")
    check(asked == [], f"the room counted as busy after a name drop: {asked}")
    # a busy room's drop still holds, a name judgement inside the hold is a busy one
    check(gate.rejects(wake("", "busy")), "a busy wake went through")
    check(gate.busy_until == 100.0 + 600, "a busy drop did not hold")


def follow():
    return m.Utterance(
        "thank you", "follow", pathlib.Path("/nonexistent.wav"), None, time.time()
    )


def test_a_follow_after_a_drop_is_judged():
    """The listener keeps its follow window open after a wake the relay dropped, and the
    voice that was dropped keeps talking into it, for as long as a follow session can grow:
    after a drop every follow-up is judged, in a quiet room too, however late it arrives,
    until a wake or follow session gets through. His own follow-up passes and ends it."""
    now, score, asked = [100.0], [OTHERS], []

    def scorer(wav):
        asked.append(wav)
        return score[0]

    gate = m.VoiceprintGate(scorer, clock=lambda: now[0])
    check(not gate.rejects(follow()), "a follow-up with no drop before it was dropped")
    check(asked == [], "a follow-up in a quiet room with no drop was judged")
    check(
        gate.rejects(wake("first", "quiet"), local=lambda: False),
        "the wake went through",
    )
    now[0] += 40  # a 30 s follow session that arrives after the window of a timer
    del LOGS[:]
    check(gate.rejects(follow()), "a long follow-up after a drop went through")
    check(LOGS[-1].endswith("reason=after-drop"), f"{LOGS}")
    check(gate.busy_until == 0.0, "an after-drop drop started the busy hold")
    now[0] += 40
    score[0] = HIS
    check(not gate.rejects(follow()), "his own follow-up after a drop was dropped")
    check(len(asked) == 3, f"the follow-up was not judged: {len(asked)}")
    score[0] = OTHERS
    check(not gate.rejects(follow()), "a follow-up after his passed one was judged")
    check(len(asked) == 3, "a follow-up after his passed one was scored")
    # a wake that gets through unjudged ends it too
    check(gate.rejects(wake("last", "quiet")), "the name-last wake went through")
    check(not gate.rejects(wake("alone", "quiet")), "a bare wake was dropped")
    check(not gate.rejects(follow()), "a follow-up after a passed wake was dropped")


def test_a_busy_room_is_named_before_a_drop():
    """In a busy room a follow-up after a drop is judged for "busy", which renews the hold,
    not for "after-drop", which does not."""
    now = [100.0]
    gate = m.VoiceprintGate(lambda wav: OTHERS, clock=lambda: now[0])
    check(gate.rejects(wake("", "busy")), "the busy wake went through")
    now[0] += 30
    del LOGS[:]
    check(gate.rejects(follow()), "the follow-up in the busy room went through")
    check(LOGS[-1].endswith("reason=busy"), f"{LOGS}")
    check(
        gate.busy_until == 130.0 + 600, "the busy follow-up drop did not renew the hold"
    )


def test_the_log_line_says_why():
    """The line keeps its fields and ends with the reason; no transcript, no path."""
    cases = [
        (wake("first", "quiet"), "name-first"),
        (wake("last", "quiet"), "name-last"),
        (wake("", "busy"), "busy"),
        (wake("first", "busy"), "busy"),  # the older reason wins when two apply
        (m.Utterance("x", "wake", None, None, 0.0, weak=True), "weak"),
    ]
    for req, reason in cases:
        for score, verdict in ((OTHERS, "dropped, not his voice"), (HIS, "his voice")):
            del LOGS[:]
            gate = m.VoiceprintGate(lambda wav, s=score: s)
            gate.rejects(req, local=lambda: False)
            want = f"voiceprint: wake score {score:.2f} busy room: {verdict} reason={reason}"
            check(LOGS == [want], f"{reason}: {LOGS}")


def test_the_switch_turns_only_the_name_rule_off():
    os.environ["IRIS_VOICEPRINT_NAME"] = "0"
    try:
        for name_at in ("first", "last"):
            dropped, asked, _ = judge(name_at, False, "quiet", OTHERS)
            check(not dropped and asked == 0, f"{name_at} judged with the rule off")
        dropped, asked, _ = judge("last", False, "busy", OTHERS)
        check(dropped and asked == 1, "the busy rule went off with the switch")
        asked = []
        gate = m.VoiceprintGate(lambda wav: asked.append(wav) or OTHERS)
        weak = m.Utterance("x", "wake", None, None, 0.0, weak=True)
        check(gate.rejects(weak) and len(asked) == 1, "the weak rule went off too")
    finally:
        del os.environ["IRIS_VOICEPRINT_NAME"]
    for value in (
        "1",
        "",
        "yes",
    ):  # anything but "0" leaves it on, like the other switches
        os.environ["IRIS_VOICEPRINT_NAME"] = value
        try:
            dropped, _, _ = judge("last", False, "quiet", OTHERS)
            check(dropped, f"IRIS_VOICEPRINT_NAME={value!r} turned the rule off")
        finally:
            del os.environ["IRIS_VOICEPRINT_NAME"]


def test_only_a_wake_session_is_judged_for_the_name():
    for origin in ("follow", "armed", "heard"):
        req = wake("last", "quiet")._replace(origin=origin)
        asked = []

        def scorer(wav, asked=asked):
            asked.append(wav)
            return OTHERS

        gate = m.VoiceprintGate(scorer)
        check(not gate.rejects(req) and asked == [], f"{origin} was judged for a name")


def test_the_spool_key_is_read():
    keys = m.listened_keys
    for value in ("alone", "first", "last"):
        check(keys({"name_at": value}).name_at == value, f"{value} not read")
    for value in (None, "mid", "First", "", 3, True, ["first"]):
        check(
            keys({"name_at": value}).name_at == "", f"{value!r} was taken as a position"
        )
    check(keys({}).name_at == "", "an absent key is not unknown")
    check(m.Listened().name_at == "", "the default is not unknown")


# ---- through the relay: the local command, the drop, the log ---------------------------

TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-name-gate-test-"))
atexit.register(shutil.rmtree, TMP, True)
COUNTER = [0]


def sandbox():
    os.environ["IRIS_FAST"] = "0"
    m.SPOOL, m.NOTES = TMP / "spool", TMP / "notes"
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
    os.environ["IRIS_BG_DIR"] = str(TMP / "background")


def new_relay(score):
    """A relay whose voiceprint scorer is `score` (a function of the recording, recording
    what it was asked in r.scored) and whose local dispatch and Hermes start are recorders."""
    r = m.Relay()
    r.scored, r.dispatched, r.started = [], [], []

    def scorer(wav):
        r.scored.append(wav)
        return score

    r.voiceprint = m.VoiceprintGate(scorer)
    r.local.dispatch = lambda intent, req, started: r.dispatched.append(intent.name)
    r.local.dispatch_several = lambda parts, req, started: r.dispatched.append(
        [i.name for _, i in parts]
    )
    r.start_run = lambda req, session=None, test=False, fast=True, **kw: (
        r.started.append(req.text)
    )
    return r


def spool(r, text, name_at=None, origin="wake", **extra):
    """A session json in the spool, as the listener writes it, taken by the relay."""
    COUNTER[0] += 1
    name = f"{COUNTER[0]}"
    data = {"text": text, "audio": f"{name}.wav", "origin": origin, **extra}
    if name_at is not None:
        data["name_at"] = name_at
    job = m.SPOOL / f"{name}.json"
    job.write_text(json.dumps(data))
    (m.SPOOL / f"{name}.wav").write_bytes(b"RIFF")
    del LOGS[:], MATCHED[:]
    r.take_job(job)


def drop_lines():
    return [x for x in LOGS if "dropped, not his voice" in x]


def test_a_first_position_local_command_is_not_judged():
    r = new_relay(OTHERS)
    # matched by the relay's own matcher, once: the gate and the dispatch share the answer
    # (the yes/no check looks at a text as a "heard" command, which decides nothing)
    spool(r, "skip the song", "first")
    check(r.scored == [], f"a local command was scored: {r.scored}")
    check(r.dispatched == ["next"] and r.started == [], f"{r.dispatched} {r.started}")
    check(MATCHED.count("wake") == 1, f"the matcher ran for the request {MATCHED}")
    # the listener's own intent counts when the relay agrees with it
    spool(r, "pause the music", "first", intent={"name": "pause", "args": {}})
    check(r.scored == [] and r.dispatched[-1] == "pause", f"{r.scored} {r.dispatched}")
    # a request said as several commands is local too
    spool(r, "pause the music and skip the song", "first")
    check(r.scored == [], f"a compound command was scored: {r.scored}")
    check(r.dispatched[-1] == ["pause", "next"], f"{r.dispatched}")
    # an intent the relay refuses leaves the matcher to decide: not a local command
    spool(r, "check the alerts", "first", intent={"name": "bogus"})
    check(len(r.scored) == 1 and r.started == [], f"{r.scored} {r.started}")


def test_a_first_position_request_for_hermes_is_judged():
    r = new_relay(OTHERS)
    spool(r, "what is the capital of france", "first")
    check(len(r.scored) == 1, f"scored {len(r.scored)} times")
    check(r.dispatched == [] and r.started == [], "a dropped session ran something")
    check(not m.PENDING.exists(), "the pending claim was kept")
    want = "voiceprint: wake score -0.05 busy room: dropped, not his voice reason=name-first"
    check(drop_lines() == [want], f"{LOGS}")
    check(not any("capital" in x for x in LOGS), f"transcript in the log: {LOGS}")
    r = new_relay(HIS)
    spool(r, "what is the capital of france", "first")
    check(r.started == ["what is the capital of france"], f"{r.started}")
    check(drop_lines() == [], f"{LOGS}")


def test_a_last_position_name_is_judged_even_for_a_local_command():
    r = new_relay(OTHERS)
    spool(r, "skip the song", "last")
    check(len(r.scored) == 1, f"scored {len(r.scored)} times")
    check(r.dispatched == [] and r.started == [], "a dropped session ran something")
    check(drop_lines()[0].endswith("reason=name-last"), f"{LOGS}")
    r = new_relay(HIS)
    spool(r, "skip the song", "last")
    check(r.dispatched == ["next"], f"{r.dispatched}")


def test_a_name_alone_or_no_key_is_not_judged_for_its_position():
    for name_at in ("alone", None):
        r = new_relay(OTHERS)
        spool(r, "what is the capital of france", name_at)
        check(r.scored == [], f"name_at={name_at}: scored")
        check(r.started == ["what is the capital of france"], f"{name_at}: {r.started}")
    # the busy room still judges it, as today
    r = new_relay(OTHERS)
    spool(r, "what is the capital of france", "alone", wake="name", busy=4)
    check(len(r.scored) == 1 and r.started == [], f"{r.scored} {r.started}")
    check(drop_lines()[0].endswith("reason=busy"), f"{LOGS}")


def test_no_answer_from_the_scorer_lets_a_session_through():
    r = new_relay(None)
    spool(r, "what is the capital of france", "last")
    check(len(r.scored) == 1, "the scorer was not asked")
    check(r.started == ["what is the capital of france"], f"{r.started}")
    check(drop_lines() == [], f"{LOGS}")
    # the real scorer function: "off" (as in every test) gives no answer
    gate = m.VoiceprintGate()
    check(not gate.rejects(wake("last", "quiet")), "the real scorer dropped a session")


def test_a_name_drop_leaves_the_room_quiet():
    r = new_relay(OTHERS)
    spool(r, "what is the capital of france", "first")
    check(len(drop_lines()) == 1, f"{LOGS}")
    spool(r, "what is the capital of france", "alone")
    check(len(r.scored) == 1 and r.started != [], "the next wake was judged")


def test_a_dropped_wake_leaves_no_follow_up_through_the_relay():
    """A TV wake by name, dropped, then its "Thank you." as a follow-up: nothing runs, the
    local thanks included, and no session line is written for presence to read."""
    r = new_relay(OTHERS)
    spool(r, "what is the capital of france", "first")
    spool(r, "Thank you.", origin="follow")
    check(len(r.scored) == 2, f"the follow-up was not judged: {r.scored}")
    check(r.dispatched == [] and r.started == [], f"{r.dispatched} {r.started}")
    check(not any(line.startswith("session (") for line in LOGS), f"{LOGS}")


def test_the_switch_works_through_the_relay():
    os.environ["IRIS_VOICEPRINT_NAME"] = "0"
    try:
        r = new_relay(OTHERS)
        spool(r, "what is the capital of france", "last")
        check(r.scored == [] and len(r.started) == 1, f"{r.scored} {r.started}")
    finally:
        del os.environ["IRIS_VOICEPRINT_NAME"]


sandbox()
test_the_table()
test_a_drop_for_the_name_does_not_hold_the_room()
test_the_log_line_says_why()
test_the_switch_turns_only_the_name_rule_off()
test_only_a_wake_session_is_judged_for_the_name()
test_the_spool_key_is_read()
test_a_first_position_local_command_is_not_judged()
test_a_first_position_request_for_hermes_is_judged()
test_a_last_position_name_is_judged_even_for_a_local_command()
test_a_name_alone_or_no_key_is_not_judged_for_its_position()
test_no_answer_from_the_scorer_lets_a_session_through()
test_a_name_drop_leaves_the_room_quiet()
test_a_follow_after_a_drop_is_judged()
test_a_busy_room_is_named_before_a_drop()
test_a_dropped_wake_leaves_no_follow_up_through_the_relay()
test_the_switch_works_through_the_relay()
print("ok")
