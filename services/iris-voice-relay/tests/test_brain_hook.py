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
    "Result",
    "text speak work focus intent confirm",
    defaults=("", True, False, None, None, None),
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

    def default_router(self, **kwargs):
        return ("router", kwargs)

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


ROOT = pathlib.Path(__file__).resolve().parent.parent.parent / "iris-brain"
COUNTER = [0]


def hear(r, text, origin="wake", test=False, listened=None):
    COUNTER[0] += 1
    wav, note = m.NOTES / f"{COUNTER[0]}.wav", m.NOTES / f"{COUNTER[0]}.json"
    wav.write_bytes(b"RIFF")
    note.write_text("{}")
    r.on_session(text, wav, test=test, origin=origin, note=note, listened=listened)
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
    hear(r, "book a table for two")
    check(r.started == [("book a table for two", "wake", False)], f"{r.started}")


def test_a_request_the_patterns_do_not_take_is_offered_with_context_and_history():
    brain = FakeBrain(FakeRoute("agent", tier=2, skill="-"))
    r = setup(brain)
    r.add_exchange("hello", "Hi.")
    hear(r, "book a table for two")
    check(len(brain.calls) == 1, f"calls {brain.calls}")
    text, origin, _focus, history, kw = brain.calls[0]
    check(text == "book a table for two" and origin == "wake", f"{text!r} {origin!r}")
    check("intents" not in kw, "tier 0 ran twice: the relay already ran the patterns")
    check(kw["router"][0] == "router", "no router passed")
    check(
        kw["router"][1]["local_ready"] == r.brain_local_ready,
        "the router is not told when the local model is loaded",
    )
    check("weak" not in kw and "busy" not in kw, f"{kw}")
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
    hear(r, "book a table for two")
    check(r.started == [("book a table for two", "wake", False)], f"{r.started}")
    check("brain error: RuntimeError" in LOGS, f"{LOGS}")
    r = setup(FakeBrain(FakeRoute("skill", Result("ok", intent={"name": "x"}))))
    hear(r, "book a table for two")  # a malformed intent: refused, then the agent
    check(r.started == [("book a table for two", "wake", False)], f"{r.started}")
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


def test_the_brain_never_sees_a_work_exchange():
    """C6a: the history handed to route leaves work exchanges out (a hosted router must
    not see them); Hermes's own history keeps them."""
    brain = FakeBrain(FakeRoute("agent", tier=2))
    r = setup(brain)
    r.add_exchange("how is the skills patrol", "Work: scanner running.", work=True)
    r.add_exchange("hello", "Hi.")
    hear(r, "book a table for two")
    seen = [h["content"] for h in brain.calls[0][3]]
    check(seen == ["hello", "Hi."], f"the brain saw {seen}")
    kept = [h["content"] for h in r.recent_history()]
    check("Work: scanner running." in kept, f"Hermes lost the work exchange: {kept}")


def test_a_weak_wake_in_a_busy_room_never_reaches_the_brain():
    """C4: TV speech after a weak wake must never fire a skill: the request goes down the
    path it always took (the fast tier or Hermes, told it may be [IGNORE]d)."""
    brain = FakeBrain(
        FakeRoute("skill", Result("Lamp: on.", speak=False, focus="lamp"))
    )
    r = setup(brain)
    busy = m.Listened(weak=True, busy=m.busy_wake_min())
    hear(r, "make the lamp look like a sunset", listened=busy)
    check(
        brain.calls == [],
        f"a weak wake in a busy room reached the brain: {brain.calls}",
    )
    check(
        r.started == [("make the lamp look like a sunset", "wake", False)],
        f"{r.started}",
    )
    check(spoken(r) == [] and posts(r) == [], "a skill answered a weak busy wake")
    # a weak wake in a quiet room is offered, and told so
    hear(r, "make the lamp look like a sunset", listened=m.Listened(weak=True, busy=0))
    check(len(brain.calls) == 1, "a weak wake in a quiet room was not offered")
    check(brain.contexts[-1][1]["weak"] is True, f"weak not passed: {brain.contexts}")
    hear(
        r, "and what about tomorrow then", origin="follow", listened=m.Listened(busy=3)
    )
    check(brain.calls[-1][1] == "follow", "the origin was not passed")
    check(brain.contexts[-1][1]["busy"] == 3, f"busy not passed: {brain.contexts}")


