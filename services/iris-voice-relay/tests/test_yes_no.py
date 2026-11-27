"""Run: python3 -I services/iris-voice-relay/tests/test_yes_no.py (from the repo root).

Checks classify_yes_no from iris_voice_relay.py, and the grace window a "yes" waits out
before it is posted (a following "but don't ..." turns it into a deny). The module is
loaded by path (the -I flag keeps this directory off sys.path) and importing it touches
no files; the relay objects below are stubbed and start no run. The question queue, the
answer window and the arming rules are in test_basic_mode.py.
"""

import importlib.util
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker


spec = importlib.util.spec_from_file_location(
    "iris_voice_relay",
    pathlib.Path(__file__).resolve().parent.parent / "iris_voice_relay.py",
)
relay = importlib.util.module_from_spec(spec)
os.environ["IRIS_VOICEPRINT_SOCKET"] = "off"  # never the live voiceprint scorer
spec.loader.exec_module(relay)
os.environ["IRIS_FAST"] = "0"  # the fast tier has its own tests (test_fast.py)

YES = [
    "Yes.",
    "yes",
    "Yeah.",
    "Yep, go ahead.",
    "Sure.",
    "Go ahead.",
    "Do it.",
    "Yes please.",
    "Yes. Is that you may reset the gateway.",
    "Yes, you may reset the gateway.",
    "Okay, do it.",
    "Confirmed.",
    "You can reset it.",
]
NO = [
    "No.",
    "Nope.",
    "Don't.",
    "Cancel that.",
    "Not now.",
    "Hold off.",
    "Yes, but don't restart it.",
    "No, wait.",
    "Never mind.",
]
NONE = [
    "What is that?",
    "Play some music.",
    "",
    "I think the weather is nice.",
]
CASES = [(t, "yes") for t in YES] + [(t, "no") for t in NO] + [(t, None) for t in NONE]

fail = 0
for text, want in CASES:
    got = relay.classify_yes_no(text)
    if got != want:
        print(f"FAIL {text!r}: want {want!r}, got {got!r}")
        fail += 1
if fail:
    raise SystemExit(f"{fail} of {len(CASES)} cases failed")


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def open_question(kind="approval"):
    """A relay with an open question; answers and started runs are recorded, not sent."""
    r = relay.Relay()
    r.answers, r.started = [], []
    r.answer_approval = lambda rid, choice: r.answers.append((rid, choice))
    r.start_run = lambda req, session=None, test=False, fast=True: r.started.append(
        (req.text, session)
    )
    q = relay.new_question(kind, "r7", "s7", "Restart it? Yes or no?")
    r.add_question(q)
    q["spoken_at"] = time.time() - 1  # its prompt has been said: it can be answered
    return r


def hear(r, text):
    r.on_session(text, pathlib.Path("/nonexistent.wav"))


def test_yes_waits_then_goes_through_once():
    r = open_question()
    hear(r, "Yes.")
    r.flush_pending()
    check(
        r.answers == [] and r.pending_yes, f"yes posted inside the grace: {r.answers}"
    )
    r.pending_yes["due"] = time.time() - 1
    r.flush_pending()
    r.flush_pending()
    check(r.answers == [("r7", "once")], f"want one approval, got {r.answers}")
    check(r.pending_yes is None and r.yesno is None, "question left open")


def test_late_no_marker_vetoes_the_yes():
    for veto in ("But don't restart it.", "No.", "Wait."):
        r = open_question()
        hear(r, "Yes.")
        hear(r, veto)
        check(r.answers == [("r7", "deny")], f"{veto!r}: want deny, got {r.answers}")
        r.pending_yes = None
        r.flush_pending()
        check(r.answers == [("r7", "deny")], f"{veto!r}: answered twice {r.answers}")


def test_no_is_immediate():
    r = open_question()
    hear(r, "No.")
    check(r.answers == [("r7", "deny")] and r.pending_yes is None, f"{r.answers}")


def test_second_yes_and_other_input_during_the_grace():
    r = open_question()
    hear(r, "Yes.")
    hear(r, "Yes, do it.")
    check(r.answers == [("r7", "once")] and r.started == [], f"{r.answers} {r.started}")
    r = open_question()
    hear(r, "Yes.")
    hear(
        r, "Also check the weather."
    )  # not a veto: the yes goes through, the rest runs
    check(r.answers == [("r7", "once")], f"{r.answers}")
    check(r.started == [("Also check the weather.", None)], f"{r.started}")


def test_confirm_question_resumes_the_session_after_the_grace():
    r = open_question("confirm")
    hear(r, "Yes.")
    check(r.started == [], f"run started inside the grace: {r.started}")
    r.pending_yes["due"] = 0
    r.flush_pending()
    check(r.started == [("Yes.", "s7")], f"{r.started}")


test_yes_waits_then_goes_through_once()
test_late_no_marker_vetoes_the_yes()
test_no_is_immediate()
test_second_yes_and_other_input_during_the_grace()
test_confirm_question_resumes_the_session_after_the_grace()
print(f"ok: {len(CASES)} yes/no cases and the yes grace window")
