"""Runs sessions through the Python relay's real decision path and prints what it decided.

Run by services/iris-relay/tests/engine_parity.rs, never by hand against the live system:

    python3 -I relay_probe.py <the relay's folder>

Stdin holds one JSON object per line: {"id": n, "t0": <unix seconds>, "env": {...}, "steps":
[{"dt": <seconds since the step before>, "body": "<the spool json text>", "playing": <bool>}]}.
Each case is a fresh relay and a fresh spool. A step writes the body as `<ms>.json` and calls
`Relay.take_job`, which is the real code: it reads the file, moves it, builds the session, asks
the voiceprint gate, checks call mode and routes it. Only what would act is replaced by a recorder:
the local handlers (which then do what the real ones do to the relay's state: the follow chain, the
focus, `.call`), the fast tier's start, the Hermes launch and the short question for a garbled
follow-up. The voiceprint scorer always says "his voice". The relay's clocks (the focus and the
gate's busy hold, call mode's `.call` file) are one fake clock that starts at t0 and moves by dt:
the relay's `time.time()` is replaced by it for the length of the run.

For each step one JSON line comes back inside the case's result: the route and intents the relay
reached, the gate's reason, the follow chain after the step, the listener-intent lines it logged,
the answer it would take, and the log lines themselves (in the relay's own format) so a test can
feed them to `iris-relay compare`. The relay loads under the repository's speaker guard (stub
players, a temporary data directory, no Hermes), so nothing here can reach the desk speaker, the
room, the player or the real state directory. Standard library only.
"""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import time as time_module

RELAY = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(RELAY / "tests"))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: it reads its settings at import

# The settings a case may set; every one is cleared again before the next case.
CASE_ENV = (
    "IRIS_FAST",
    "IRIS_FAST_URL",
    "IRIS_VOICEPRINT_NAME",
    "IRIS_VOICEPRINT_BUSY",
    "IRIS_VOICEPRINT_HOLD_S",
    "IRIS_CALL_MAX_MIN",
    "IRIS_CONTEXT_S",
    "IRIS_MUSIC_CONTEXT_S",
)


