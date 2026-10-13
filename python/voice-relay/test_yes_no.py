"""Run: python3 -I python/voice-relay/test_yes_no.py (from the repo root).

Checks classify_yes_no from iris_voice_relay.py. The module is loaded by path (the -I
flag keeps this directory off sys.path) and importing it touches no files.
"""

import importlib.util
import pathlib

spec = importlib.util.spec_from_file_location(
    "iris_voice_relay", pathlib.Path(__file__).with_name("iris_voice_relay.py")
)
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)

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
print(f"ok: {len(CASES)} yes/no cases")
