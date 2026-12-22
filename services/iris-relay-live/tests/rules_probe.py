"""Answers the text rules of the Python relay for the Rust port's parity test.

Run by services/iris-relay-live/tests/rules_parity.rs, never by hand against the live system:

    python3 -I rules_probe.py <the relay's folder>

Stdin holds one JSON object per line, {"op": ..., ...}; one JSON answer per line comes back. The
relay loads under the repository's speaker guard (stub players, a temporary data directory, no
Hermes), so nothing here can reach the speaker, a room or the player. Standard library only.
"""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import sys

RELAY = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(RELAY / "tests"))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: it reads its settings at import

os.environ["IRIS_BRIDGE_LINE"] = "1"  # the guard turns the bridge line off

spec = importlib.util.spec_from_file_location(
    "iris_voice_relay", RELAY / "iris_voice_relay.py"
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
r = m.iris_repair


def chars_to_bytes(text, cut):
    """A cut point's index in the UTF-8 bytes, as Rust counts."""
    return None if cut is None else [len(text[: cut[0]].encode()), cut[1]]


def stall(text, last):
    got = m.after_stall(text, last)
    return {None: "wait", "": "only", True: "none"}.get(got, got)


def repaired(q):
    ctx = r.context(q["terms"], q["history"])
    return m.repaired_text(q["said"], q["request"], q["origin"], ctx)


def prompts(_):
    return {
        "fast": m.fast_prompt(True),
        "plain": m.fast_prompt(False),
        "escalate": m.ESCALATE_PROMPT,
        "instructions": f"{m.INSTRUCTIONS} {m.CONTEXT_NOTE}",
        "now": m.NOW_NOTE.format(now="X"),
        "weak": m.WEAK_NOTE,
        "weak_hermes": m.WEAK_HERMES_NOTE,
        "follow_hermes": m.FOLLOW_HERMES_NOTE,
        "answer_hermes": m.ANSWER_HERMES_NOTE.format(question="Q"),
        "addressed": m.ADDRESSED_NOTE,
        "follow": m.FOLLOW_NOTE,
        "room": m.ROOM_NOTE,
        "background": m.BACKGROUND_NOTE_HEAD,
    }


OPS = {
    "text": lambda q: {
        "speech": m.speech_text(q["text"]),
        "sentences": m.split_sentences(q["text"]),
        "cut": chars_to_bytes(q["text"], m.cut_point(q["text"])),
        "cut_last": chars_to_bytes(q["text"], m.cut_point(q["text"], True)),
        "plain": m.plain_words(q["text"]),
        "work": m.is_work_reply(q["text"]),
        "no_headers": m.without_headers(q["text"]),
        "tail": m.QUESTION_TAIL.sub("", q["text"]),
        "header": m.parse_header_say(q["text"]),
        "stall": stall(q["text"], False),
        "stall_last": stall(q["text"], True),
        "guess": m.guess_words(q["text"]),
        "do": m.do_words(q["text"]),
        "term": r.clean_term(q["text"]),
        "player": r.parse_player(q["text"]),
    },
    "pair": lambda q: {
        "unspoken": m.unspoken(q["b"], q["said"]),
        "same": m.same_words(q["a"], q["b"]),
        "drops": m.only_drops(q["a"], q["b"]),
        "ok": m.repair_ok(q["a"], q["b"]),
        "label": m.label_text_of(q["a"], q["b"]),
        "bridge": m.bridge_line(q["b"], q["a"], ""),
    },
    "repair": repaired,
    "block": lambda q: r.context(q["terms"], []).block,
    "merge": lambda q: r.merge(list(zip(r.SOURCE_CAPS, q["sources"]))),
    "prompts": prompts,
}

for line in sys.stdin:
    if not line.strip():
        continue
    ask = json.loads(line)
    with contextlib.redirect_stdout(io.StringIO()):  # the rules log what they refuse
        answer = OPS[ask["op"]](ask)
    sys.stdout.write(json.dumps(answer) + "\n")
sys.stdout.flush()