def load():
    spec = importlib.util.spec_from_file_location(
        "iris_voice_relay", RELAY / "iris_voice_relay.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


m = load()
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-relay-probe-"))
m.SPOOL, m.NOTES = TMP / "spool", TMP / "notes"
m.SPOOL.mkdir()
m.NOTES.mkdir()
(m.ARM, m.SPEAKING, m.BARGE, m.MIC_SILENT, m.FOLLOW, m.DUCK, m.PENDING, m.CALL) = (
    m.SPOOL / name
    for name in (
        ".arm",
        ".speaking",
        ".barge",
        ".mic-silent",
        ".follow",
        ".duck",
        ".pending",
        ".call",
    )
)
m.CALL_WAKE = m.SPOOL / ".call-wake"


class Clock:
    now = 0.0


class FakeTime:
    """The relay's `time` module with `time()` on the fake clock, so call mode (which reads its
    `.call` file against `time.time()`) and the focus and the gate's hold run on one clock."""

    @staticmethod
    def time():
        return Clock.now

    def __getattr__(self, name):
        return getattr(time_module, name)


m.time = FakeTime()


class Seen:
    """What the recorders were handed during one step."""

    def __init__(self):
        self.local = []
        self.several = []
        self.ask = 0
        self.fast = 0
        self.gateway = 0
        self.gate = []
        self.failure = None


def new_relay(seen):
    relay = m.Relay()
    relay.focus = m.Focus(clock=lambda: Clock.now)
    relay.voiceprint = m.VoiceprintGate(score=lambda wav: 1.0, clock=lambda: Clock.now)
    genuine_reason = relay.voiceprint.reason

    def reason(req, local=None, allowed=None):
        found = genuine_reason(req, local, allowed)
        seen.gate.append(found)
        return found

    relay.voiceprint.reason = reason
    genuine_no_wake = relay.voiceprint.rejects_no_wake

    def rejects_no_wake(req):
        seen.gate.append(relay.voiceprint.NO_WAKE)
        return genuine_no_wake(req)

    relay.voiceprint.rejects_no_wake = rejects_no_wake

    def ran(intent, origin, logs=True):
        """What a local handler does to the relay when it works (Local.run). A single command logs
        `local <name> (<ms> ms)`; the parts of a compound request log nothing each."""
        relay.focus_after(intent, origin)
        if intent.name == "call_start":
            minutes = m.iris_intents.call_minutes(intent.args) or m.call_default_min()
            relay.call.start(minutes)
        elif intent.name == "call_end":
            m.remove_control_file(m.CALL)
            relay.call.on = False
        if logs:
            m.log(f"local {intent.name} (1 ms)")

    def dispatch(intent, req, started):
        relay.follow_chain.local()
        seen.local.append(intent)
        ran(intent, req.origin)

    def dispatch_several(parts, req, started):
        relay.follow_chain.local()
        for _words, intent in parts:
            seen.several.append(intent)
            ran(intent, req.origin, logs=False)
        m.log(f"local: {len(parts)} commands done (1 ms)")

    def spawn(work):
        seen.ask += 1

    def fast_start(req):
        seen.fast += 1

    def launch_run(req, session, test, text, model):
        seen.gateway += 1
        if session is None and not test:
            relay.focus.note("hermes")

    def say_failure(error):
        seen.failure = type(error).__name__

    relay.local.dispatch = dispatch
    relay.local.dispatch_several = dispatch_several
    relay.local.spawn = spawn
    relay.fast.start = fast_start
    relay.launch_run = launch_run
    relay.say_failure = say_failure
    return relay


def message(line):
    """The relay's log line without the clock it starts with."""
    return line[9:] if len(line) > 9 and line[2] == ":" and line[5] == ":" else line


# What a session that only logged shows in the log, in the order the relay would reach it.
LOG_ROUTES = (
    # a stop, hold or resume phrase that acted on requests in flight (Relay.barge_session): the
    # shadow keeps no requests in flight, so the engine test does not compare such a session
    (
        lambda msg: (
            " phrase acted on (" in msg
            and msg.split(" ")[0] in ("stop", "hold", "resume")
        ),
        "barge",
    ),
    (lambda msg: msg.startswith("session skipped (filler only"), "skipped:filler"),
    (
        lambda msg: msg.startswith("call mode: ") and "session dropped (" in msg,
        "dropped:call",
    ),
    (
        lambda msg: (
            " session dropped (" in msg
            or (msg.startswith("test: ") and msg.endswith(" session would be dropped"))
        ),
        "dropped:no-command",
    ),
)


def log_route(messages):
    """The route of a session that ran nothing, from what the relay logged."""
    names = [
        msg.split(" ")[2]
        for msg in messages
        if msg.startswith("test: local ") and " would run " in msg
    ]
    if names:
        many = any(
            msg.startswith("local: ") and msg.endswith(" commands in one request")
            for msg in messages
        )
        return ("compound" if many else "local"), names
    for matches, route in LOG_ROUTES:
        if any(matches(msg) for msg in messages):
            return route, []
    return "unknown", []


def route_of(seen, messages):
    """What the relay did with the session, from the recorders and, for the cases that only log,
    from the log."""
    for ran, route in ((seen.local, "local"), (seen.several, "compound")):
        if ran:
            return route, [i.name for i in ran]
    for count, route in (
        (seen.ask, "ask"),
        (seen.fast, "fast"),
        (seen.gateway, "gateway"),
    ):
        if count:
            return route, []
    return log_route(messages)


def ignored_why(messages):
    for msg in messages:
        if msg.startswith("listener intent ignored (") and msg.endswith(")"):
            return msg[len("listener intent ignored (") : -1]
    return None


def run_step(relay, seen, step, number):
    Clock.now += step["dt"]
    state = {"playing": bool(step.get("playing"))}
    relay.local.soloist_playing = lambda: state["playing"]
    name = f"{1_700_000_000_000 + number}.json"
    path = m.SPOOL / name
    path.write_text(step["body"], encoding="utf-8")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        relay.take_job(path)
    lines = out.getvalue().splitlines()
    messages = [message(line) for line in lines]
    route, intents = route_of(seen, messages)
    try:
        data = json.loads(step["body"])
        text = data.get("text") if isinstance(data, dict) else None
    except ValueError:
        text = None
    answer = m.spoken_answer(text.strip()) if isinstance(text, str) else None
    result = {
        "route": route,
        "intents": intents,
        "gate": seen.gate[-1] if seen.gate else None,
        "chain": relay.follow_chain.count,
        "ignored": ignored_why(messages),
        "drift": any(msg.startswith("listener intent differs (") for msg in messages),
        "answer": answer,
        "failure": seen.failure,
        "lines": lines,
    }
    for leftover in list(m.SPOOL.glob("*.json")) + list(m.NOTES.glob("*")):
        leftover.unlink()
    return result


def run_case(case):
    for key in CASE_ENV:
        os.environ.pop(key, None)
    os.environ.update(case.get("env", {}))
    m.remove_control_file(m.CALL)
    m.remove_control_file(m.PENDING)
    Clock.now = case["t0"]
    seen = Seen()
    relay = new_relay(seen)
    results = []
    for number, step in enumerate(case["steps"]):
        seen.__init__()
        results.append(run_step(relay, seen, step, number))
    m.remove_control_file(m.CALL)
    return {"id": case["id"], "steps": results}


for line in sys.stdin:
    if line.strip():
        sys.stdout.write(json.dumps(run_case(json.loads(line))) + "\n")
sys.stdout.flush()
