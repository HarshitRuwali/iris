#!/usr/bin/env python3
"""Garbled-transcript eval: how the fast tier reads noisy far-field text, one prompt against
another.

    python3 -I tools/voice-eval/garbled_eval.py [--cases FILE] [--old-ref REF] [--dry-run]

Each case in garbled-cases.jsonl (text, state, want) is sent once to the fast tier with the
prompt the relay builds today (this checkout) and once with the prompt at --old-ref (default
origin/perf/fast-prompt-cache, the one before the usual-commands reference and the ask
route). The model is called through the relay's own request code, so the body is the one
production sends. The endpoint is IRIS_FAST_URL, read from the environment or, failing that,
from that one key of ~/.config/iris/env; no other line of that file is read or printed. One
pass each, in order, no retries (the model server is shared with the voice loop).

A case first goes through the relay's local matcher, as in production: when it is a local
command the outcome is local:<intent> and the model is not asked (the same for both prompts).
`want` is local:<intent>, ask:<substring of the guess>, do:<substring of the request>
(`=> do`: acted on because the conversation and the state make one reading clear), hermes (an
answer, a lookup or Hermes, anything but ask, do or drop) or drop. An ask whose guess the
matcher maps to the wanted local intent also counts for a local want. A case's state may hold
`music` (playing, paused, none), `lamp` and `timers` (the words of the bracketed lines, e.g.
"on, warm, brightness 60" and "9 minutes left"), `origin` (wake, the default, or follow) and
the `conversation` so far. Outcomes are scored:

  correct        the outcome is the wanted one
  wrong          anything else that is not one of the three below
  ask-on-clear   asked "Did you mean ...?" for a case that wanted local, hermes, drop or do (an
                 ask with the wrong guess, for a case that wanted an ask, is wrong)
  drop-of-real   dropped a case that wanted anything but drop
  bad-do         acted on a case that wanted anything but that do (a sensible request that was
                 rewritten, or a case that was only guessable and should have been asked)

Nothing is written, spoken or started. --dry-run builds every body and prints sizes, sending
nothing."""

import argparse
import importlib.util
import inspect
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import types

ROOT = pathlib.Path(__file__).resolve().parents[2]
RELAY = pathlib.Path("services/iris-voice-relay")
DEFAULT_CASES = pathlib.Path(__file__).resolve().parent / "garbled-cases.jsonl"
DEFAULT_OLD = "origin/perf/fast-prompt-cache"
TIMEOUT_S = 60.0
MUSIC = {
    "playing": 'Music: playing "Some Song" by Some Band.',
    "paused": "Music: paused.",
    "none": "",
}


def load_relay(directory):
    """The relay module in `directory` (a services/iris-voice-relay folder)."""
    path = pathlib.Path(directory) / "iris_voice_relay.py"
    spec = importlib.util.spec_from_file_location(f"relay_{abs(hash(str(path)))}", path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)
    mod.log = lambda *a, **k: None
    return mod


def checkout_of(ref, into):
    """The relay folder of git `ref` unpacked under `into` (the data the aliases link to
    comes with it). The tree stays untouched."""
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", ref, str(RELAY), "libs/iris-intents/data"],
        check=True,
        capture_output=True,
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(into)], input=archive, check=True)
    return pathlib.Path(into) / RELAY


def fast_url():
    """IRIS_FAST_URL from the environment, else that key of ~/.config/iris/env; nothing
    else of the file is looked at."""
    url = os.environ.get("IRIS_FAST_URL")
    if url:
        return url
    try:
        for line in (pathlib.Path.home() / ".config/iris/env").read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "IRIS_FAST_URL":
                return value.strip().strip("'\"")
    except OSError as e:
        print(f"cannot read ~/.config/iris/env: {type(e).__name__}", file=sys.stderr)
    return ""


def read_cases(path):
    cases = []
    for number, line in enumerate(pathlib.Path(path).read_text().splitlines(), 1):
        if line.strip():
            case = json.loads(line)
            missing = {"text", "state", "want"} - set(case)
            if missing:
                raise SystemExit(f"{path}:{number}: missing {sorted(missing)}")
            cases.append(case)
    return cases


def request_for(case):
    origin = case["state"].get("origin", "wake")
    return types.SimpleNamespace(
        text=case["text"],
        origin=origin,
        name_at="first" if origin == "wake" else "",
        weak_busy=lambda: False,
    )


def state_line(case):
    """The lamp and timer lines of the case's state, as the relay words them."""
    state = case["state"]
    lines = []
    if state.get("lamp"):
        lines.append(f"Lamp: {state['lamp']}.")
    if state.get("timers"):
        lines.append(f"Timers: {state['timers']}.")
    return " ".join(lines)


def history_of(case):
    messages = []
    for turn in case["state"].get("conversation", []):
        messages += [
            {"role": "user", "content": turn["you"]},
            {"role": "assistant", "content": turn["iris"]},
        ]
    return messages


def body_for(mod, case):
    """The fast tier's request body for `case` under `mod`'s prompt."""
    music = MUSIC[case["state"].get("music", "none")]
    extra = (
        (state_line(case),)
        if "state" in inspect.signature(mod.fast_input).parameters
        else ()
    )
    return {
        "model": mod.fast_model(),
        "stream": True,
        "max_tokens": mod.FAST_MAX_TOKENS,
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": mod.fast_prompt()},
            *history_of(case),
            {
                "role": "user",
                "content": mod.fast_input(request_for(case), "", music, *extra),
            },
        ],
    }


def ask_model(mod, url, body):
    """The model's whole reply text."""
    deadline = time.monotonic() + TIMEOUT_S
    with mod.fast_post(url, body, TIMEOUT_S) as resp:
        if resp.status != 200:
            raise OSError(f"HTTP {resp.status}")
        return "".join(mod.deltas(resp, deadline))


