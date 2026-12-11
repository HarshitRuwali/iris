"""Properties of the voiceprint gate and of what the relay lets past it.
Run: python3 -I services/iris-voice-relay/tests/test_prop_gate.py (from the repo root).

A generated run of sessions (time passing, origin, weak wake, busy count, where the name
stood, what the scorer answers) is fed to a real VoiceprintGate with a fake clock and a fake
scorer, and every answer is held against a small reference model of the rules:

  a drop is only ever a score below the minimum, and no answer lets a session through
  a sound-alike wake is judged in any room (a TV wakes her that way)
  a busy wake, or a drop for a weak wake or in a busy room, keeps the room busy for the hold
  a quiet room is never scored for a plain wake, nor for a follow-up unless the last judged
  session was dropped, and a name drop holds nothing
  after a drop every follow-up is judged, in any room, until a wake or follow gets through
  with the owner-only policy on (mode and presence generated), any other session is judged
  last, as "owner", unless every command in it is allowed, and that drop holds nothing
  while a fresh presence says away (and the policy is not switched off), the mark is 0.30
  while call mode is on, "call's over" is never judged by the gate, and nothing else changes
"""

import importlib.util
import os
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import prop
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
m.log = lambda msg: None
for key in (
    "IRIS_VOICEPRINT_MIN",
    "IRIS_VOICEPRINT_BUSY",
    "IRIS_VOICEPRINT_HOLD_S",
    "IRIS_VOICEPRINT_NAME",
    "IRIS_OWNER_ONLY",
):
    os.environ.pop(key, None)
DATA = pathlib.Path(tempfile.mkdtemp(prefix="iris-prop-gate-data-"))
os.environ["IRIS_DATA_DIR"] = str(
    DATA
)  # no presence.json: the policy is off by default

# the owner-only policy: (IRIS_OWNER_ONLY, presence.json) -> does it apply?
OWNER_STATES = [
    ("0", "away", False),
    ("1", "none", True),
    ("away", "away", True),
    ("away", "home", False),
    ("away", "stale", False),
    ("away", "none", False),
    ("", "away", True),  # unset is the default mode
    ("", "home", False),
]


def set_owner_state(mode, presence):
    """Put the mode in the environment and presence.json in the data directory."""
    if mode:
        os.environ["IRIS_OWNER_ONLY"] = mode
    else:
        os.environ.pop("IRIS_OWNER_ONLY", None)
    path = DATA / "presence.json"
    path.unlink(missing_ok=True)
    if presence != "none":
        age = 7 * 3600 if presence == "stale" else 60
        state = "away" if presence == "stale" else presence
        path.write_text(f'{{"state": "{state}", "checked": {time.time() - age}}}')


AFTER_DROP_MAX_S = (
    120  # the gate forgets a drop this long after it (written out, not imported)
)
MIN, BUSY, HOLD, AWAY_MIN = (
    0.12,
    3,
    600,
    0.30,
)  # the documented defaults, written here and not read back
LOW, HIGH = -0.3, 0.5


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def gen_event(rng):
    """(seconds later, origin, weak, busy, name_at, local command, score, owner state,
    allowed command)."""
    return (
        rng.choice([0, 1, 5, 40, 119, 121, 299, 601, 700, 1300]),
        rng.choice(["wake", "wake", "wake", "follow", "heard"]),
        rng.random() < 0.3,
        rng.choice([0, 0, 1, 2, 3, 5]),
        rng.choice(["", "", "alone", "first", "last"]),
        rng.random() < 0.5,
        rng.choice([None, LOW, LOW, HIGH, MIN, MIN - 0.01, 0.2, 0.3]),
        rng.choice(OWNER_STATES),
        rng.random() < 0.5,
    )


def gen_run(rng):
    return [gen_event(rng) for _ in range(rng.randint(1, 14))]


class Model:
    """The rules, written out once more for the test: when a session is judged, when a
    score drops it, and what keeps the room busy."""

    def __init__(self):
        self.busy_until = -1.0
        self.after_drop = False
        self.dropped_at = 0.0

    def step(self, now, event):
        """(dropped, scorer asked) for `event`, a generated event without its delay."""
        origin, weak, busy, name_at, local, score, owner, allowed = event
        if origin not in ("wake", "follow"):
            return False, False
        if origin == "wake" and busy >= BUSY:
            self.busy_until = now + HOLD
        why = self.why(now, origin, weak, name_at, local, owner[2] and not allowed)
        if why is None:
            self.after_drop = False
            return False, False
        away = owner[0] != "0" and owner[1] == "away"  # fresh presence says away
        low = score is not None and score < (max(MIN, AWAY_MIN) if away else MIN)
        self.after_drop = low
        if low:
            self.dropped_at = now
        if low and why in ("busy", "weak"):  # not "owner"
            self.busy_until = now + HOLD
        return low, True

    def why(self, now, origin, weak, name_at, local, owner):
        """Why the session is judged, or None."""
        if self.after_drop and now - self.dropped_at > AFTER_DROP_MAX_S:
            self.after_drop = False  # forgotten 120 s after the last drop
        if now < self.busy_until:
            return "busy"
        if origin == "follow":
            return "after-drop" if self.after_drop else ("owner" if owner else None)
        if weak:
            return "weak"
        if name_at in ("first", "last") and not (name_at == "first" and local):
            return "name"
        return "owner" if owner else None


