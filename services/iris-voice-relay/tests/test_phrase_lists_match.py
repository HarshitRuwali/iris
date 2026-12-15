"""Run: python3 -I services/iris-voice-relay/tests/test_phrase_lists_match.py (from the repo root).

The stop and hold phrase lists live twice: STOP_PHRASES and HOLD_PHRASES (and the address
words BARGE_LEAD) in services/iris-listen/src/wake.rs, which decides what the listener writes to
`.barge`, and the same names in services/iris-voice-relay/iris_intents.py, which the relay
reads for a session that reaches it. This test parses the Rust lists and compares them with the
relay's. Apostrophes are dropped on both sides before matching ("that's enough" is "thats
enough"), so the lists are compared with apostrophes removed. The relay also skips "iris" and
"friday" in front of a phrase, which the listener does by name, so BARGE_LEAD is compared
without those two.

It skips (exit 0, prints SKIP) when iris_intents.py has none of the names, as on a branch that
does not carry the relay side of the contract yet.
"""

import importlib.util
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[3]
WAKE_RS = ROOT / "services/iris-listen/src/wake.rs"
INTENTS_PY = ROOT / "services/iris-voice-relay/iris_intents.py"


def report(ok, what):
    """Print one line for a check and return 1 when it failed, else 0."""
    print(("ok   " if ok else "FAIL ") + what)
    return 0 if ok else 1


def rust_list(src, name):
    m = re.search(rf"pub const {name}: &\[&str\] = &\[(.*?)\];", src, re.DOTALL)
    if not m:
        m = re.search(rf"const {name}: &\[&str\] = &\[(.*?)\];", src, re.DOTALL)
    assert m, f"no list {name} in wake.rs"
    return {w.replace("'", "") for w in re.findall(r'"([^"]*)"', m.group(1))}


def main():
    spec = importlib.util.spec_from_file_location(
        "iris_intents_for_phrases", INTENTS_PY
    )
    intents = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(intents)
    names = ("STOP_PHRASES", "HOLD_PHRASES")
    if not any(hasattr(intents, n) for n in names):
        print("SKIP: iris_intents has no STOP_PHRASES or HOLD_PHRASES on this branch")
        return 0
    src = WAKE_RS.read_text(encoding="utf-8")
    failed = 0
    for name in names:
        rust = rust_list(src, name)
        relay = {w.replace("'", "") for w in getattr(intents, name, ())}
        failed += report(bool(rust), f"{name} is not empty in wake.rs")
        failed += report(
            rust == relay,
            f"{name} match (listener only: {sorted(rust - relay)}, "
            f"relay only: {sorted(relay - rust)})",
        )
    rust_lead = rust_list(src, "BARGE_LEAD")
    relay_lead = set(getattr(intents, "BARGE_LEAD", ())) - {"iris", "friday"}
    failed += report(
        rust_lead == relay_lead,
        f"BARGE_LEAD match (listener only: {sorted(rust_lead - relay_lead)}, "
        f"relay only: {sorted(relay_lead - rust_lead)})",
    )
    stop, hold = rust_list(src, "STOP_PHRASES"), rust_list(src, "HOLD_PHRASES")
    failed += report(not (stop & hold), "no phrase is both a stop and a hold")
    return failed


if __name__ == "__main__":
    rc = main()
    sys.exit(1 if rc else 0)
