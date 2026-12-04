"""Properties of the local matcher (iris_intents) and of the relay's slip repairs.
Run: python3 -I services/iris-voice-relay/tests/test_prop_intents.py (from the repo root).

Each property states the rule a fixed bug broke and checks it over generated utterances
(prop.py: seeded, shrinking, IRIS_PROP_SEED to explore):

  free text is never rewritten    an intent that takes free text (a song, what a reminder is
                                  about) is the same with and without the alias table
  every free slot is declared     every slot written as a dot-star in a pattern is in FREE_TEXT
  a no-wake session needs a word  a heard or armed session runs only when the words that were
                                  SAID hold a media word, whatever an alias rewrote them to
  every bent pause is a pause     each sound the recogniser wrote for "pause", in each shape,
                                  pauses while music plays, and never otherwise
  every bent skip is a skip       skip_slip against a model built from the reference slips
  slip repairs need a media word  Relay.matched_intent for heard and armed sessions

The reference lists below are written from what the recogniser was heard to write, apart
from the code's own tables, so a word taken out of a table is caught.
"""

import importlib.util
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import prop
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, pathlib.Path(__file__).resolve().parent.parent / (name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


intents = load("iris_intents")
m = load("iris_voice_relay")
m.log = lambda msg: None

# What the recogniser wrote for "pause" over the music, and the shapes around it.
REF_PAUSE_SOUNDS = [
    *("or", "all", "for", "are", "what are", "whyd", "paws", "pose", "pours"),
    *("position", "positions", "was", "pass", "post", "posts"),
    *("pauses", "paused", "pulse", "polls"),
]
REF_LEADS = ["yeah", "yes", "it", "is", "iris", "hey", "okay", "ok", "uh", "um", "so"]
REF_DETS = ["", "the ", "this ", "these ", "that "]
REF_OBJECTS = ["song", "songs", "music", "track"]
REF_TAILS = ["", " for me", " please", " now"]
REF_BARE = ["all", "all the song", "all the songs"]
# What it wrote for "skip", and the words that follow one.
REF_SLIPS = [
    "skip",
    "skips",
    "skipped",
    "skipping",
    "ski",
    "skit",
    "skid",
    "skim",
    "skin",
    "spin",
    "scoop",
    "scoops",
    "skoop",
]
REF_TARGETS = [
    "song",
    "songs",
    "track",
    "tune",
    "music",
    "this",
    "that",
    "it",
    "soul",
    "sole",
]
NEUTRAL = [
    "add",
    "buy",
    "call",
    "dim",
    "feed",
    "lamp",
    "water",
    "plants",
    "mum",
    "later",
    "today",
    "with",
    "from",
    "red",
    "wait",
]
MEDIA = sorted(intents.MEDIA_WORDS)


def pause_shape(rng, sound=None):
    """An utterance with the shape of a bent pause, from the reference grammar."""
    lead = " ".join(rng.choice(REF_LEADS) for _ in range(rng.randint(0, 3)))
    sound = sound or rng.choice(REF_PAUSE_SOUNDS)
    if rng.random() < 0.25:
        rest = rng.choice(REF_BARE)
    else:
        det, obj = rng.choice(REF_DETS), rng.choice(REF_OBJECTS)
        rest = (
            ("all " if rng.random() < 0.3 else "") + det + obj + rng.choice(REF_TAILS)
        )
    return " ".join(p for p in (lead, sound, rest) if p)


def alt(words):
    return "|".join(sorted(map(re.escape, words), key=len, reverse=True))


PAUSE_SHAPE = re.compile(
    rf"(?:(?:{alt(REF_LEADS)}) ){{0,3}}(?:{alt(REF_PAUSE_SOUNDS)}) "
    rf"(?:(?:all )?(?:{alt(d.strip() for d in REF_DETS if d)}) ?(?:{alt(REF_OBJECTS)})"
    rf"(?: (?:{alt(t.strip() for t in REF_TAILS if t)}))?|{alt(REF_BARE)})"
)


def is_pause_shape(text):
    """True when `text`, as plain words, has the shape of a bent pause (reference grammar)."""
    return (
        PAUSE_SHAPE.fullmatch(" ".join(re.sub(r"[^\w\s]", "", text.lower()).split()))
        is not None
    )


def decorate(rng, text):
    """The text as a transcript writes it: capital first letter, a full stop."""
    if rng.random() < 0.5:
        text = text[:1].upper() + text[1:]
    return text + rng.choice(["", ".", "!", "?"])


def playing_probe(answer, calls):
    def playing():
        calls.append(1)
        return answer

    return playing


# ---- free text is never rewritten ---------------------------------------------------------
REF_FREE_TEXT = frozenset(
    {"q", "what"}
)  # the free slots, written here and not read from the code
ALIAS_KEYS = sorted(intents.ALIASES.table)
FREE_WORDS = ALIAS_KEYS + [
    "feed",
    "the",
    "plants",
    "water",
    "call",
    "mum",
    "rock",
    "of",
    "god",
    "lamb",
]
TEMPLATES = (
    "remind me in {dur} to {x}",
    "remind me to {x} in {dur}",
    "in {dur} remind me to {x}",
    "play {x}",
    "play something by {x}",
    "play the song {x}",
)


def gen_free_text(rng):
    dur = f"{rng.randint(1, 90)} {rng.choice(['minutes', 'seconds', 'hours'])}"
    x = prop.words(rng, FREE_WORDS, 1, 5)
    return rng.choice(TEMPLATES).format(dur=dur, x=x)


def free_text_is_as_said(text):
    got = intents.match(text, "wake")
    if got is None or not REF_FREE_TEXT & set(got.args):
        return None  # no free-text slot in the answer: the aliases may have repaired it
    raw = intents.match(text, "wake", None, aliases=intents.NO_ALIASES)
    if got != raw:
        return f"answer {got.name, got.args} but the words as said give {raw and (raw.name, raw.args)}"
    return None


def test_a_free_text_slot_is_taken_from_the_words_as_said():
    prop.forall(
        gen_free_text,
        free_text_is_as_said,
        cases=500,
        name="a free-text slot is taken from the words as said",
    )


def dot_star_groups():
    """(intent name, group) for every named group of every pattern whose body is `.+` or `.*`."""
    found = []
    for name, patterns, _ in intents.INTENTS:
        for p in patterns:
            for g in p.groupindex:
                at = p.pattern.index(f"(?P<{g}>") + len(g) + 5
                if p.pattern[at : at + 2] in (".+", ".*"):
                    found.append((name, g))
    return found


def test_every_free_slot_of_every_pattern_is_in_free_text():
    slots = dot_star_groups()
    assert slots, "no free-text slot found: the scan itself is broken"
    prop.forall(
        lambda rng: rng.choice(slots),
        lambda slot: (
            slot[1] in intents.FREE_TEXT or f"{slot} is free text, not declared"
        ),
        cases=len(slots) * 3,
        name="every dot-star slot is declared free text",
        shrinks=False,
    )


# ---- a no-wake session needs a media word in what was said --------------------------------
def gen_heard_text(rng):
    pool = (
        MEDIA
        + NEUTRAL
        + REF_SLIPS
        + REF_TARGETS
        + ["pause", "stop", "next", "the", "all"]
    )
    kind = rng.random()
    if kind < 0.45:
        text = pause_shape(rng)
    elif kind < 0.6:
        text = f"{rng.choice(REF_SLIPS)} {prop.words(rng, ['the', 'it', 'this'] + MEDIA, 1, 2)}"
    else:
        text = prop.words(rng, pool, 1, 5)
    return decorate(rng, text)


def heard_runs_only_on_said_media(text):
    calls = []
    found = intents.heard_command(text, playing_probe(True, calls))
    if len(calls) > 1:
        return f"the player was asked {len(calls)} times"
    if found is None:
        return None
    if not intents.has_media_word(intents.normalize(text)):
        return f"ran {found.name} though the words said hold no media word"
    return None if found.name in intents.HEARD_OK else f"ran {found.name}"


def test_a_session_without_a_wake_needs_a_media_word_in_what_was_said():
    prop.forall(
        gen_heard_text,
        heard_runs_only_on_said_media,
        cases=600,
        name="heard_command needs a media word in what was said",
    )


# ---- every bent pause is a pause while music plays, and never otherwise --------------------
def pause_sound_cases(rng):
    return pause_shape(
        rng, sound=REF_PAUSE_SOUNDS[rng.randrange(len(REF_PAUSE_SOUNDS))]
    )


def bent_pause_pauses_only_while_playing(text):
    if not is_pause_shape(text):
        return None  # shrunk out of the class: the rule says nothing
    calls = []
    found = intents.match(text, "wake", playing_probe(True, calls))
    if found is None or found.name != "pause" or len(calls) > 1:
        return f"while playing: {found and found.name}, probe called {len(calls)} times"
    calls = []
    idle = intents.match(text, "wake", playing_probe(False, calls))
    if idle is not None:
        return f"music not playing, yet matched {idle.name}"
    if intents.match(text, "wake", None) is not None:
        return "no player given, yet matched"
    return None


def test_every_sound_the_recogniser_wrote_for_pause_pauses_while_music_plays():
    prop.forall(
        lambda rng: decorate(rng, pause_sound_cases(rng)),
        bent_pause_pauses_only_while_playing,
        cases=800,
        name="a bent pause pauses while music plays and only then",
    )


def gen_not_a_bent_pause(rng):
    """A bent pause shape with a word in front that is no filler: not a bent pause."""
    return (
        rng.choice(["add this to", "tell me about", "buy", "play", "dim the"])
        + " "
        + pause_shape(rng)
    )


def only_a_whole_utterance_is_bent(text):
    found = intents.match(text, "wake", lambda: True)
    return found is None or found.name != "pause" or f"{text!r} paused the music"


def test_a_sentence_that_only_holds_a_bent_pause_never_pauses():
    prop.forall(
        gen_not_a_bent_pause,
        only_a_whole_utterance_is_bent,
        cases=300,
        name="a bent pause is the whole utterance",
    )


# ---- every bent skip is a skip: a model of skip_slip --------------------------------------
def gen_skip_words(rng):
    """Words: neutral ones, mostly with one slip and a target a little after it."""
    gap = rng.choice([0, 0, 1, 1, 2, 3])
    words = prop.sample(rng, NEUTRAL, 0, 4)
    if rng.random() < 0.85:
        words += [rng.choice(REF_SLIPS)] + prop.sample(rng, NEUTRAL, gap, gap)
        words += [rng.choice(REF_TARGETS)]
    return words + prop.sample(rng, NEUTRAL + REF_TARGETS[:3], 0, 4)


def model_skip(words):
    """A skip slip: a slip word with a target within the next two words, in at most eight."""
    near = any(
        w in REF_SLIPS and set(REF_TARGETS) & set(words[i + 1 : i + 3])
        for i, w in enumerate(words)
    )
    return near and len(words) <= 8


def skip_slip_matches_model(words):
    text = " ".join(words).capitalize() + "."
    got = m.skip_slip(text)
    want = model_skip(words)
    return got == want or f"skip_slip({text!r}) is {got}, model says {want}"


def test_skip_slip_agrees_with_a_model_over_every_reference_slip():
    prop.forall(
        gen_skip_words,
        skip_slip_matches_model,
        cases=800,
        name="skip_slip agrees with the model",
    )


# ---- slip repairs need a media word in what was said --------------------------------------
def new_relay():
    r = m.Relay()
    r.local.soloist_playing = lambda: True
    return r


def gen_slip_session(rng):
    """(text, origin): a bent skip or pause, in a session of any origin."""
    if rng.random() < 0.5:
        extra = prop.sample(rng, MEDIA + ["it", "that"], 1, 1)
        text = f"{rng.choice(REF_SLIPS)} {rng.choice(extra)}"
    else:
        text = pause_shape(rng)
    return text, rng.choice(["wake", "follow", "heard", "armed"])


def slip_needs_media_word_unless_woken(case):
    text, origin = case
    if not (m.skip_slip(text) or intents.match(text, "wake", lambda: True)):
        return (
            None  # not a bent command: outside the rule (keeps shrinking in the class)
        )
    found = RELAY.matched_intent(m.Utterance(text, origin))
    said_media = intents.has_media_word(intents.normalize(text))
    expected = origin in m.WAKE_ORIGINS or said_media
    if (found is not None) != expected:
        return f"{origin} {text!r}: ran {found and found.name}, expected a command: {expected}"
    return None


def test_a_heard_or_armed_session_gets_no_repair_without_a_media_word_said():
    prop.forall(
        gen_slip_session,
        slip_needs_media_word_unless_woken,
        cases=600,
        name="a repair for a no-wake session needs a media word said",
    )


RELAY = new_relay()

prop.run_all(globals(), "test_prop_intents")