def gate_matches_model(run):
    clock, model = Clock(), Model()
    asked, answer = [], []

    def scorer(wav):
        asked.append(wav)
        return answer[0]

    gate = m.VoiceprintGate(scorer, clock)
    for i, (dt, origin, weak, busy, name_at, local, score, owner, allowed) in enumerate(
        run
    ):
        set_owner_state(owner[0], owner[1])
        clock.now += dt
        answer[:] = [score]
        del asked[:]
        req = m.Utterance(
            "some words", origin, wav=f"w{i}", weak=weak, busy=busy, name_at=name_at
        )
        got = gate.rejects(req, lambda local=local: local, lambda a=allowed: a)
        want, want_asked = model.step(clock.now, run[i][1:])
        if (got, bool(asked)) != (want, want_asked):
            return f"step {i} {run[i]}: dropped {got}, scorer asked {bool(asked)}; model {want}, {want_asked}"
        if got and not (score is not None and score < AWAY_MIN):
            return f"step {i}: dropped without a low score"
    return None


def test_the_gate_judges_and_holds_the_room_as_the_rules_say():
    prop.forall(
        gen_run,
        gate_matches_model,
        cases=700,
        name="the voiceprint gate agrees with the model over any run of sessions",
    )


def gen_weak_in_quiet_room(rng):
    """(busy count, seconds since anything, score, origin of the first session)."""
    return (
        rng.choice([0, 1, 2]),
        rng.choice([0, 30, 5000]),
        rng.choice([LOW, HIGH, None]),
    )


def weak_wake_is_judged_in_a_quiet_room(case):
    busy, idle, score = case
    clock, asked = Clock(), []
    clock.now += idle
    gate = m.VoiceprintGate(lambda wav: asked.append(wav) or score, clock)
    req = m.Utterance("brown what time is it", "wake", wav="w", weak=True, busy=busy)
    got = gate.rejects(req)
    if not asked:
        return "a sound-alike wake in a quiet room was not scored"
    if got != (score is not None and score < MIN):
        return f"dropped {got} for score {score}"
    if score == LOW and gate.clock() >= gate.busy_until:
        return "dropping a weak wake did not make the room busy"
    return None


def test_a_sound_alike_wake_is_judged_in_any_room():
    prop.forall(
        gen_weak_in_quiet_room,
        weak_wake_is_judged_in_a_quiet_room,
        cases=60,
        name="a weak wake is judged by the voiceprint in a quiet room too",
        shrinks=False,
    )


# ---- while call mode is on, "call's over" is never judged ----------------------------------
CALL_END = ["call's over", "Iris, call's over", "the call is over", "call is over"]
OTHER = [
    "what time is it",
    "pause the music",
    "turn on the lamp",
    "how are you",
    "hello there",
]


def gen_session(rng):
    """(text, origin, call mode on, busy count, score)."""
    text = rng.choice(CALL_END + OTHER)
    return (
        text,
        rng.choice(["wake", "follow"]),
        rng.random() < 0.6,
        rng.choice([0, 1, 3, 5]),
        rng.choice([None, LOW, HIGH]),
    )


def call_end_is_never_judged_in_call_mode(case):
    text, origin, call_on, busy, score = case
    set_owner_state("0", "none")  # the owner policy has its own properties above
    clock, asked = Clock(), []

    def scorer(wav):
        asked.append(wav)
        return score

    r = m.Relay()
    r.voiceprint = m.VoiceprintGate(scorer, clock)
    plain = m.VoiceprintGate(lambda wav: score, clock)
    if call_on:
        m.CALL.write_text(f"{time.time() + 600}\n")
    else:
        m.CALL.unlink(missing_ok=True)
    req = m.Utterance(text, origin, wav="w", busy=busy)
    got = r.gate_rejects(req)
    if call_on and text in CALL_END:
        if got or asked:
            return f"call's over was judged in call mode (dropped={got}, scored={bool(asked)})"
        return None
    want = plain.rejects(req)
    return (
        got == want
        or f"outside that rule the gate decides: got {got}, plain gate {want}"
    )


def test_the_gate_never_drops_calls_over_in_call_mode():
    prop.forall(
        gen_session,
        call_end_is_never_judged_in_call_mode,
        cases=300,
        name="call's over is never judged in call mode",
        shrinks=False,
    )


def test_the_owner_policy_applies_as_the_mode_and_presence_say():
    for mode, presence, want in OWNER_STATES:
        set_owner_state(mode, presence)
        if m.owner_only_on() != want:
            raise SystemExit(f"FAIL owner_only_on {mode!r} {presence}: want {want}")
    set_owner_state("", "none")


m.CALL = pathlib.Path(tempfile.mkdtemp(prefix="iris-prop-gate-")) / ".call"

prop.run_all(globals(), "test_prop_gate")
m.CALL.unlink(missing_ok=True)
