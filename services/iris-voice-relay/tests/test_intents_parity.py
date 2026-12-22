"""Run: python3 -I services/iris-voice-relay/tests/test_intents_parity.py (from the repo root).

Parity of the two matchers: the Python relay's `iris_intents` and the Rust grammar of
libs/iris-intents, which will replace it. The same requests go to both and every answer must be
equal, field by field: the intent's name, its arguments (an argument that took no part in the
match is null) and the text it matched. A request is a plain match (`match`: text, origin,
playing) or one of the other questions the relay asks of the module (`heard_command`,
`context_match`, `short_unmatched`, `listener_intent`, `normalize`, `alias`, `duration_seconds`,
`call_minutes`).

The corpus is generated, with a fixed seed: every row of the shared fixture; every intent pattern
of the Python module expanded over its alternations (read from the compiled regexes, so a new
pattern is covered the day it is written); every alias and bent phrase crossed with lead and
trail words; near misses (a word dropped, two swapped, a letter off by one edit); all four
origins and playing or not; random recombinations of the grammar's words; case, punctuation,
spacing, apostrophes and unicode; lamp mishearings and the follow-ups in each focus; the
bent phrases as a session without a wake phrase hears them (the media word must be in what was
said, not in the command it stands for); every alias key written where its replacement belongs,
alone and in pairs (the table is applied twice); reminders whose text holds alias words; the
plural lamp word; the listener's intents with valid and invalid arguments; a learned-aliases
file; an alias table of its own (with a chain of three, so a third pass would show) and one with
no rows; and `normalize` on a text built around every assigned code point, which pins down the
Python `\\w` the "what's" rule depends on.

The Rust command is found through $IRIS_INTENTS_MATCH, else the newest `iris-intents-match` in
`debug/` or `release/` of $CARGO_TARGET_DIR or of the repository's `target/`. When there is
none (CI's Python job builds no Rust) the test prints why and exits 0: CI's rust job builds the
command and runs this test after `cargo test`. Standard library only, apart from the private
`re._parser` that reads the patterns; the learned-aliases and alias files are in a temporary
directory and the real data directory is never read.
"""

import importlib.util
import itertools
import json
import os
import pathlib
import random
import re
import re._parser as sre_parser
import subprocess
import sys
import tempfile
import time
import unicodedata

HERE = pathlib.Path(__file__).resolve().parent
RELAY = HERE.parent
REPO = HERE.parents[2]
FIXTURE = REPO / "libs" / "iris-intents" / "tests" / "fixtures" / "cases.json"
MIN_CASES = 50_000
# The limit catches a slowdown by a large factor (a pattern that went exponential), not a
# slower machine (a shared CI machine took 75 s for a run that passed).
MAX_SECONDS = 150
ORIGINS = ("wake", "follow", "armed", "heard")
SUBJECTS = ("lamp", "music", "timer")
STEPS = (
    None,
    "volume_up",
    "volume_down",
    "next",
    "previous",
    "lamp_brighter",
    "lamp_dimmer",
)
LEADS = (
    "",
    "hey iris ",
    "okay iris, ",
    "can you ",
    "could you please ",
    "iris ",
    "friday, ",
    "um uh ",
    "so just ",
)
TRAILS = ("", " please", " for me", " iris", " please iris", " for me please", ".", "?")
# what a `.` of a pattern is filled with
FILL = (
    "x",
    "bohemian rhapsody",
    "love story by queen",
    "my playlist",
    "the next song",
    "call mom",
    "spotify",
    "it again",
    "some jazz",
    "something",
    "more",
    "music",
    "songs",
    "this",
    "my song",
    "the last one",
    "previous",
    "radio",
    "liked songs",
    "artist x",
    "x on spotify",
    "x on my spotify on the desk speaker",
    "x in spotify in spotify",
)
DIGITS = ("0", "5", "12", "40", "05", "99", "100", "101", "007", "999", "1000")
EXOTIC = (
    "\u00e9",
    "\u0345",
    "\u200b",
    "\u3000",
    "\uff14\uff10",
    "\u0664\u0660",
    "\u212a",
    "\u0130",
    "\u00df",
    "\u65e5\u672c",
    "\U0001f600",
    "\ufeff",
    "\u2019",
    "\u2018",
    "\u00a0",
    "\u01c5",
    "\u0301",
)
CAP = 6000  # variants of one pattern node kept
PER_PATTERN = 120  # texts kept of one pattern's variants

rng = random.Random(20261202)


def find_rust_command():
    """The Rust command to compare with, or None."""
    given = os.environ.get("IRIS_INTENTS_MATCH")
    if given:
        return pathlib.Path(given) if os.access(given, os.X_OK) else None
    targets = [pathlib.Path(t) for t in (os.environ.get("CARGO_TARGET_DIR"),) if t]
    found = [
        t / kind / "iris-intents-match"
        for t in (*targets, REPO / "target")
        for kind in ("debug", "release")
        if os.access(t / kind / "iris-intents-match", os.X_OK)
    ]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


