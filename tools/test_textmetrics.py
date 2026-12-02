"""Run: python3 -I tools/test_textmetrics.py (from the repo root).

Checks `tools/textmetrics.py`, the one place the tools get their text normalisation, edit
distance and number words from, and that `score.py`, `ft.py`, `prep.py` and `cut_lines.py`
use it instead of their own copies. EXPECTED is the output of `voice-eval/score.py` (the
reference) on 51 varied strings before the tools shared a function; the one change is a
superscript digit, which used to raise ValueError and is now an ordinary word.
`asr-finetune` also runs on the training host from a copy of its folder: the last checks
copy it with and without `textmetrics.py` beside it.
"""

import importlib.util
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
import textmetrics

EXPECTED = {
    "": [],
    "   ": [],
    "Hello world": ["hello", "world"],
    "HELLO World": ["hello", "world"],
    "Iris, set a timer!": ["iris", "set", "a", "timer"],
    "Set a 10-minute timer, 25 seconds.": [
        "set",
        "a",
        "ten",
        "minute",
        "timer",
        "twenty",
        "five",
        "seconds",
    ],
    "I have 3 cats": ["i", "have", "three", "cats"],
    "I have 12 cats": ["i", "have", "twelve", "cats"],
    "I have 99 cats and 100 dogs": [
        "i",
        "have",
        "ninety",
        "nine",
        "cats",
        "and",
        "100",
        "dogs",
    ],
    "call 0 or 007": ["call", "zero", "or", "seven"],
    "20 21 30 45": ["twenty", "twenty", "one", "thirty", "forty", "five"],
    "it's fine": ["its", "fine"],
    "don't stop": ["dont", "stop"],
    "Don\u2019t stop": ["dont", "stop"],
    "rock 'n' roll": ["rock", "n", "roll"],
    "'quoted'": ["quoted"],
    "dogs' bones": ["dogs", "bones"],
    "well-known fact": ["well", "known", "fact"],
    "state-of-the-art": ["state", "of", "the", "art"],
    "e-mail me": ["e", "mail", "me"],
    "Wait... what?!": ["wait", "what"],
    "a, b; c: d": ["a", "b", "c", "d"],
    "(laughs) okay": ["laughs", "okay"],
    "okay [wait one second] next song": ["okay", "next", "song"],
    "[pause]": [],
    "Iris (softly) turn it off": ["iris", "softly", "turn", "it", "off"],
    "caf\u00e9 au lait": ["caf\u00e9", "au", "lait"],
    "na\u00efve r\u00e9sum\u00e9": ["na\u00efve", "r\u00e9sum\u00e9"],
    "\u0928\u092e\u0938\u094d\u0924\u0947 Iris": [
        "\u0928\u092e\u0938",
        "\u0924",
        "iris",
    ],
    "gaana thoda dheere karo": ["gaana", "thoda", "dheere", "karo"],
    "A5000 and T3": ["a5000", "and", "t3"],
    "snake_case_word": ["snake", "case", "word"],
    "under_score 5": ["under", "score", "five"],
    "tab\tseparated\nlines": ["tab", "separated", "lines"],
    "MIXED case DIGITS 7 and 77": [
        "mixed",
        "case",
        "digits",
        "seven",
        "and",
        "seventy",
        "seven",
    ],
    "1999": ["1999"],
    "3.5 percent": ["three", "five", "percent"],
    "$20 off": ["twenty", "off"],
    "50% brighter": ["fifty", "brighter"],
    "x2 speed": ["x2", "speed"],
    "\u00b2 squared": ["\u00b2", "squared"],
    "\u0663 arabic digit": ["three", "arabic", "digit"],
    "ONE two THREE": ["one", "two", "three"],
    "  leading and trailing  ": ["leading", "and", "trailing"],
    "emoji \ud83d\ude00 here": ["emoji", "here"],
    "dash \u2013 en and \u2014 em": ["dash", "en", "and", "em"],
    "\u201cquotes\u201d and \u2018single\u2019": ["quotes", "and", "single"],
    "10:30 am": ["ten", "thirty", "am"],
    "mr. smith's 2nd": ["mr", "smiths", "2nd"],
    "I'd 5": ["id", "five"],
    "the end.": ["the", "end"],
}

PAIRS = [
    ([], [], 0),
    ([], ["a"], 1),
    (["a"], [], 1),
    (["a", "b", "c"], ["a", "b", "c"], 0),
    (["a", "b", "c"], ["a", "x", "c"], 1),
    (["set", "a", "timer"], ["said", "a", "timer"], 1),
    (["a", "b"], ["b", "a"], 2),
    (["a"], ["a", "a", "a"], 2),
    (["k", "i", "t", "t", "e", "n"], ["s", "i", "t", "t", "i", "n", "g"], 3),
    (["one", "two"], ["one"], 1),
    (["x", "x", "x", "x", "x"], ["x", "x", "y"], 3),
]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_normalize_matches_the_reference_on_every_string():
    assert len(EXPECTED) >= 40
    for text, want in EXPECTED.items():
        assert textmetrics.normalize(text) == want, (text, textmetrics.normalize(text))


