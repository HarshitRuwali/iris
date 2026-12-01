"""Run: python3 -I tools/test_text_characterisation.py (from the repo root).

Characterisation of how the three tools handle text BEFORE they share one implementation:
`voice-eval/score.py` (words, edit_distance), `asr-finetune/ft.py` (norm, edits) and
`reading/cut_lines.py` (norm_words, the alignment behind cer). The recorded outputs are in
`tools/text-characterisation.json`; this test fails when any tool's output changes, so a
change to the text handling shows up as a diff of that file instead of a silent shift in the
error rates. The tools disagree on most strings with numbers, apostrophes, brackets or
non-ASCII letters, so their word error rates are not comparable until they share a function.
"""

import importlib.util
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "voice-eval"))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cl = load("cut_lines", "tools/reading/cut_lines.py")
ft = load("ft", "tools/asr-finetune/ft.py")
import score

STRINGS = [
    "",
    "   ",
    "Hello world",
    "HELLO World",
    "Iris, set a timer!",
    "Set a 10-minute timer, 25 seconds.",
    "I have 3 cats",
    "I have 12 cats",
    "I have 99 cats and 100 dogs",
    "call 0 or 007",
    "20 21 30 45",
    "it's fine",
    "don't stop",
    "Don’t stop",
    "rock 'n' roll",
    "'quoted'",
    "dogs' bones",
    "well-known fact",
    "state-of-the-art",
    "e-mail me",
    "Wait... what?!",
    "a, b; c: d",
    "(laughs) okay",
    "okay [wait one second] next song",
    "[pause]",
    "Iris (softly) turn it off",
    "café au lait",
    "naïve résumé",
    "नमस्ते Iris",
    "gaana thoda dheere karo",
    "A5000 and T3",
    "snake_case_word",
    "under_score 5",
    "tab\tseparated\nlines",
    "MIXED case DIGITS 7 and 77",
    "1999",
    "3.5 percent",
    "$20 off",
    "50% brighter",
    "x2 speed",
    "² squared",
    "٣ arabic digit",
    "ONE two THREE",
    "  leading and trailing  ",
    "emoji \U0001f600 here",
    "dash – en and — em",
    "“quotes” and ‘single’",
    "10:30 am",
    "mr. smith's 2nd",
    "I'd 5",
    "the end.",
]
PAIRS = [
    ([], []),
    ([], ["a"]),
    (["a"], []),
    (["a", "b", "c"], ["a", "b", "c"]),
    (["a", "b", "c"], ["a", "x", "c"]),
    (["set", "a", "timer"], ["said", "a", "timer"]),
    (["a", "b"], ["b", "a"]),
    (["a"], ["a", "a", "a"]),
    (list("kitten"), list("sitting")),
    (["one", "two"], ["one"]),
    (["x"] * 5, ["x"] * 2 + ["y"]),
]
TEXT_PAIRS = [
    ("hello world", "hello word"),
    ("", "abc"),
    ("abc", ""),
    ("Set a timer", "set a timer"),
    ("don't", "dont"),
    ("25 minutes", "twenty five minutes"),
    ("kitten", "sitting"),
]


def safe(fn, *args):
    try:
        return fn(*args)
    except (
        ValueError,
        TypeError,
    ) as e:  # recorded as data: score.words raises on a superscript digit
        return "raises " + type(e).__name__


def current():
    return {
        "norm": {
            s: {
                "score": safe(score.words, s),
                "ft": safe(ft.norm, s),
                "cut_lines": safe(cl.norm_words, s),
            }
            for s in STRINGS
        },
        "dist": [
            {
                "a": a,
                "b": b,
                "score": score.edit_distance(a, b),
                "ft": ft.edits(a, b),
                "cut_lines": sum(
                    1
                    for i, j in cl.align(a, b)
                    if i is None or j is None or a[i] != b[j]
                ),
            }
            for a, b in PAIRS
        ],
        "cer": [{"a": a, "b": b, "cut_lines": cl.cer(a, b)} for a, b in TEXT_PAIRS],
    }


want = json.loads((ROOT / "tools" / "text-characterisation.json").read_text("utf-8"))
got = current()
assert len(STRINGS) >= 40, len(STRINGS)
for part in want:
    assert got[part] == want[part], (
        f"{part} differs from tools/text-characterisation.json"
    )
disagree = [
    s for s, v in got["norm"].items() if not v["score"] == v["ft"] == v["cut_lines"]
]
print(f"ok: {len(STRINGS)} strings recorded, the tools disagree on {len(disagree)}")