def test_an_ignore_outcome_drops_the_request_without_a_word():
    brain = FakeBrain(FakeRoute("ignore", tier=1, skill="-"))
    r = setup(brain)
    hear(r, "and then she said no", "follow")
    check(r.started == [], f"an ignored request started a run: {r.started}")
    check(spoken(r) == [] and posts(r) == [], "an ignored request spoke or posted")
    check(r.history == [], "an ignored request was remembered")
    check(not any(p.exists() for p in m.NOTES.glob("*.wav")), "the recording was kept")


def test_a_skill_that_confirms_asks_first_and_acts_only_on_a_yes():
    """C5: a skill's Result.confirm goes through the relay's own yes/no flow: the question
    is spoken, the mic is armed, nothing is done until a spoken yes."""
    done = []

    def do():
        done.append(1)
        return Result("Added Dentist on Friday at 5.")

    ask = Result(
        "Add Dentist Friday at 5 PM for 60 minutes. Yes or no?",
        confirm=(do, "Okay, I did not add it."),
    )
    r = setup(FakeBrain(FakeRoute("skill", ask)))
    hear(r, "add dentist friday at five")
    check(spoken(r) == [ask.text], f"the question was not spoken: {spoken(r)}")
    check(done == [], "the action ran before the answer")
    check(r.yesno is not None and r.yesno["kind"] == "native", f"{r.questions}")
    check(r.started == [], "a confirmation started a run")
    # his yes (an armed session answers it) after the question was spoken
    r.yesno["spoken_at"] = m.time.time()
    hear(r, "yes", origin="armed")
    r.pending_yes["due"] = 0
    with r.lock:
        r.deliver_due_yes()
    for t in r.threads:
        t.join(5)
    check(done == [1], f"a yes did not run the action: {done}")
    check(
        "Iris: Added Dentist on Friday at 5." in [p[0] for p in posts(r)],
        "result not posted",
    )


def test_a_no_or_a_lapse_does_not_act():
    done = []
    ask = Result(
        "Add X. Yes or no?",
        confirm=(lambda: done.append(1) or Result("Added."), "Okay, I did not add it."),
    )
    r = setup(FakeBrain(FakeRoute("skill", ask)))
    hear(r, "add x tomorrow at nine")
    r.yesno["spoken_at"] = m.time.time()
    hear(r, "no", origin="armed")
    for t in r.threads:
        t.join(5)
    check(done == [], f"a no ran the action: {done}")
    check(
        "Iris: Okay, I did not add it." in [p[0] for p in posts(r)],
        "the decline was not said",
    )
    r = setup(FakeBrain(FakeRoute("skill", ask)))
    hear(r, "add x tomorrow at nine")
    r.yesno["spoken_at"] = m.time.time() - m.YESNO_LAPSE_S - 1
    with r.lock:
        r.expire_questions()
    check(done == [] and r.yesno is None, "a lapsed question acted or stayed open")


def test_no_held_run_for_words_that_could_be_a_command():
    """A held Hermes run has the same tools as a skill (lamp, player, timers, calendar) and may
    start one before it is stopped, so a request that could be such a command waits for the
    brain; anything else gets its run held."""
    real = importlib.util.module_from_spec(
        spec2 := importlib.util.spec_from_file_location(
            "iris_brain_held",
            ROOT / "__init__.py",
            submodule_search_locations=[str(ROOT)],
        )
    )
    sys.modules["iris_brain_held"] = real
    spec2.loader.exec_module(real)
    brain = FakeBrain(FakeRoute("agent", tier=2))
    brain.may_act = real.may_act
    r = setup(brain)
    held = []
    r.hold_run = lambda req: (held.append(req.text), req)[1]
    for said, expect in (
        ("turn the lamp on", False),
        ("make it warm", False),
        ("add dentist friday at five", False),
        ("pause the music", False),
        ("why is the sky blue", True),
        ("what is the weather", True),
    ):
        held.clear()
        # a local lamp or music command sets the focus: start each request without one
        r.focus = m.Focus()
        hear(r, said)
        check(bool(held) == expect, f"{said!r}: held={bool(held)}, expected {expect}")
    r.focus = m.Focus()
    r.focus.note("lamp")
    held.clear()
    hear(r, "and now blue")
    check(held == [], "a held run beside a request in a lamp conversation")


