"""Runs texts through the Python relay's own text rules and prints what each one answers.

Run by services/iris-relay/tests/phrases_parity.rs, never by hand against the live system:

    python3 -I phrases_probe.py <the relay's folder>

Stdin holds one JSON string per line (a text). For each, one JSON line comes back with the
relay's answers: `split_compound`, whether `COMPOUND_WORD` finds a joining word, `skip_slip`,
`plain_words`, `classify_yes_no`, the number of words `len(text.split())` and whether the filler
check of `new_input` would skip it. The relay loads under the repository's speaker guard (stub
players, a temporary data directory, no Hermes), so nothing here can reach the desk speaker, the
room or the player. Standard library only.
"""

import importlib.util
import json
import pathlib
import re
import sys

RELAY = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(RELAY / "tests"))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: it reads its settings at import

spec = importlib.util.spec_from_file_location(
    "iris_voice_relay", RELAY / "iris_voice_relay.py"
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def filler_only(text):
    """The check `Relay.new_input` makes before it handles a wake or follow session."""
    words = re.sub(r"[^a-z ]", " ", text.lower()).split()
    return not words or all(w in m.FILLER for w in words), len(words)


for line in sys.stdin:
    if not line.strip():
        continue
    text = json.loads(line)
    skipped, filler_words = filler_only(text)
    answer = {
        "compound": m.split_compound(text),
        "compound_word": bool(m.COMPOUND_WORD.search(text)),
        "skip_slip": m.skip_slip(text),
        "plain_words": m.plain_words(text),
        "yes_no": m.classify_yes_no(text),
        "words": len(text.split()),
        "filler_only": skipped,
        "filler_words": filler_words,
    }
    sys.stdout.write(json.dumps(answer, ensure_ascii=True) + "\n")
sys.stdout.flush()
