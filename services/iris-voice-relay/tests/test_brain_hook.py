"""Run: python3 -I services/iris-voice-relay/tests/test_brain_hook.py (from the repo root).

Checks the relay's hook for iris-brain (IRIS_BRAIN=1): off by default (the brain is never
loaded), a request the patterns do not take is offered to the brain after them, a skill's
reply is spoken or only posted as the skill says, an intent from a skill runs through the
relay's own handler, a one-line answer is spoken, anything the brain leaves to the agent (or
fails on) starts the run it would have started, a work result is never posted to the room or
remembered, tier 0 logs its metrics line, and the sessions that must never reach the brain
(test, heard) do not. The brain is a fake here: its own tests are in iris-brain/tests.
Everything is stubbed like test_basic_mode.py: a fake player, no speaker, no network.
"""

import collections
import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile
import threading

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
Result = collections.namedtuple(
    "Result", "text speak work focus intent", defaults=("", True, False, None, None)
)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


class FakeRoute:
    """What iris_brain.route returns: a metrics line, a kind and a result."""

    def __init__(self, kind, result=None, tier=1, skill="fake"):
        self.kind, self.result = kind, result
        self.line = f"brain: tier={tier} skill={skill} ms=1 model=fake"


class FakeBrain:
    """The iris_brain package as the relay uses it: Context and route."""

    def __init__(self, outcome=None, boom=False):
        self.outcome, self.boom, self.calls, self.contexts = outcome, boom, [], []

    def Context(self, *args, **kwargs):  # the package's own name for it
        self.contexts.append((args, kwargs))
        return ("ctx", args, kwargs)

    def default_router(self, intents):
        return ("router", intents)

    def route(self, text, origin, focus, history, **kwargs):
        self.calls.append((text, origin, focus, list(history), kwargs))
        if self.boom:
            raise RuntimeError("brain bug")
        return self.outcome


class FakeRunner:
    """A fake `playerctl` that records every command."""

    def __init__(self):
        self.cmds = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(cmd)
        if cmd[0] != "playerctl":
            raise FileNotFoundError(cmd[0])
        return subprocess.CompletedProcess(cmd, 0, "Playing\tSong\tArtist", "")

    def pressed(self, verb):
        return any(c[-1] == verb for c in self.cmds)


def sandbox():
    os.environ["IRIS_FAST"] = "0"
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-brain-hook-test-"))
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
    os.environ["SOLOIST_DEVICE_ID_FILE"] = str(tmp / "device_id")
    return tmp


def new_relay():
    """A relay with a fake player, threads that run at once and a recording start_run."""
    r = m.Relay()
    r.local.runner = FakeRunner()
    r.threads = []
    r.local.spawn = lambda fn: (
        r.threads.append(threading.Thread(target=fn)),
        r.threads[-1].start(),
    )
    r.started = []
    r.start_run = lambda req, session=None, test=False, **kw: r.started.append(
        (req.text, req.origin, test)
    )
    return r


COUNTER = [0]


def hear(r, text, origin="wake", test=False):
    COUNTER[0] += 1
    wav, note = m.NOTES / f"{COUNTER[0]}.wav", m.NOTES / f"{COUNTER[0]}.json"
    wav.write_bytes(b"RIFF")
    note.write_text("{}")
    r.on_session(text, wav, test=test, origin=origin, note=note)
    for t in r.threads:
        t.join(5)


def posts(r):
    return [r.voice._posts.get_nowait() for _ in range(r.voice._posts.qsize())]


def spoken(r):
    return [item[1] for item in r.voice._q]


def use(brain, enabled=True):
    """Install `brain` as what load_brain finds; IRIS_BRAIN on or off."""
    m.load_brain = lambda: brain
    if enabled:
        os.environ["IRIS_BRAIN"] = "1"
    else:
        os.environ.pop("IRIS_BRAIN", None)


def setup(brain, enabled=True):
    sandbox()
    LOGS.clear()
    use(brain, enabled)
    return new_relay()


def fail_if_loaded():
    raise SystemExit("FAIL the brain was loaded while IRIS_BRAIN is off")