def local_outcome(mod, case):
    """local:<intent> when the relay's matcher takes `case` before the model, else None."""
    playing = case["state"].get("music") == "playing"
    found = mod.iris_intents.match(case["text"], "wake", lambda: playing)
    return f"local:{found.name}" if found else None


def outcome_of(mod, reply, case):
    """The outcome of the model's `reply`: answer, lookup, hermes, drop, ask:<guess>, or
    local:<intent> for a hermes repair that is one of the commands the relay runs
    itself (Relay.local_repair)."""
    head = reply.lstrip()
    line = head.partition("\n")[0]
    if not head.lstrip(mod.HEADER_FRILLS).startswith("=>"):
        return (
            "answer"
            if head.strip() and not head.upper().startswith("ESCALATE")
            else "hermes"
        )
    route, request = mod.parse_header(line)
    if route == "ask":
        return f"ask:{mod.guess_words(request)}"
    if route == "do" and hasattr(mod, "do_words"):
        return f"do:{mod.do_words(request)}"
    if route == "hermes" and request:
        found = mod.iris_intents.match(mod.squash(request), "wake")
        if found is not None and found.name in mod.REPAIR_LOCAL:
            return f"local:{found.name}"
    return route if route in ("answer", "lookup", "hermes", "drop") else "hermes"


def wanted(mod, case, outcome):
    """True when `outcome` is the one `case` wants."""
    want = case["want"]
    asked, did = outcome.startswith("ask:"), outcome.startswith("do:")
    if want.startswith("do:"):
        return did and want[3:].lower() in outcome[3:].lower()
    if want.startswith("ask:"):
        # while music plays the relay acts on a transport or volume ask at once, so a do of
        # the same reading is as good
        playing = case["state"].get("music") == "playing"
        said = outcome.partition(":")[2].lower()
        return (asked or (did and playing)) and want[4:].lower() in said
    if want.startswith("local:"):
        said = outcome[4:] if asked else outcome[3:] if did else ""
        guess = mod.iris_intents.match(said, "wake", lambda: True) if said else None
        return outcome == want or (guess is not None and f"local:{guess.name}" == want)
    if want == "hermes":
        return outcome in ("answer", "lookup", "hermes")
    return outcome == want


def judge(mod, case, outcome):
    """One of "correct", "wrong", "ask-on-clear", "drop-of-real", "bad-do" for `outcome`."""
    if wanted(mod, case, outcome):
        return "correct"
    if outcome.startswith("do:"):
        return "wrong" if case["want"].startswith("local:") else "bad-do"
    if outcome.startswith("ask:") and not case["want"].startswith("ask:"):
        return "ask-on-clear"
    return "drop-of-real" if outcome == "drop" else "wrong"


def run(mod, url, cases):
    """[(case, outcome, verdict)] for one prompt."""
    results = []
    for case in cases:
        outcome = local_outcome(mod, case)
        if outcome is None:
            try:
                outcome = outcome_of(
                    mod, ask_model(mod, url, body_for(mod, case)), case
                )
            except (OSError, ValueError) as e:
                outcome = f"error:{type(e).__name__}"
        results.append((case, outcome, judge(mod, case, outcome)))
    return results


def dry_run(old_mod, new_mod, cases):
    """Build every body, send none: how many cases the matcher takes and how large each
    prompt is."""
    local = sum(1 for case in cases if local_outcome(new_mod, case))
    for label, mod in (("old", old_mod), ("new", new_mod)):
        bodies = [body_for(mod, case) for case in cases]
        size = len(bodies[0]["messages"][0]["content"]) if bodies else 0
        print(f"{label}: {len(bodies)} bodies, system prompt {size} characters")
    print(f"{local} of {len(cases)} cases are local commands (the model is not asked)")
    return 0


VERDICTS = ("correct", "wrong", "ask-on-clear", "drop-of-real", "bad-do")


def table(old, new):
    lines = [
        f"{'prompt':<10}" + "".join(f"{v:>14}" for v in VERDICTS) + f"{'cases':>8}"
    ]
    for label, results in (("old", old), ("new", new)):
        counts = [sum(1 for *_, v in results if v == verdict) for verdict in VERDICTS]
        lines.append(
            f"{label:<10}" + "".join(f"{c:>14}" for c in counts) + f"{len(results):>8}"
        )
    return "\n".join(lines)


def differences(old, new):
    lines = []
    for (case, old_out, old_v), (_, new_out, new_v) in zip(old, new):
        if (old_out, old_v) != (new_out, new_v):
            lines.append(
                f"  want {case['want']:<22} {case['text']!r}\n"
                f"      old {old_out} [{old_v}]  new {new_out} [{new_v}]"
            )
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cases", default=str(DEFAULT_CASES))
    ap.add_argument(
        "--old-ref",
        default=DEFAULT_OLD,
        help="git ref of the old prompt (default: the one before the ask route)",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="build the bodies, send nothing"
    )
    args = ap.parse_args(argv)
    cases = read_cases(args.cases)
    url = fast_url()
    if not url and not args.dry_run:
        raise SystemExit("no IRIS_FAST_URL in the environment or ~/.config/iris/env")
    with tempfile.TemporaryDirectory(prefix="garbled-eval-") as tmp:
        old_mod = load_relay(checkout_of(args.old_ref, tmp))
        new_mod = load_relay(ROOT / RELAY)
        if args.dry_run:
            return dry_run(old_mod, new_mod, cases)
        old = run(old_mod, url, cases)
        new = run(new_mod, url, cases)
    print(table(old, new))
    diff = differences(old, new)
    if diff:
        print("\ncases where the two prompts differ:\n" + diff)
    return 0


if __name__ == "__main__":
    sys.exit(main())
