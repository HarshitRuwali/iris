#!/usr/bin/env python3
"""Replays the hand-off corpus against a LIVE Hermes and checks the answers' shape.

    python3 services/iris-voice-relay/tests/handoff_replay.py --live [--corpus FILE] [--out FILE]

Each line of ./handoff_corpus.txt (beside this script) is sent to the Hermes API server as the relay would
send it (the relay's own instructions, a session of its own named iris-voice-test-replay-MS-N,
nothing spoken, nothing posted). The reply is the run's message text; the helper start is a
`terminal` tool.started event whose command names `bg_task.py start`. The pairs go to
--out as JSON (default handoff-replay.json in the current directory) and through
handoff_check.py, whose exit status this script returns.

Refuses to run without --live. A request that starts a helper REALLY starts one: a Hermes
run on the model the skill picks, with a terminal, the A2A tools and the T3 Code tools.
Run it with someone at the desk, and stop leftovers with
`python3 ~/.hermes/skills/iris-background/bg_task.py cancel JOB_ID` (`list` shows them).
The run reads the API key from ~/.hermes/.env; it is never printed.
"""

import argparse
import importlib.util
import json
import pathlib
import queue
import re
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
RELAY = HERE.parent
CORPUS = HERE / "handoff_corpus.txt"
RUN_TIMEOUT_S = 300
# The command `bg_task.py start`, not any command that mentions both words.
BG_START = re.compile(r"bg_task\.py[ \t]+start(?=[ \t]|$)")


def load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def requests_in(path: pathlib.Path) -> list[str]:
    """The corpus lines: no blanks, no # comments."""
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def starts_helper(event: dict) -> bool:
    """True for the tool.started event of `bg_task.py start` run through the terminal."""
    if event.get("event") != "tool.started":
        return False
    tool = event.get("tool") or event.get("tool_name")
    preview = str(event.get("preview") or "")
    return tool == "terminal" and BG_START.search(preview) is not None


def collect(events) -> dict:
    """The reply text and whether a helper started, from a run's events in order."""
    reply, started, output = [], False, ""
    for event in events:
        started = started or starts_helper(event)
        if event.get("event") == "message.delta":
            reply.append(str(event.get("delta", event.get("text")) or ""))
        elif event.get("event") == "run.completed":
            output = str(event.get("output") or "")
    return {"reply": ("".join(reply) or output).strip(), "started_helper": started}


def run_events(relay, run_id: str, ends: tuple):
    """The events of one run, until it ends or the stream closes."""
    events = queue.Queue()
    relay.threading.Thread(
        target=relay.read_events, args=(run_id, events), daemon=True
    ).start()
    while True:
        try:
            event = events.get(timeout=RUN_TIMEOUT_S)
        except queue.Empty:
            return
        if event.get("event") == "relay.stream_closed":
            return
        yield event
        if event.get("event") in ends:
            return


def replay(relay, requests: list[str]) -> list[dict]:
    """Send each request as a run of its own; one {"request", "reply", "started_helper"}
    entry per request."""
    entries = []
    stamp = int(time.time() * 1000)  # a second run starts with no history of the first
    for number, request in enumerate(requests, 1):
        body = {
            "input": request,
            "instructions": relay.instructions(),
            "session_id": f"iris-voice-test-replay-{stamp}-{number}",
        }
        run_id = relay.api("POST", "/v1/runs", body)["run_id"]
        entry = collect(run_events(relay, run_id, relay.END_EVENTS))
        print(f"{number}/{len(requests)} {request}", flush=True)
        entries.append({"request": request, **entry})
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--live", action="store_true", help="really run against Hermes")
    parser.add_argument("--corpus", type=pathlib.Path, default=CORPUS)
    parser.add_argument(
        "--out", type=pathlib.Path, default=pathlib.Path("handoff-replay.json")
    )
    args = parser.parse_args(argv)
    requests = requests_in(args.corpus)
    if not args.live:
        print(
            f"refusing to run: this sends {len(requests)} requests to the live Hermes, and each "
            "one that starts a helper really starts a Hermes run that can act (A2A calls, "
            "shell commands). Run it with someone at the desk, with --live.",
            file=sys.stderr,
        )
        return 2
    relay = load(RELAY / "iris_voice_relay.py")
    entries = replay(relay, requests)
    args.out.write_text(json.dumps(entries, indent=1, ensure_ascii=False) + "\n")
    print(
        f"wrote {args.out}; stop any helpers it started (bg_task.py list, then cancel)"
    )
    return load(RELAY / "handoff_check.py").main(["--json", str(args.out)])


if __name__ == "__main__":
    sys.exit(main())