def test_the_intents_the_skills_make_are_ones_the_relay_accepts():
    """The contract between the two: every intent a relay-owned skill can return passes the
    relay's own check (iris_intents.listener_intent) for a wake and a follow session. Loads
    the real brain, from the folder next to this service's."""
    root = pathlib.Path(__file__).resolve().parent.parent.parent / "iris-brain"
    spec = importlib.util.spec_from_file_location(
        "iris_brain_contract",
        root / "__init__.py",
        submodule_search_locations=[str(root)],
    )
    real = importlib.util.module_from_spec(spec)
    sys.modules["iris_brain_contract"] = real
    spec.loader.exec_module(real)
    skills = real.skills.load()
    ctx = real.Context(
        now=lambda: __import__("datetime").datetime(2026, 11, 26, 21, 40)
    )
    asked = [
        ("music", {"action": a})
        for a in (
            "pause",
            "resume",
            "next",
            "previous",
            "now_playing",
            "volume_up",
            "volume_down",
            "mute",
            "unmute",
            "play",
        )
    ] + [
        ("music", {"action": "set_volume", "level": 0}),
        ("music", {"action": "set_volume", "level": 100}),
        ("music", {"action": "play", "track": "Yesterday", "artist": "The Beatles"}),
        ("music", {"action": "play", "artist": "Queen"}),
        ("timer", {"action": "set", "seconds": 45}),
        ("timer", {"action": "set", "minutes": 10, "what": "call mom"}),
        ("timer", {"action": "set", "hours": 2}),
        ("timer", {"action": "set", "minutes": 999}),
        ("timer", {"action": "alarm", "at": "07:30"}),
        ("timer", {"action": "alarm", "at": "22:00"}),
        ("timer", {"action": "cancel"}),
        ("timer", {"action": "left"}),
    ]
    for name, args in asked:
        result = skills[name].run(args, ctx)
        for origin in ("wake", "follow"):
            intent, why = m.iris_intents.listener_intent(
                result.intent, "some words", origin
            )
            check(intent is not None, f"{name} {args}: the relay refuses it ({why})")
            check(
                hasattr(m.Local, "do_" + intent.handler),
                f"{name} {args}: no handler do_{intent.handler}",
            )


def test_off_by_default_never_loads_the_brain():
    sandbox()
    os.environ.pop("IRIS_BRAIN", None)
    m.load_brain = fail_if_loaded
    r = new_relay()
    hear(r, "dim the lamp to ten percent")
    check(r.started == [("dim the lamp to ten percent", "wake", False)], f"{r.started}")
    check(not any("brain:" in x for x in LOGS), f"a brain line with it off: {LOGS}")
    os.environ["IRIS_BRAIN"] = "0"
    hear(r, "dim the lamp to ten percent")
    check(len(r.started) == 2, "IRIS_BRAIN=0 did not leave the path alone")


def test_brain_not_installed_leaves_the_path_alone():
    r = setup(None)
    hear(r, "dim the lamp")
    check(r.started == [("dim the lamp", "wake", False)], f"{r.started}")


def test_a_request_the_patterns_do_not_take_is_offered_with_context_and_history():
    brain = FakeBrain(FakeRoute("agent", tier=2, skill="-"))
    r = setup(brain)
    r.add_exchange("hello", "Hi.")
    hear(r, "dim the lamp")
    check(len(brain.calls) == 1, f"calls {brain.calls}")
    text, origin, _focus, history, kw = brain.calls[0]
    check(text == "dim the lamp" and origin == "wake", f"{text!r} {origin!r}")
    check("intents" not in kw, "tier 0 ran twice: the relay already ran the patterns")
    check(
        kw["router"] == ("router", m.iris_intents),
        "the router is not built with the relay's own matcher",
    )
    check([h["content"] for h in history] == ["hello", "Hi."], f"history {history}")
    check(
        brain.contexts and brain.contexts[0][1]["weather"] is m.iris_weather,
        "no weather",
    )
    check(
        brain.contexts[0][1]["runner"] is r.local.runner,
        "the relay's runner not passed",
    )
    check("brain: tier=2 skill=- ms=1 model=fake" in LOGS, f"no metrics line: {LOGS}")


