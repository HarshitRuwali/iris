#!/usr/bin/env python3
"""Checks the shape of Iris's answer to a "look into it" request (the one-turn hand-off).

    handoff_check.py replies.txt          # one reply per line
    handoff_check.py --json replies.json  # a list of {"request", "reply", "started_helper"}

A good answer is exactly one sentence that says when or where the result comes ("I'll tell
you", "in the voice notes room", "to the voice notes room", "in the work room", "in this thread",
"in Homelab Alerts"; a bare "the room" is not enough), holds no "if", "but", "not sure" or question
mark, and comes with a recorded helper start (the iris-background skill's `bg_task.py start`
ran in the same turn). A plain-text file has no helper record, so that check is skipped and
said so; in a JSON entry `started_helper` must be the JSON value true.

Prints one PASS or FAIL line per reply, then a total. Exit status 0 when every reply
passes, 1 when any fails, 2 for a file that cannot be read. Standard library only.
./tests/handoff_replay.py makes the JSON file from a live Hermes (see docs/voice-loop.md).
"""

import argparse
import json
import re
import sys

SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
CONDITION = re.compile(r"\b(if|but)\b|\bnot sure\b", re.IGNORECASE)
# A promise with a destination or a time, not just a noun: "check the room lights" is not one.
DESTINATION = re.compile(
    r"\b(?:in|to) (?:the )?(?:(?:voice notes|homelab alerts)(?: room)?|work room)\b"
    r"|\bin this thread\b|\bI(?:'ll| will) tell you\b",
    re.IGNORECASE,
)


def sentences(text: str) -> list[str]:
    """The sentences of a reply, split after . ! or ? followed by a space."""
    return [part for part in SENTENCE_END.split(" ".join(text.split())) if part]


def check_reply(reply: str, started_helper: bool | None) -> list[str]:
    """What is wrong with one reply; an empty list when it is good. `started_helper` is
    None when no helper record exists (that check is skipped)."""
    problems = []
    reply = " ".join(reply.split())
    count = len(sentences(reply))
    if count != 1:
        problems.append(f"{count} sentences, want exactly 1")
    word = CONDITION.search(reply)
    if word:
        problems.append(f"holds a condition: {word.group(0)!r}")
    if "?" in reply:
        problems.append("holds a question")
    if not DESTINATION.search(reply):
        problems.append("names no destination for the result")
    if started_helper is not None and started_helper is not True:
        problems.append("no helper was started")
    return problems


def load_entries(path: str, as_json: bool) -> list[dict]:
    """The file as a list of {"request", "reply", "started_helper"} entries."""
    with open(path, encoding="utf-8") as f:
        if as_json:
            data = json.load(f)
        else:
            data = [
                {"reply": line, "started_helper": None}
                for line in f.read().splitlines()
                if line.strip()
            ]
    if not isinstance(data, list) or not all(isinstance(e, dict) for e in data):
        raise ValueError("expected a list of objects")
    if as_json:  # only the JSON value true counts: "false", 1 and null are not a start
        data = [{**e, "started_helper": e.get("started_helper") is True} for e in data]
    return data


def entry_problems(entry: dict) -> list[str]:
    reply = entry.get("reply")
    if not isinstance(reply, str):
        return ["no reply text"]
    return check_reply(reply, entry.get("started_helper"))


def report(entries: list[dict], out=sys.stdout) -> int:
    """Print the verdicts; the number of failing entries."""
    failing = 0
    for entry in entries:
        problems = entry_problems(entry)
        failing += bool(problems)
        label = entry.get("request") or entry.get("reply") or ""
        verdict = "FAIL " + "; ".join(problems) if problems else "PASS"
        print(f"{verdict} | {str(label)[:70]}", file=out)
    skipped = sum(1 for e in entries if e.get("started_helper") is None)
    if skipped:
        print(f"helper start not checked for {skipped} replies (no record)", file=out)
    print(f"{len(entries) - failing} of {len(entries)} replies pass", file=out)
    return failing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("file", help="the replies: one per line, or JSON with --json")
    parser.add_argument(
        "--json", action="store_true", help="the file is a JSON list of entries"
    )
    args = parser.parse_args(argv)
    try:
        entries = load_entries(args.file, args.json)
    except (OSError, ValueError) as exc:
        print(f"cannot read {args.file}: {exc}", file=sys.stderr)
        return 2
    return 1 if report(entries) else 0


if __name__ == "__main__":
    sys.exit(main())