def load_intents():
    """The Python matcher, with a data directory of its own so the real one is never read."""
    spec = importlib.util.spec_from_file_location(
        "iris_intents", RELAY / "iris_intents.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---- reading the patterns ---------------------------------------------------------------------


def dedupe(items):
    return list(dict.fromkeys(items))


def in_choices(items):
    """A few members of a character class: the ends, the middle, a digit for \\d."""
    if any(op.name == "NEGATE" for op, _ in items):
        return ["x"]
    chars = []
    for op, av in items:
        if op.name == "LITERAL":
            chars.append(chr(av))
        elif op.name == "RANGE":
            chars += [chr(av[0]), chr(av[1]), chr((av[0] + av[1]) // 2)]
        elif op.name == "CATEGORY":
            chars += list("059") if av.name == "CATEGORY_DIGIT" else ["a"]
    return sorted(set(chars)) or ["x"]


def combine(parts, options):
    """Every part followed by every option; a random sample when that is too many."""
    if len(parts) * len(options) <= CAP:
        return [a + b for a in parts for b in options]
    return [rng.choice(parts) + rng.choice(options) for _ in range(CAP)]


def seq_variants(sub):
    parts = [""]
    for op, av in sub:
        parts = combine(parts, node_variants(op, av))
    return dedupe(parts)


def repeat_variants(av):
    lo, hi, sub = av
    members = list(sub)
    only = members[0] if len(members) == 1 else None
    if only is not None and only[0].name == "ANY":
        return list(FILL) + ([""] if lo == 0 else [])
    if only is not None and only[0].name == "IN" and "CATEGORY_DIGIT" in str(only[1]):
        return list(DIGITS)
    base = seq_variants(sub)
    out = []
    for n in range(lo, min(hi, lo + 3) + 1):
        acc = [""]
        for _ in range(n):
            acc = combine(acc, base)
        out += acc
    return dedupe(out)


def node_variants(op, av):
    kind = op.name
    if kind == "LITERAL":
        return [chr(av)]
    if kind == "ANY":
        return list(FILL)
    if kind == "IN":
        return in_choices(av)
    if kind == "BRANCH":
        return dedupe(v for sub in av[1] for v in seq_variants(sub))
    if kind == "SUBPATTERN":
        return seq_variants(av[3])
    if kind in ("MAX_REPEAT", "MIN_REPEAT"):
        return repeat_variants(av)
    return [""]  # a boundary or a lookahead: nothing to write


def expand(pattern):
    """Texts the regex `pattern` can match (lookaheads ignored, so a few it refuses too), every
    alternation taken; a sample of PER_PATTERN when there are more."""
    texts = seq_variants(sre_parser.parse(pattern))
    return texts if len(texts) <= PER_PATTERN else rng.sample(texts, PER_PATTERN)


def pattern_sources(intents):
    """Every regex of the module that reads an utterance, by what it is for."""
    rows = {
        "intent": [p.pattern for _, ps, _ in intents.INTENTS for p in ps],
        "lamp-extra": [p.pattern for _, ps in intents.LAMP_EXTRA for p in ps],
        "context": [p.pattern for r in intents.CONTEXT_ROWS for p in r.patterns],
        "stop": [intents.STOP.pattern, intents.REPEAT_ASK.pattern],
        "bent": [p.pattern for p, _ in intents.ALIASES.bent],
    }
    return rows


# ---- changing a text --------------------------------------------------------------------------


def one_edit(word):
    """`word` with one letter changed, dropped, added or swapped with its neighbour."""
    if not word:
        return word
    i = rng.randrange(len(word))
    letter = rng.choice("abcdefghijklmnopqrstuvwxyz")
    kind = rng.randrange(4)
    if kind == 0:
        return word[:i] + letter + word[i + 1 :]
    if kind == 1:
        return word[:i] + word[i + 1 :]
    if kind == 2:
        return word[:i] + letter + word[i:]
    return word[:i] + word[i + 1 : i + 2] + word[i : i + 1] + word[i + 2 :]


def near_miss(text):
    """`text` with a word dropped, two swapped or a word off by one edit."""
    words = text.split()
    if len(words) < 2:
        return one_edit(text)
    i = rng.randrange(len(words) - 1)
    kind = rng.randrange(3)
    if kind == 0:
        return " ".join(words[:i] + words[i + 1 :])
    if kind == 1:
        words[i], words[i + 1] = words[i + 1], words[i]
        return " ".join(words)
    words[i] = one_edit(words[i])
    return " ".join(words)


def decorate(text):
    """`text` as it may be said and written: wake words, case, punctuation, spacing."""
    out = rng.choice(LEADS) + text + rng.choice(TRAILS)
    kind = rng.randrange(8)
    if kind == 0:
        out = out.upper()
    elif kind == 1:
        out = out.title()
    elif kind == 2:
        out = out.replace(" ", ",  ", 1)
    elif kind == 3:
        out = out.replace(" ", "\t", 1)
    elif kind == 4:
        out = out.replace("'", "\u2019").replace("whats", "what\u2019s")
    elif kind == 5:
        out = out.replace(" percent", "%", 1)
    elif kind == 6:
        out = out.replace(" ", rng.choice(EXOTIC), 1)
    return out


def with_lamp_slips(text):
    """`text` with the words of a lamp phrase misheard the way the recogniser does."""
    out = text.replace("lamp", rng.choice(("lamb", "lump", "lamps", "lamp")))
    out = out.replace(" mode", rng.choice((" more", " mode")))
    out = re.sub(r"\bchill\b", rng.choice(("chilly", "chilled", "shill", "chill")), out)
    words = out.split()
    if words:
        i = rng.randrange(len(words))
        words[i] = one_edit(words[i]) if rng.random() < 0.5 else words[i]
    return " ".join(words)


# ---- the corpus -------------------------------------------------------------------------------


class Corpus:
    """Requests by group, for one alias table and one learned file."""

    def __init__(self, name, cli=()):
        self.name = name
        self.cli = list(cli)
        self.groups = {}

    def add(self, group, **request):
        self.groups.setdefault(group, []).append(request)

    def match(self, group, text, origin="wake", playing=False):
        self.add(
            group, text=text, origin=origin, playing=playing, probe=rng.random() < 0.5
        )

    def count(self):
        return sum(len(v) for v in self.groups.values())


def fixture_cases(corpus):
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for row in data["cases"]:
        corpus.match(
            "fixture", row["text"], row.get("origin", "wake"), row.get("playing", False)
        )
    for row in data["aliases"]:
        corpus.add("fixture", op="alias", text=row["text"])
    for row in data["heard"]:
        for playing in (False, True):
            for in_context in (False, True):
                corpus.add(
                    "fixture",
                    op="heard",
                    text=row["text"],
                    playing=playing,
                    in_context=in_context,
                )
    for row in data["context"]:
        corpus.add(
            "fixture",
            op="context",
            text=row["text"],
            origin=row.get("origin", "wake"),
            subject=row["subject"],
            lamp_party=row.get("lamp_party", False),
            last_step=row.get("last_step"),
        )
    return [r["text"] for r in data["cases"]]


def expansions(intents):
    """The texts of every pattern, with the kind of pattern each came from."""
    out = {}
    for kind, patterns in pattern_sources(intents).items():
        out[kind] = dedupe(t for p in patterns for t in expand(p))
    return out


def everywhere(corpus, group, text):
    """`text` for every origin, playing or not."""
    for origin in ORIGINS:
        corpus.match(group, text, origin, rng.random() < 0.5)


def match_cases(corpus, texts, fixture_texts):
    base = dedupe(texts["intent"] + texts["lamp-extra"] + texts["bent"] + fixture_texts)
    for text in base:
        everywhere(corpus, "expanded", text)
    for text in rng.sample(base, min(len(base), 6000)):
        everywhere(corpus, "decorated", decorate(text))
        corpus.match("near", near_miss(text), rng.choice(ORIGINS), rng.random() < 0.5)
        corpus.match(
            "near", near_miss(decorate(text)), rng.choice(ORIGINS), rng.random() < 0.5
        )
        corpus.match(
            "lamp-slips", with_lamp_slips(text), rng.choice(ORIGINS), rng.random() < 0.5
        )
        corpus.match("lamp-slips", with_lamp_slips(decorate(text)), "wake")
    return base


def vocabulary(texts):
    words = {w for kind in texts.values() for t in kind for w in t.split()}
    return sorted(words)


def random_cases(corpus, words, base):
    for _ in range(6000):
        text = " ".join(rng.choice(words) for _ in range(rng.randint(1, 9)))
        corpus.match("random", text, rng.choice(ORIGINS), rng.random() < 0.5)
    for text in rng.sample(base, min(len(base), 3000)):
        parts = text.split()
        if parts:
            parts[rng.randrange(len(parts))] = rng.choice(words)
            corpus.match(
                "random", " ".join(parts), rng.choice(ORIGINS), rng.random() < 0.5
            )


def odd_text_cases(corpus, base):
    for text in (
        "",
        " ",
        "   ",
        "\n",
        "\t",
        "'",
        "''",
        "%",
        "%%",
        "what's",
        "whats",
        "what'",
        "iris",
        "hey iris,",
    ):
        everywhere(corpus, "odd", text)
    for text in (
        "9whats9",
        "_whats_",
        "'whats'",
        "-what's-",
        "what's's",
        "whatss",
        "what'ss",
        "w hats",
    ):
        everywhere(corpus, "odd", text)
    for text in rng.sample(base, min(len(base), 1500)):
        for exotic in rng.sample(EXOTIC, 3):
            words = text.split(" ")
            words.insert(rng.randrange(len(words) + 1), exotic)
            corpus.match(
                "unicode", " ".join(words), rng.choice(ORIGINS), rng.random() < 0.5
            )
            corpus.match("unicode", text.replace(" ", exotic, 1), "wake", False)
    for text in (
        "what's playing",
        "WHAT'S the time",
        "whats the date",
        "what\u2019s the time",
        "x'what's the time",
    ):
        corpus.match("odd", text, "wake")
        corpus.add("odd", op="normalize", text=text)


def alias_cases(corpus, intents, base):
    """Every alias key and bent phrase in a command, between lead and trail words."""
    table = intents.ALIASES.table
    templates = [t for t in base if "lamp" in t.split() or "spotify" in t.split()]
    for key in table:
        for _ in range(60):
            template = rng.choice(templates)
            word = "lamp" if "lamp" in template.split() else "spotify"
            text = (
                rng.choice(LEADS) + template.replace(word, key, 1) + rng.choice(TRAILS)
            )
            corpus.match("alias", text, rng.choice(ORIGINS), rng.random() < 0.5)
        for text in (
            key,
            f"{key} {key}",
            f"play {key}",
            f"play {key} by {key}",
            f"x{key}",
            f"{key}x",
        ):
            everywhere(corpus, "alias", text)
        corpus.add("alias", op="alias", text=f"the {key}, {key.upper()} {key}s")
    for text in (
        "lamb lamb",
        "lump",
        "laps",
        "party more",
        "swapy five five",
        "swapy fivee",
        "h r c h r c",
    ):
        everywhere(corpus, "alias", text)


def heard_cases(corpus, base):
    for text in rng.sample(base, min(len(base), 2500)):
        for said in (text, decorate(text)):
            corpus.add(
                "heard",
                op="heard",
                text=said,
                playing=rng.random() < 0.5,
                in_context=rng.random() < 0.5,
            )


def bent_said(entry):
    """What the recogniser may write for one `bent` entry of the alias file: each sound it
    heard with each bare ending, and with every object, with and without a determiner, "all"
    and a tail."""
    out = []
    for heard in entry["heard"]:
        out += [f"{heard} {bare}" for bare in entry["bare"]]
        shapes = itertools.product(
            ("", "all "),
            ("", *(f"{d} " for d in entry["determiners"])),
            entry["objects"],
            ("", *(f" {t}" for t in entry["tails"])),
        )
        out += [f"{heard} {a}{d}{o}{t}" for a, d, o, t in shapes]
    return out


def bent_heard_cases(corpus, texts):
    """The bent phrases as a session without a wake phrase hears them: `match` and
    `heard_command`, with the music playing or not. "or all" is the command "pause the music"
    and is dropped (the media word is not in what was said); "or the songs" has its own."""
    entries = json.loads((RELAY / "aliases.json").read_text(encoding="utf-8"))["bent"]
    phrases = dedupe(texts["bent"] + [s for e in entries for s in bent_said(e)])
    leads = ("", "yeah ", "it is ", "okay iris, ")
    for text in phrases:
        said = rng.choice(leads) + text
        for variant, origin, playing in itertools.product(
            (text, said), ("heard", "armed"), (False, True)
        ):
            corpus.match("bent-heard", variant, origin, playing)
        for playing in (False, True):
            corpus.add("bent-heard", op="heard", text=text, playing=playing)
            corpus.add("bent-heard", op="heard", text=said, playing=playing)
    for text in rng.sample(phrases, min(len(phrases), 1500)):
        for playing in (False, True):
            corpus.add("bent-heard", op="heard", text=decorate(text), playing=playing)


def reverse_alias_cases(corpus, intents, base):
    """Every phrase of the grammar with a replacement of the table written the way the
    recogniser writes it (the key where the value was), for every origin and as a heard
    command: "pause sponifier" is "pause spotify" and its media word is not one that was said."""
    for key, value in intents.ALIASES.table.items():
        word = re.compile(rf"\b{re.escape(value)}\b")
        templates = [t for t in base if word.search(t)]
        for template in rng.sample(templates, min(len(templates), 150)):
            text = word.sub(key, template, count=1)
            everywhere(corpus, "alias-reverse", text)
            for playing in (False, True):
                corpus.add("alias-reverse", op="heard", text=text, playing=playing)


def alias_chain_cases(corpus, intents):
    """The keys of the table in pairs and in random runs, so the second pass of `alias` has
    text the first made to work on ("chilly more" is "chill more", then "chill mode"), and a
    third pass, which is never made, would show."""
    keys = list(intents.ALIASES.table)
    for pair in itertools.product(keys, repeat=2):
        text = " ".join(pair)
        corpus.add("alias-chain", op="alias", text=text)
        corpus.match("alias-chain", f"change the lamp to {text}", "wake")
        corpus.match("alias-chain", text, rng.choice(ORIGINS), rng.random() < 0.5)
    for _ in range(3000):
        words = rng.choices(
            [*keys, "more", "mode", "the", "lamp", "chill"], k=rng.randint(2, 5)
        )
        text = " ".join(words)
        corpus.add("alias-chain", op="alias", text=text)
        corpus.match("alias-chain", text, rng.choice(ORIGINS), rng.random() < 0.5)
        corpus.add("alias-chain", op="heard", text=text, playing=rng.random() < 0.5)


# what a reminder may be about: words the table would rewrite in a command, and plain ones
REMINDER_WHAT = (
    "feed the lamb",
    "call lump",
    "book party more",
    "turn on the lamb",
    "chilly",
    "chilled more",
    "play lamb of god",
    "water the h r c plants",
    "ask our dia",
    "open the laps",
    "swapy five",
    "pause the music",
    "x",
)
REMINDER_WHEN = ("5 minutes", "an hour", "half an hour", "twenty seconds", "1 minute")
REMINDER_FRAMES = (
    "remind me in {when} to {what}",
    "remind me to {what} in {when}",
    "in {when} remind me to {what}",
    "set a timer for {when}",
)


def reminder_cases(corpus):
    """Reminders whose text holds alias words: what a reminder is about is free text, taken
    from the words as heard, like a song name."""
    for frame, when, what in itertools.product(
        REMINDER_FRAMES, REMINDER_WHEN, REMINDER_WHAT
    ):
        text = frame.format(when=when, what=what)
        everywhere(corpus, "reminder", text)
        corpus.match("reminder", decorate(text), "wake", False)


def plural_lamp_cases(corpus, base):
    """The lamp word in the plural, in every phrase of the grammar that has one, with a look
    or party mode name that slipped by one edit and with "more" for "mode": the plural is a
    lamp word like the singular."""
    lamp = [t for t in base if re.search(r"\b(?:lamp|lights?)\b", t)]
    for text in rng.sample(lamp, min(len(lamp), 3000)):
        plural = re.sub(r"\blights?\b", "lights", re.sub(r"\blamp\b", "lamps", text))
        words = plural.split()
        i = rng.randrange(len(words))
        slipped = " ".join(words[:i] + [one_edit(words[i])] + words[i + 1 :])
        for variant in (plural, slipped, plural.replace(" mode", " more")):
            corpus.match(
                "lamp-plural", variant, rng.choice(ORIGINS), rng.random() < 0.5
            )


def context_cases(corpus, texts):
    pool = dedupe(texts["context"] + texts["stop"])
    pool += [with_lamp_slips(t) for t in rng.sample(pool, min(len(pool), 1500))]
    for text in pool:
        for subject in SUBJECTS:
            corpus.add(
                "context",
                op="context",
                text=text if rng.random() < 0.8 else decorate(text),
                origin=rng.choice(ORIGINS)
                if rng.random() < 0.3
                else rng.choice(ORIGINS[:2]),
                subject=subject,
                lamp_party=rng.random() < 0.5,
                last_step=rng.choice(STEPS),
            )
    for text in rng.sample(pool, min(len(pool), 800)):
        corpus.add("context", op="context", text=text, origin="wake", subject="weather")
    for text in pool[:4000] + [
        "",
        "x",
        "a b c",
        "one two three four",
        "what time is it",
        "sorry what",
    ]:
        for subject in (*SUBJECTS, "other"):
            corpus.add("short", op="short", text=text, subject=subject)


VALUES = (
    "40",
    "100",
    "101",
    "007",
    "0",
    "\u0663",
    "\uff15\uff10",
    "1000",
    "twenty five",
    "five",
    "a",
    "minutes",
    "min",
    "hours",
    "half an hour",
    "an hour",
    "warm",
    "dim",
    "party",
    "off",
    "x" * 200,
    "x" * 201,
    "  ",
    " queen ",
    "",
    "\u00b2",
    "fourteen",
)
ODD_VALUES = (4, None, True, ["x"], {"a": 1}, 1.5)


def raw_intents(intents):
    """Listener intents: valid, nearly valid and wrong."""
    names = [n for n, _, _ in intents.INTENTS] + ["timer_add", "nope", "", None, 4]
    keys = ["n", "u", "half", "what", "q", "look", "mode", "rest", "bogus"]
    for _ in range(9000):
        args = {}
        for key in rng.sample(keys, rng.randint(0, 3)):
            odd = rng.random() < 0.05
            args[key] = rng.choice(ODD_VALUES) if odd else rng.choice(VALUES)
        raw = {"name": rng.choice(names)}
        if rng.random() < 0.9:
            raw["args"] = args
        kind = rng.random()
        if kind < 0.02:
            raw = rng.choice(([], "pause", None, 4))
        elif kind < 0.04:
            raw["args"] = rng.choice((None, [], "x", 4))
        yield raw


def listener_cases(corpus, intents, base):
    for raw in raw_intents(intents):
        corpus.add(
            "listener",
            op="listener",
            raw=raw,
            text=rng.choice(base + ["", "play", "louder", "turn it up", "on a call"]),
            origin=rng.choice(ORIGINS),
            in_context=rng.random() < 0.5,
        )
    for text in (
        "a",
        "an",
        "5",
        "twenty five",
        "100",
        "180",
        "181",
        "999",
        "\u0663",
        "1000",
        "",
        "fourteen",
        "007",
    ):
        for unit in ("minutes", "hour", "secs", "hrs", "m", "h", "", "x"):
            corpus.add("args", op="duration", args={"n": text, "u": unit})
            corpus.add("args", op="duration", args={"n": text, "u": unit, "half": None})
        corpus.add("args", op="call_minutes", args={"n": text})
    corpus.add(
        "args", op="duration", args={"half": "half an hour", "n": None, "u": None}
    )
    corpus.add("args", op="call_minutes", args={"n": None})
    corpus.add("args", op="call_minutes", args={})


def vocabulary_cases(corpus, intents):
    """Every word of every closed list of the grammar, said in a command: the looks, the party
    modes, the percents, the count words and the units. The `vocabulary` request compares the
    lists themselves."""
    corpus.add("vocabulary", op="vocabulary")
    for look in intents.LOOKS:
        for text in (
            f"lamp {look}",
            f"make the light {look}",
            f"set the lamp to a {look} colour",
            f"{look} light",
            look,
        ):
            everywhere(corpus, "vocabulary", text)
    for mode in intents.PARTY_MODES:
        for text in (
            f"{mode} mode",
            f"stop the {mode}",
            f"the lamp {mode}",
            f"lamp {mode} mode",
            f"{mode} more",
            f"{mode} off",
        ):
            everywhere(corpus, "vocabulary", text)
    for n in range(102):
        for text in (
            f"volume {n}",
            f"lamp {n} percent",
            f"set the volume to {n}%",
            f"turn the lamp to {n}",
        ):
            everywhere(corpus, "vocabulary", text)
    for word in intents.NUMBER_WORDS:
        for unit in python_vocabulary(intents)["units"]:
            for text in (
                f"set a timer for {word} {unit}",
                f"{word} {unit} timer",
                f"remind me in {word} {unit} to x",
            ):
                corpus.match("vocabulary", text, "wake")
        corpus.match("vocabulary", f"I'm on a call for {word} minutes", "wake")
        corpus.add("args", op="duration", args={"n": word, "u": "minutes"})
        corpus.add("args", op="call_minutes", args={"n": word})


def code_point_sweep(corpus):
    """`normalize` on a text around every assigned code point: the word edge of "what's" is
    Python's `\\w`, and lower case decides which letters survive."""
    for cp in range(0x110000):
        if 0xD800 <= cp < 0xE000 or unicodedata.category(chr(cp)) == "Cn":
            continue
        ch = chr(cp)
        corpus.add("code-points", op="normalize", text=f"{ch}whats{ch}")


def relay_cases(corpus, intents, base):
    """What the relay reads beside the match: stop, hold and resume phrases with address words
    and doubled, a guess at a usual command, the words a match was made on, the family of an
    intent and the reference of the usual commands."""
    phrases = sorted(
        intents.STOP_PHRASES | intents.HOLD_PHRASES | intents.RESUME_PHRASES
    )
    lead, trail = sorted(intents.BARGE_LEAD), sorted(intents.BARGE_TRAIL)
    for text in phrases:
        for said in (
            text,
            f"{text}, {text}",
            f"{rng.choice(lead)}, {rng.choice(lead)} {text}",
            f"{text} {rng.choice(trail)}",
            f"{text} {rng.choice(lead + ['now', 'the music'])}",
            f"{text} {rng.choice(phrases)}",
            decorate(text),
        ):
            corpus.add("barge", op="barge", text=said)
    for text in rng.sample(base, min(len(base), 3000)):
        corpus.add("barge", op="barge", text=text)
        corpus.add("reference", op="reference", text=text)
        origin, playing = rng.choice(ORIGINS), rng.random() < 0.5
        corpus.add("rewrite", op="rewrite", text=text, origin=origin, playing=playing)
    for name in (*(row[0] for row in intents.INTENTS), "timer_add", "no_such"):
        corpus.add("family", op="family", text=name)
    corpus.add("usual commands", op="usual_commands")


def default_corpus(intents):
    corpus = Corpus("aliases.json, no learned aliases")
    fixture_texts = fixture_cases(corpus)
    texts = expansions(intents)
    base = match_cases(corpus, texts, fixture_texts)
    random_cases(corpus, vocabulary(texts), base)
    odd_text_cases(corpus, base)
    alias_cases(corpus, intents, base)
    heard_cases(corpus, base)
    bent_heard_cases(corpus, texts)
    reverse_alias_cases(corpus, intents, base)
    alias_chain_cases(corpus, intents)
    reminder_cases(corpus)
    plural_lamp_cases(corpus, base)
    context_cases(corpus, texts)
    listener_cases(corpus, intents, base)
    vocabulary_cases(corpus, intents)
    relay_cases(corpus, intents, base)
    code_point_sweep(corpus)
    return corpus, base, texts


LEARNED = [
    {"heard": "zork the bar", "to": "skip the song", "while_playing": True},
    {"heard": "Lights, please now!", "to": "louder"},
    {"heard": "blip", "to": "pause the music", "while_playing": True},
    {"heard": "blorp", "to": "play", "while_playing": False},
    {"heard": "zip", "to": "I'm on a call"},
    {"heard": "zap", "to": "turn on the lamp", "while_playing": True},
    {"heard": "pause the music", "to": "louder"},
    {"heard": "play lamb of god", "to": "pause the music"},
    {"heard": "yeah it is all songs", "to": "next song", "while_playing": True},
    {"heard": "bad one", "to": "no such command"},
    {"heard": "", "to": "pause"},
    {"heard": "same", "to": "pause the music"},
    {"heard": "same", "to": "next song", "while_playing": True},
    {"heard": "stop it now", "to": "stop", "while_playing": 1},
    {"heard": 4, "to": "pause"},
    "junk",
    None,
]


def learned_corpus(intents, base):
    corpus = Corpus("a learned-aliases file")
    heard = [
        e["heard"]
        for e in LEARNED
        if isinstance(e, dict) and isinstance(e.get("heard"), str)
    ]
    for text in heard + [
        e["to"] for e in LEARNED if isinstance(e, dict) and isinstance(e.get("to"), str)
    ]:
        for variant in (text, text.upper(), text + " now", "hey iris " + text + "!"):
            for origin, playing in itertools.product(ORIGINS, (False, True)):
                corpus.match("learned", variant, origin, playing)
    for text in rng.sample(base, min(len(base), 1500)):
        corpus.match("learned", text, rng.choice(ORIGINS), rng.random() < 0.5)
    for text in heard:
        for playing in (False, True):
            corpus.add("learned", op="heard", text=text, playing=playing)
    return corpus


CUSTOM_ALIASES = {
    "replace": {
        "Foo Bar": "Time",
        "foo": "date",
        "foo bar baz": "pause the music",
        "Mixed CASE": "next song",
        "a b": "lamp",
        "lamb": "lamp",
        # a chain: two passes reach "pause the music" from "zag", a third would from "zig"
        "zig": "zag",
        "zag": "zog",
        "zog": "pause the music",
        "wam": "warm",
    },
    "bent": [
        {
            "to": "Resume The Music",
            "lead": ["well", "yes"],
            "heard": ["resin", "re zoom", "zoom"],
            "determiners": ["the", "a"],
            "objects": ["tune", "tunes", "music"],
            "tails": [],
            "bare": ["now"],
        },
        {
            "to": "mute",
            "lead": [],
            "heard": ["moot"],
            "determiners": [],
            "objects": ["it"],
            "tails": ["now", "for me"],
            "bare": ["please", "all"],
        },
    ],
}


def custom_corpus(base):
    corpus = Corpus("an alias table of its own")
    words = [
        "foo",
        "bar",
        "baz",
        "foo bar",
        "foo bar baz",
        "a b",
        "mixed case",
        "lamb",
        "resin",
        "re zoom",
        "zoom",
    ]
    words += [
        "well",
        "yes",
        "the",
        "a",
        "tune",
        "music",
        "now",
        "moot",
        "it",
        "please",
        "all",
        "for me",
        "zig",
        "zag",
        "zog",
        "wam",
    ]
    for _ in range(4000):
        text = " ".join(
            rng.choice(words + ["what", "is", "it", "play", "turn", "on", "lamp"])
            for _ in range(rng.randint(1, 7))
        )
        corpus.match("custom", text, rng.choice(ORIGINS), rng.random() < 0.5)
    for text in (
        "what foo bar is it",
        "foo",
        "foo bar baz",
        "FOO BAR",
        "mixed case",
        "turn on the a b",
        "well resin the tune now",
        "moot it now",
        "moot all",
        "zig",
        "zag",
        "zog",
        "zig zag",
        "zog zig zag",
        "turn on the wam",
    ):
        everywhere(corpus, "custom", text)
        corpus.add("custom", op="alias", text=text)
        corpus.add("custom", op="heard", text=text, playing=True)
    for text in rng.sample(base, min(len(base), 1500)):
        corpus.match("custom", text, rng.choice(ORIGINS), rng.random() < 0.5)
    # the follow-ups read the table of the matcher, not the one built in
    for text, subject in itertools.product(
        ("wam", "make it wam", "wam wam", "zig", "zag", "chilly", "lamb", "foo"),
        SUBJECTS,
    ):
        corpus.add(
            "custom",
            op="context",
            text=text,
            origin=rng.choice(ORIGINS[:2]),
            subject=subject,
            lamp_party=rng.random() < 0.5,
            last_step=rng.choice(STEPS),
        )
    return corpus


NO_ALIASES_FILE = {"replace": {}, "bent": []}


def none_corpus(base, texts):
    """An alias table with no rows: nothing is repaired but a look name one edit off."""
    corpus = Corpus("an alias table with no rows")
    for text in (
        "turn on the lamb",
        "turn on the lump",
        "turn the laps off",
        "change the lamp to party more",
        "change the lamp to chilled",
        "or the songs",
        "play some music from sponifier",
        "chilly more",
    ):
        everywhere(corpus, "none", text)
        corpus.add("none", op="alias", text=text)
    for text in rng.sample(base, min(len(base), 2000)):
        corpus.match("none", with_lamp_slips(text), rng.choice(ORIGINS), True)
        corpus.match("none", text, rng.choice(ORIGINS), rng.random() < 0.5)
    for text, subject in itertools.product(
        ("chilled", "lamb chilled", "chilly", "disco more", "chill more", "warm"),
        SUBJECTS,
    ):
        corpus.add("none", op="context", text=text, origin="wake", subject=subject)
    for text in rng.sample(texts["context"], min(len(texts["context"]), 400)):
        corpus.add(
            "none",
            op="context",
            text=with_lamp_slips(text),
            origin="follow",
            subject="lamp",
        )
    return corpus


# ---- running both -----------------------------------------------------------------------------


def comparable(intent):
    return (
        None
        if intent is None
        else {"name": intent.name, "args": dict(intent.args), "text": intent.text}
    )


def python_vocabulary(intents):
    """The grammar's word lists as the Python module has them, in the form the command prints."""
    looks_in_patterns = [
        group.split("|")
        for _, patterns, _ in intents.INTENTS
        for p in patterns
        for group in re.findall(r"\(\?P<look>([a-z|]+)\)", p.pattern)
    ]
    night = [words for words in looks_in_patterns if words != list(intents.LOOKS)]
    units = sorted(seq_variants(sre_parser.parse(intents.UNIT)))
    return {
        "looks": list(intents.LOOKS),
        "party_modes": list(intents.PARTY_MODES),
        "night_looks": night[0]
        if len(night) >= 1 and all(n == night[0] for n in night)
        else None,
        "number_words": sorted(intents.NUMBER_WORDS),
        "units": units,
        "heard_ok": sorted(intents.HEARD_OK),
        "heard_in_context": sorted(intents.HEARD_IN_CONTEXT),
        "music_context_intents": sorted(intents.MUSIC_CONTEXT_INTENTS),
        "media_words": sorted(intents.MEDIA_WORDS),
    }


# What the relay reads beside the match, by op: (the module, text, origin, playing) -> answer.
RELAY_OPS = {
    "barge": lambda m, text, *_: m.barge_phrase(text),
    "reference": lambda m, text, *_: comparable(m.reference_intent(text)),
    "rewrite": lambda m, text, origin, playing: m.rewrite_of(
        text, origin, m.match(text, origin, playing)
    ),
    "family": lambda m, text, *_: m.transport_or_volume(text),
    "usual_commands": lambda m, *_: m.usual_commands(),
}


def python_answer(intents, req):
    """What the Python module answers to `req`, as the Rust command prints it."""
    op = req.get("op", "match")
    text, origin = req.get("text", ""), req.get("origin", "wake")
    flag = bool(req.get("playing"))
    # the relay passes a probe, or nothing at all when it cannot say
    playing = (lambda: flag) if req.get("probe") or flag else None
    if op == "match":
        return comparable(intents.match(text, origin, playing))
    # the relay passes a probe for "is music going"; a request that says nothing has none
    context = (lambda: True) if req.get("in_context") else None
    if op == "heard":
        return comparable(intents.heard_command(text, playing, context))
    if op == "context":
        found = intents.context_match(
            text,
            origin,
            req["subject"],
            req.get("lamp_party", False),
            req.get("last_step"),
        )
        return comparable(found)
    if op == "short":
        return intents.short_unmatched(text, req["subject"])
    if op == "listener":
        found, why = intents.listener_intent(req["raw"], text, origin, context)
        return {"intent": comparable(found), "why": why}
    if op in RELAY_OPS:
        return RELAY_OPS[op](intents, text, origin, playing)
    if op == "vocabulary":
        return python_vocabulary(intents)
    if op == "normalize":
        return intents.normalize(text)
    if op == "alias":
        return intents.alias(intents.normalize(text))
    if op == "duration":
        return intents.duration_seconds(req["args"])
    return intents.call_minutes(req["args"])


def run_rust(command, cli, lines):
    done = subprocess.run(
        [str(command), *cli],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if done.returncode != 0:
        sys.exit(
            f"FAIL iris-intents-match exited {done.returncode}: {done.stderr[:300]}"
        )
    return done.stdout.splitlines()


def compare(intents, command, corpus):
    """The differences between the two answers to every request of `corpus`."""
    requests = [(g, r) for g, rs in corpus.groups.items() for r in rs]
    lines = [json.dumps(r, ensure_ascii=True) for _, r in requests]
    answers = run_rust(command, corpus.cli, lines)
    if len(answers) != len(lines):
        sys.exit(
            f"FAIL the Rust command answered {len(answers)} of {len(lines)} requests"
        )
    diffs, answered = [], {}
    for (group, req), line in zip(requests, answers):
        want = python_answer(intents, req)
        got = json.loads(line)
        if want != got:
            diffs.append((group, req, want, got))
        found = want.get("intent") if req.get("op") == "listener" else want
        if found not in (None, ""):
            answered[group] = answered.get(group, 0) + 1
    return len(requests), diffs, answered


def check_handlers(intents):
    """The relay runs `Local.do_<handler>`: a row's handler is its name, but play_music's."""
    for name, _, handler in intents.INTENTS:
        want = "play" if name == "play_music" else name
        if handler != want:
            sys.exit(
                f"FAIL handler of {name} is {handler}, the Rust grammar says {want}"
            )


def main():
    command = find_rust_command()
    if command is None:
        print(
            "skip: no iris-intents-match binary (cargo build -p iris-intents; CI's rust job"
            " builds it and runs this test)"
        )
        return
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["IRIS_DATA_DIR"] = tmp
        intents = load_intents()
        check_handlers(intents)
        learned_path = pathlib.Path(tmp, "aliases.learned.json")
        learned_path.write_text(
            json.dumps({"about": "test", "learned": LEARNED}), encoding="utf-8"
        )
        custom_path = pathlib.Path(tmp, "custom-aliases.json")
        custom_path.write_text(json.dumps(CUSTOM_ALIASES), encoding="utf-8")
        empty_path = pathlib.Path(tmp, "empty-aliases.json")
        empty_path.write_text(json.dumps(NO_ALIASES_FILE), encoding="utf-8")
        default, base, texts = default_corpus(intents)
        learned = learned_corpus(intents, base)
        learned.cli = ["--learned", str(learned_path)]
        custom = custom_corpus(base)
        custom.cli = ["--aliases", str(custom_path)]
        empty = none_corpus(base, texts)
        empty.cli = ["--aliases", str(empty_path)]
        no_learned = intents.LearnedAliases(os.path.join(tmp, "none.json"))
        tables = (
            (default, intents.ALIASES, no_learned),
            (learned, intents.ALIASES, intents.LearnedAliases(str(learned_path))),
            (custom, intents.load_aliases(str(custom_path)), no_learned),
            (empty, intents.load_aliases(str(empty_path)), no_learned),
        )
        total, differences, groups = 0, [], {}
        for corpus, aliases, learned_aliases in tables:
            intents.ALIASES, intents.LEARNED = aliases, learned_aliases
            count, diffs, answered = compare(intents, command, corpus)
            total += count
            differences += diffs
            for group, requests in corpus.groups.items():
                groups[f"{corpus.name}: {group}"] = (
                    len(requests),
                    answered.get(group, 0),
                )
    seconds = time.monotonic() - started
    for name, (count, answered) in groups.items():
        print(f"  {count:7} cases, {answered:7} with an answer: {name}")
    print(f"{total} cases, {len(differences)} differences, {seconds:.1f} s")
    by_group = {}
    for group, *_ in differences:
        by_group[group] = by_group.get(group, 0) + 1
    for group, count in sorted(by_group.items()):
        print(f"  {count:7} differences in {group}")
    for group, req, want, got in differences[:20]:
        print(
            f"DIFF [{group}] {json.dumps(req, ensure_ascii=True)}\n  python: {want}\n  rust:   {got}"
        )
    if differences:
        sys.exit(1)
    if total < MIN_CASES:
        sys.exit(f"FAIL only {total} cases, the corpus must hold at least {MIN_CASES}")
    if seconds > MAX_SECONDS:
        sys.exit(f"FAIL {seconds:.1f} s, the run must finish in {MAX_SECONDS} s")
    print("ok: the Rust grammar answers what the Python matcher answers")


main()