def test_agent_outcome_starts_the_run_as_before():
    r = setup(FakeBrain(FakeRoute("agent", tier=2)))
    hear(r, "why is the sky blue", "follow")
    check(r.started == [("why is the sky blue", "follow", False)], f"{r.started}")
    check(spoken(r) == [] and posts(r) == [], "an agent outcome spoke or posted")
    check(r.history == [], "an agent outcome was remembered as a local exchange")


def test_a_failing_brain_starts_the_run():
    r = setup(FakeBrain(boom=True))
    hear(r, "dim the lamp")
    check(r.started == [("dim the lamp", "wake", False)], f"{r.started}")
    check("brain error: RuntimeError" in LOGS, f"{LOGS}")
    r = setup(FakeBrain(FakeRoute("skill", Result("ok", intent={"name": "x"}))))
    hear(r, "dim the lamp")  # a malformed intent: refused, then the agent
    check(r.started == [("dim the lamp", "wake", False)], f"{r.started}")
    check(any("brain intent refused" in x for x in LOGS), f"{LOGS}")


def test_a_spoken_skill_reply_is_said_posted_and_remembered():
    r = setup(FakeBrain(FakeRoute("skill", Result("The lamp is on, warm."))))
    hear(r, "how is the lamp")
    check(r.started == [], f"a skill reply also started a run: {r.started}")
    check(spoken(r) == ["The lamp is on, warm."], f"{spoken(r)}")
    got = [p[0] for p in posts(r)]
    check(got == ["You: how is the lamp", "Iris: The lamp is on, warm."], f"{got}")
    check(
        [h["content"] for h in r.recent_history()]
        == ["how is the lamp", "The lamp is on, warm."],
        f"{r.history}",
    )


def test_a_quiet_skill_reply_is_posted_not_said():
    r = setup(FakeBrain(FakeRoute("skill", Result("Lamp: off.", speak=False))))
    hear(r, "lights out")
    check(spoken(r) == [], f"a quiet reply was said: {spoken(r)}")
    check(
        "Iris: Lamp: off." in [p[0] for p in posts(r)], "a quiet reply was not posted"
    )
    check(len(r.history) == 1, "a quiet reply was not remembered")


def test_an_answer_is_spoken():
    r = setup(FakeBrain(FakeRoute("answer", Result("Good to hear from you."))))
    hear(r, "good morning iris how are you")
    check(spoken(r) == ["Good to hear from you."], f"{spoken(r)}")
    check(r.started == [], "an answer started a run")


def test_an_intent_runs_through_the_relays_own_handler():
    intent = {"name": "pause", "args": {}}
    brain = FakeBrain(FakeRoute("skill", Result("", focus="music", intent=intent)))
    r = setup(brain)
    hear(r, "could you hold the music for a bit")
    check(r.local.runner.pressed("pause"), f"pause not run: {r.local.runner.cmds}")
    check(r.started == [], "an intent also started a run")
    check(
        "Iris: Paused." in [p[0] for p in posts(r)],
        "the handler's reply was not posted",
    )
    check(spoken(r) == [], "the music command was spoken: it is quiet by design")


def test_an_intent_the_relay_refuses_goes_to_the_agent():
    for bad in (
        {"name": "set_volume", "args": {"n": "150"}},
        {"name": "no_such_intent", "args": {}},
        {"name": "timer_set", "args": {"n": "5", "u": "parsecs"}},
    ):
        r = setup(FakeBrain(FakeRoute("skill", Result("", intent=bad))))
        hear(r, "do the thing")
        check(r.local.runner.cmds == [], f"{bad}: touched the player")
        check(r.started == [("do the thing", "wake", False)], f"{bad}: {r.started}")


def test_a_timer_intent_sets_a_timer():
    intent = {"name": "timer_set", "args": {"n": "90", "u": "seconds"}}
    r = setup(FakeBrain(FakeRoute("skill", Result("", focus="timer", intent=intent))))
    r.timers.timer = lambda seconds, fn, args=(): type(
        "T", (), {"daemon": False, "start": lambda s: None, "cancel": lambda s: None}
    )()
    hear(r, "give me a minute and a half")
    check(len(r.timers.items) == 1, f"no timer: {r.timers.items}")
    check(r.timers.items[0]["seconds"] == 90, f"{r.timers.items}")
    check(spoken(r) == ["Timer set for 1 minute 30 seconds."], f"{spoken(r)}")