def test_the_local_model_counts_as_loaded_only_on_proof():
    """Latency (d): the model queue loads a model on demand (about 11 s) and evicts the
    other one, and /_proxy/status shows `current_model: null` while idle, so the relay
    calls its local model only when its own fast-tier traffic (a request or a keepalive)
    kept that model warm."""
    r = setup(FakeBrain())
    os.environ["IRIS_FAST"] = "1"
    os.environ["IRIS_FAST_URL"] = "http://fast.test/v1/chat/completions"
    os.environ.pop("IRIS_FAST_MODEL", None)
    os.environ.pop("FAST_KEEPALIVE_S", None)
    model = m.fast_model()
    now = m.time.time()
    r.fast.last_request = now - 10
    check(r.brain_local_ready(model), "a model warmed 10 s ago is not ready")
    r.fast.last_request = now - (m.FAST_KEEPALIVE_DEFAULT_S + m.BRAIN_WARM_SLACK_S) - 5
    check(not r.brain_local_ready(model), "a model not touched for too long is ready")
    r.fast.last_request = 0.0
    check(not r.brain_local_ready(model), "a model never touched is ready")
    r.fast.last_request = now
    check(not r.brain_local_ready("some-other-model"), "another model counts as loaded")
    os.environ["IRIS_FAST"] = "0"
    check(
        not r.brain_local_ready(model), "no fast tier, yet the model counts as loaded"
    )


def test_holding_the_agent_run_beside_the_brain_saves_the_brains_time():
    """Latency (c), measured with stand-ins that sleep (a 0.8 s brain call, the 0.3 s a
    Hermes run takes to start): serial the agent's run is ready after about 1.1 s, with the
    run held while the brain decides after about 0.8 s. Real figures: the brain's warm call
    is 0.74 to 0.85 s (README); a Hermes run start was not measured here."""
    import time as clock

    brain_s, hermes_s = 0.8, 0.3

    class SlowBrain(FakeBrain):
        def route(self, *args, **kwargs):
            clock.sleep(brain_s)
            return super().route(*args, **kwargs)

    ready = {}
    r = setup(SlowBrain(FakeRoute("agent", tier=2)))

    class Held:
        state = "held"
        rid, session = "h", "s"

        def __init__(self):
            self.up = threading.Event()
            threading.Timer(hermes_s, self.up.set).start()

        def failed(self):
            return False

        def running(self):
            return self.up.wait(5)

    r.hold_run = lambda req: req._replace(held=Held())
    r.adopt_held = lambda req: (
        req.held.running(),
        ready.setdefault("at", clock.monotonic()),
    )[0]
    began = clock.monotonic()
    hear(r, "why is the sky blue")
    parallel = ready["at"] - began
    serial = brain_s + hermes_s
    print(
        f"  agent run ready: {parallel:.2f} s held beside the brain, {serial:.2f} s serial"
    )
    check(
        parallel < serial - 0.2,
        f"the held run saved nothing: {parallel:.2f} vs {serial:.2f}",
    )


def test_a_work_result_fails_closed_without_a_work_room():
    """The work-room hook is a TODO until that PR lands: work is spoken only."""
    r = setup(FakeBrain(FakeRoute("skill", Result("Scanner: running.", work=True))))
    hear(r, "where are we on skills patrol")
    check(
        posts(r) == [] and r.history == [] and r.unseen == [],
        "work was posted or remembered",
    )