def test_normalize_rules():
    n = textmetrics.normalize
    assert n("Set a 10-minute timer, 25 seconds.") == [
        "set", "a", "ten", "minute", "timer", "twenty", "five", "seconds",
    ]  # fmt: skip
    assert n("Don\u2019t stop") == n("don't stop") == ["dont", "stop"]
    assert n("okay [wait one second] next") == ["okay", "next"]
    assert n("(laughs) okay") == ["laughs", "okay"]  # only [...] is a direction
    assert n("100 and 1999") == ["100", "and", "1999"]  # above 99 stays digits
    assert n("9" * 40) == ["9" * 40]  # no int() of an absurdly long number
    assert n("") == [] and n("  \t\n") == [] and n("[pause]") == []


def test_edit_distance_and_word_errors():
    for a, b, want in PAIRS:
        assert textmetrics.edit_distance(a, b) == want, (a, b)
        assert textmetrics.edit_distance(b, a) == want, (b, a)
    assert textmetrics.edit_distance("kitten", "sitting") == 3  # strings work too
    assert textmetrics.word_errors(["a", "b", "c"], ["a", "x"]) == (2, 3)
    assert textmetrics.word_errors([], ["a"]) == (1, 0)


def test_number_words():
    assert textmetrics.number_words(0) == "zero"
    assert textmetrics.number_words(99) == "ninety nine"
    assert textmetrics.number_words(100) == "100"
    assert textmetrics.spell(1999) == "one thousand nine hundred ninety nine"
    assert textmetrics.spell(40) == "forty" and textmetrics.spell(0) == "zero"
    assert textmetrics.spell(120000) == "one hundred twenty thousand"
    assert len(textmetrics.ONES) == 20 and len(textmetrics.TENS) == 10


def test_every_tool_uses_the_shared_functions():
    score = load("score", "tools/voice-eval/score.py")
    ft = load("ft", "tools/asr-finetune/ft.py")
    prep = load("prep", "tools/asr-finetune/prep.py")
    cl = load("cut_lines", "tools/reading/cut_lines.py")
    assert score.normalize is textmetrics.normalize
    assert score.edit_distance is textmetrics.edit_distance
    assert ft.textmetrics is cl.textmetrics is textmetrics
    assert prep.words_for is textmetrics.spell
    # the same text gives the same words in every tool, and the same character error rate
    assert cl.cer("25 minutes", "twenty five minutes") == 0.0
    assert cl.cer("don't", "dont") == 0.0
    assert cl.cer("", "abc") == 1.0 and cl.cer("abc", "") == 1.0
    assert abs(cl.cer("hello world", "hello word") - 0.1) < 1e-9
    # no tool keeps its own copy of what the module owns
    for path in (
        "tools/voice-eval/score.py",
        "tools/asr-finetune/ft.py",
        "tools/asr-finetune/prep.py",
        "tools/reading/cut_lines.py",
    ):
        source = (ROOT / path).read_text(encoding="utf-8")
        for own in (
            "ONES = [",
            "TENS = [",
            "def edit_distance",
            "def edits(",
            "def norm",
        ):
            assert own not in source, f"{path} defines its own: {own}"


def run_in_copy(folder, expect_ok):
    """`python3 -I prep.py --help` and `ft.py --help` from a copy of asr-finetune."""
    for tool in ("prep.py", "ft.py"):
        done = subprocess.run(
            [sys.executable, "-I", str(folder / tool), "--help"],
            capture_output=True,
            text=True,
            cwd=folder,
            timeout=60,
            check=False,
        )
        if expect_ok:
            assert done.returncode == 0, f"{tool} in a copy: {done.stderr}"
        else:
            assert done.returncode != 0 and "textmetrics" in done.stderr, done.stderr


def test_the_training_host_copy_needs_textmetrics_beside_it():
    with tempfile.TemporaryDirectory(prefix="iris-textmetrics-test-") as tmp:
        copy = pathlib.Path(tmp) / "asr-finetune"
        shutil.copytree(
            TOOLS / "asr-finetune", copy, ignore=shutil.ignore_patterns("__pycache__")
        )
        run_in_copy(copy, expect_ok=False)  # the old way of copying the folder alone
        shutil.copy(TOOLS / "textmetrics.py", copy)
        run_in_copy(copy, expect_ok=True)
        gpu = (TOOLS / "asr-finetune" / "run-gpu.sh").read_text(encoding="utf-8")
        assert "textmetrics.py" in gpu, "run-gpu.sh must check for the copied module"


tests = [
    v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)
]
for t in tests:
    t()
print(f"ok: {len(tests)} tests")