def test_a_work_result_is_never_posted_or_remembered():
    # spoken: the user hears it, nothing reaches the room or the history
    r = setup(
        FakeBrain(FakeRoute("skill", Result("Skill scanner: running.", work=True)))
    )
    hear(r, "where are we on skills patrol")
    check(spoken(r) == ["Skill scanner: running."], f"{spoken(r)}")
    check(posts(r) == [], f"work content posted: {posts(r)}")
    check(r.history == [] and r.unseen == [], f"work content remembered: {r.history}")
    check(r.started == [], "a work result started a run")
    # quiet and work: nothing at all, and the request is released
    r = setup(
        FakeBrain(FakeRoute("skill", Result("Work: done.", speak=False, work=True)))
    )
    hear(r, "where are we on skills patrol")
    check(spoken(r) == [] and posts(r) == [], "a quiet work result spoke or posted")
    check(r.history == [], "a quiet work result was remembered")


def test_a_skill_focus_is_noted_where_the_relay_has_a_focus():
    noted = []
    r = setup(
        FakeBrain(FakeRoute("skill", Result("Lamp: on.", speak=False, focus="lamp")))
    )
    r.focus = type(
        "F",
        (),
        {
            "note": lambda s, subject, step=None: noted.append(subject),
            "active": lambda s: ("music", 0.0),
        },
    )()
    brain = m.load_brain()
    hear(r, "lights on")
    check(noted == ["lamp"], f"{noted}")
    check(brain.calls[0][2] == "music", f"the focus was not passed: {brain.calls}")


def test_tier_zero_logs_its_line_and_never_asks_the_brain():
    brain = FakeBrain(FakeRoute("agent", tier=2))
    r = setup(brain)
    hear(r, "what time is it")
    check(brain.calls == [], "a pattern match went to the brain")
    check(
        any(
            x.startswith("brain: tier=0 skill=time ms=") and x.endswith("model=-")
            for x in LOGS
        ),
        f"no tier 0 line: {LOGS}",
    )
    r = setup(brain, enabled=False)
    hear(r, "what time is it")
    check(
        not any(x.startswith("brain:") for x in LOGS),
        "a tier 0 line with the brain off",
    )


def test_test_and_heard_sessions_never_reach_the_brain():
    brain = FakeBrain(FakeRoute("skill", Result("nope")))
    r = setup(brain)
    hear(r, "dim the lamp", test=True)
    check(brain.calls == [], "a test session reached the brain")
    check(r.started == [("dim the lamp", "wake", True)], f"{r.started}")
    for origin in ("heard", "armed"):
        hear(r, "dim the lamp", origin=origin)
    check(brain.calls == [], "a no-wake session reached the brain")
    check(spoken(r) == [] and posts(r) == [], "a no-wake session was answered")


test_off_by_default_never_loads_the_brain()
test_brain_not_installed_leaves_the_path_alone()
test_a_request_the_patterns_do_not_take_is_offered_with_context_and_history()
test_agent_outcome_starts_the_run_as_before()
test_a_failing_brain_starts_the_run()
test_a_spoken_skill_reply_is_said_posted_and_remembered()
test_a_quiet_skill_reply_is_posted_not_said()
test_an_answer_is_spoken()
test_an_intent_runs_through_the_relays_own_handler()
test_an_intent_the_relay_refuses_goes_to_the_agent()
test_a_timer_intent_sets_a_timer()
test_a_work_result_is_never_posted_or_remembered()
test_a_skill_focus_is_noted_where_the_relay_has_a_focus()
test_tier_zero_logs_its_line_and_never_asks_the_brain()
test_test_and_heard_sessions_never_reach_the_brain()
test_the_intents_the_skills_make_are_ones_the_relay_accepts()
print("ok: brain hook (off by default, skills, intents, answers, agent, work, metrics)")