def test_the_brain_holds_the_agent_run_beside_its_decision():
    """Latency (c): with parallel Hermes on, a wake request gets its Hermes run held while
    the brain decides; a skill stops it, the agent outcome adopts or restarts it."""
    skill = FakeBrain(FakeRoute("skill", Result("The time is five.")))
    r = setup(skill)
    os.environ["IRIS_PARALLEL_HERMES"] = "1"
    os.environ["IRIS_WARM_SESSION"] = "0"
    os.environ["IRIS_MEMORY_URL"] = ""
    stopped, held_made = [], []

    class Held:
        state = "held"
        rid = "h1"
        session = "s1"

        def failed(self):
            return False

        def running(self):
            return True

    r.hold_run = lambda req: (held_made.append(1), req._replace(held=Held()))[1]
    r.stop_held = lambda req: stopped.append(req.text)
    hear(r, "tell me a thing")
    check(held_made == [1], "no held run beside the brain")
    check(
        stopped == ["tell me a thing"], f"a skill did not stop the held run: {stopped}"
    )
    check(r.started == [], "a skill also started a run")
    # the agent outcome: the held run is handed on, never stopped, one start only
    r = setup(FakeBrain(FakeRoute("agent", tier=2)))
    r.hold_run = lambda req: (held_made.append(1), req._replace(held=Held()))[1]
    stopped.clear()
    r.stop_held = lambda req: stopped.append(req.text)
    adopted = []
    r.adopt_held = lambda req: adopted.append((req.text, req.spec)) or True
    hear(r, "why is the sky blue")
    check(stopped == [], f"an agent outcome stopped the held run: {stopped}")
    check(adopted == [("why is the sky blue", "adopted")], f"not adopted: {adopted}")
    check(r.started == [], "adopting the held run also started a second run")
    # an adoption that fails (the run never started) falls back to one normal run
    r = setup(FakeBrain(FakeRoute("agent", tier=2)))
    r.hold_run = lambda req: req._replace(held=Held())
    r.adopt_held = lambda req: False
    hear(r, "why is the sky blue")
    check(r.started == [("why is the sky blue", "wake", False)], f"{r.started}")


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

    class F(m.Focus):
        """The relay's focus, recording what is noted and always on the music."""

        def note(self, subject, step=None):
            noted.append(subject)

        def active(self):
            return "music", 0.0

    r.focus = F()
    brain = m.load_brain()
    hear(r, "make the lamp look like a sunset")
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
    hear(r, "book a table for two", test=True)
    check(brain.calls == [], "a test session reached the brain")
    check(r.started == [("book a table for two", "wake", True)], f"{r.started}")
    for origin in ("heard", "armed"):
        hear(r, "book a table for two", origin=origin)
    check(brain.calls == [], "a no-wake session reached the brain")
    check(spoken(r) == [] and posts(r) == [], "a no-wake session was answered")


test_off_by_default_never_loads_the_brain()
test_brain_not_installed_leaves_the_path_alone()
test_a_request_the_patterns_do_not_take_is_offered_with_context_and_history()
test_agent_outcome_starts_the_run_as_before()
test_a_failing_brain_starts_the_run()
test_a_spoken_skill_reply_is_said_posted_and_remembered()
test_a_quiet_skill_reply_is_posted_not_said()
test_the_brain_never_sees_a_work_exchange()
test_a_weak_wake_in_a_busy_room_never_reaches_the_brain()
test_an_ignore_outcome_drops_the_request_without_a_word()
test_a_skill_that_confirms_asks_first_and_acts_only_on_a_yes()
test_a_no_or_a_lapse_does_not_act()
test_a_work_result_fails_closed_without_a_work_room()
test_no_held_run_for_words_that_could_be_a_command()
test_the_local_model_counts_as_loaded_only_on_proof()
test_holding_the_agent_run_beside_the_brain_saves_the_brains_time()
test_the_brain_holds_the_agent_run_beside_its_decision()
test_an_intent_runs_through_the_relays_own_handler()
test_an_intent_the_relay_refuses_goes_to_the_agent()
test_a_timer_intent_sets_a_timer()
test_a_work_result_is_never_posted_or_remembered()
test_a_skill_focus_is_noted_where_the_relay_has_a_focus()
test_tier_zero_logs_its_line_and_never_asks_the_brain()
test_test_and_heard_sessions_never_reach_the_brain()
test_the_intents_the_skills_make_are_ones_the_relay_accepts()
print("ok: brain hook (off by default, skills, intents, answers, agent, work, metrics)")
