#!/usr/bin/env python3
"""Choose the fine-tune setting to keep, from the scores ft.py eval wrote.

  python3 -I choose.py <run dir>     prints the chosen config name, or "none"

Reads <run dir>/base.json and one <name>.json per config (single lower-case letter). A config
is eligible only when, against the untuned base model scored the same way:

  - its bench WER is at most 0.5 points above the base's (everyday clips, consensus labels);
  - on the held-out room clips (part `room-dev`, labelled by the live recogniser), it writes
    the name "Iris" where the label has none on at most ROOM_SLACK more clips than the base,
    and writes text where the label is empty on at most ROOM_SLACK more clips than the base.
    (The first fine-tune passed the reading test and then wrote "iris iris iris" on noise;
    these two counts are what catches that before anything is exported.)

Among eligible configs whose dev WER (held-out reading script) is below the base's, the
lowest dev WER wins. When the scores have no `room-dev` part (a stage without room clips) the
room rule is skipped, which is the rule run-gpu.sh used before.
"""

import json
import pathlib
import re
import sys

BENCH_SLACK = 0.5
ROOM_SLACK = 2
NAME = re.compile(r"\biris\b", re.IGNORECASE)


def room_counts(result):
    """(clips where the hypothesis has the name and the label not, clips where the label is
    empty and the hypothesis is not), or None without a room-dev part."""
    part = result.get("room-dev")
    if not part:
        return None
    extra_name = sum(
        1 for p in part["per"] if NAME.search(p["hyp"]) and not NAME.search(p["ref"])
    )
    invented = sum(1 for p in part["per"] if not p["ref"].strip() and p["hyp"].strip())
    return extra_name, invented


def eligible(base, r):
    if r["bench"]["wer"]["all"] > base["bench"]["wer"]["all"] + BENCH_SLACK:
        return False
    b, c = room_counts(base), room_counts(r)
    if b is None or c is None:
        return True
    return c[0] <= b[0] + ROOM_SLACK and c[1] <= b[1] + ROOM_SLACK


def choose(run):
    run = pathlib.Path(run)
    base = json.loads((run / "base.json").read_text())
    best = None
    for p in sorted(run.glob("[a-z].json")):
        r = json.loads(p.read_text())
        dev = r["dev"]["wer"]["all"]
        if not eligible(base, r) or dev >= base["dev"]["wer"]["all"]:
            continue
        if best is None or dev < best[1]:
            best = (p.stem, dev)
    return best[0] if best else "none"


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: choose.py <run dir>")
    print(choose(sys.argv[1]))
