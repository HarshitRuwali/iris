"""iris_intents: the voice relay's local fast path. Stdlib only, no I/O.

`match(text)` turns a transcript into an `Intent` when the whole utterance is one of a
few plain commands (time, date, music transport and volume, "play some music", thanks,
goodbye, stop talking), and returns None for everything else, which then goes to Hermes.
Matching is conservative on purpose: every pattern must cover the whole utterance (after
wake/filler words are stripped), so anything compound or specific ("pause the music and
check alerts", "play bohemian rhapsody", "why is the music so loud") is left alone. A
false local match is worse than a slow Hermes answer. Bare conversational words ("next",
"skip", "continue", "go back") need a player word (music, song, track, spotify, it) to
count; a bare "play" counts only when the session had a wake phrase (origin "wake").

`allowed(intent, origin)` is the second gate: a session opened only because the mic was
armed (origin "armed", possibly TV or lyrics) may run read-only intents and stop-talking,
nothing else.

To add an intent, add one row to INTENTS (name, patterns, handler) and a `do_<handler>`
method on `Local` in iris_voice_relay.py. Patterns run against the normalised text: lower
case, no punctuation or apostrophes, "what's" written "what is", "%" written " percent".
"""

import re
from typing import NamedTuple

# Stripped from the front / back of the utterance, repeatedly, longest first.
LEAD = (
    "hey iris",
    "hi iris",
    "okay iris",
    "can you",
    "could you",
    "would you",
    "will you",
    "iris",
    "hey",
    "okay",
    "ok",
    "please",
    "just",
    "um",
    "uh",
    "so",
)
TRAIL = ("for me", "please", "iris")

PCT = r"(?P<n>100|[1-9]?\d)"  # 0 to 100 only: "volume 150" is a mishear, not a command
PLAYER = r"(?: music| song| track| playback| spotify| player)"
TRACK = r"(?:song|track)"
# What a bare "play" needs: a wake phrase in the session.
WAKE_ONLY = frozenset({"play"})
# Intents an "armed" session (no wake phrase, maybe background audio) may still run.
ARMED_OK = frozenset({"time", "date", "now_playing", "stop_speech"})


class Intent(NamedTuple):
    name: str  # row name, logged
    handler: str  # `Local.do_<handler>` in the relay
    args: dict  # named groups of the matching pattern, e.g. {"n": "40"}
    text: str  # the normalised utterance


def rows(*patterns):
    return [re.compile(p) for p in patterns]


# (intent name, patterns, handler). A pattern must match the whole normalised utterance.
INTENTS = [
    (
        "time",
        rows(
            r"what time is it(?: right now| now)?",
            r"what is the (?:current )?time(?: right now| now)?",
            r"(?:tell me )?(?:the )?(?:current )?time",
        ),
        "time",
    ),
    (
        "date",
        rows(
            r"what (?:day|date) is it(?: today)?",
            r"what is (?:the |todays )?(?:date|day)(?: today)?",
            r"what is today",
            r"(?:tell me )?(?:the |todays )date(?: today)?",
        ),
        "date",
    ),
    (
        "pause",
        rows(
            rf"pause(?: the)?{PLAYER}?",
            rf"stop(?: the){PLAYER}",
            r"stop playing(?: the)?(?: music| songs?)?",
        ),
        "pause",
    ),
    (
        "resume",
        rows(
            rf"(?:resume|unpause)(?: the)?{PLAYER}?(?: playing)?",
            r"continue(?: playing)?(?: the)? (?:music|song|track|spotify|it)",
        ),
        "resume",
    ),
    (
        "play_music",
        rows(
            r"play",
            r"play(?: the)? (?:music|song|track|playback)",
            r"play(?: me)?(?: some| my| the| a few| a)? (?:music|songs?|tunes|something)"
            r"(?: (?:from|on|in|with|using) (?:my )?spotify)?",
            r"play(?: some| my)? spotify(?: music| songs)?",
            r"put on (?:some |my )?(?:music|songs|tunes)",
        ),
        "play",
    ),
    (
        "next",
        rows(
            rf"(?:the )?next {TRACK}",
            rf"skip(?: this| the| that)? {TRACK}",
            rf"(?:play|go to|skip to)(?: the)? next {TRACK}",
        ),
        "next",
    ),
    (
        "previous",
        rows(
            r"(?:the )?previous(?: song| track)?",
            rf"go back(?: a| one| to the previous| to the last) {TRACK}",
            rf"(?:play )?(?:the )?(?:last|previous) {TRACK}",
        ),
        "previous",
    ),
    (
        "now_playing",
        rows(
            r"what is (?:currently )?playing(?: right now| now)?",
            r"what (?:song|track) is (?:this|that|playing)(?: right now| now)?",
            r"(?:what|which) (?:song|track) is this",
            r"what is this (?:song|track)",
        ),
        "now_playing",
    ),
    (
        "volume_up",
        rows(
            r"volume up",
            r"(?:a bit |a little |a little bit )?louder",
            r"turn it up(?: a bit| a little)?",
            r"turn (?:the )?(?:volume|music) up",
            r"turn up the (?:volume|music)",
            r"(?:raise|increase) the volume",
        ),
        "volume_up",
    ),
    (
        "volume_down",
        rows(
            r"volume down",
            r"(?:a bit |a little |a little bit )?(?:quieter|softer)",
            r"turn it down(?: a bit| a little)?",
            r"turn (?:the )?(?:volume|music) down",
            r"turn down the (?:volume|music)",
            r"(?:lower|decrease|reduce) the volume",
        ),
        "volume_down",
    ),
    (
        "set_volume",
        rows(
            rf"(?:set )?(?:the )?volume (?:to |at )?{PCT}(?: percent)?",
            rf"(?:turn|put|bring) (?:the )?volume (?:to|at) {PCT}(?: percent)?",
        ),
        "set_volume",
    ),
    ("mute", rows(r"mute(?: the)?(?: music| player| spotify)?"), "mute"),
    ("unmute", rows(r"unmute(?: the)?(?: music| player| spotify)?"), "unmute"),
    (
        "thanks",
        rows(r"(?:thanks|thank you|cheers|many thanks)(?: a lot| so much| very much)?"),
        "thanks",
    ),
    (
        "goodbye",
        rows(r"bye(?: bye)?", r"goodbye", r"good night", r"see you(?: later)?"),
        "goodbye",
    ),
    (
        "stop_speech",
        rows(
            r"stop(?: it| talking)?",
            r"never ?mind",
            r"cancel(?: that)?",
            r"shut up",
            r"be quiet",
            r"quiet",
            r"enough",
        ),
        "stop_speech",
    ),
]


def strip_edge(s, words, at_start):
    """`s` without one leading (or trailing) word from `words`, or None when it has none."""
    for w in words:
        if s == w:
            return ""
        if at_start and s.startswith(w + " "):
            return s[len(w) + 1 :]
        if not at_start and s.endswith(" " + w):
            return s[: -len(w) - 1]
    return None


def strip_edges(s):
    """Drop wake and filler words from both ends until none is left."""
    while s:
        shorter = strip_edge(s, LEAD, True)
        if shorter is None:
            shorter = strip_edge(s, TRAIL, False)
        if shorter is None:
            return s
        s = shorter
    return s


def normalize(text):
    """Lower case, no punctuation, no wake/filler words at either end."""
    t = text.lower().replace("’", "'").replace("%", " percent ")
    t = re.sub(r"\bwhat(?:'s|s)\b", "what is", t)
    t = re.sub(r"[^a-z0-9 ]", " ", t.replace("'", ""))
    return strip_edges(" ".join(t.split()))


def first_match(core, patterns):
    """The first pattern's match covering all of `core`, or None."""
    for p in patterns:
        m = p.fullmatch(core)
        if m:
            return m
    return None


def allowed(intent, origin):
    """Whether a session of this `origin` may run `intent` locally. Only an "armed"
    session is restricted: it may be background audio, so it never runs a command with a
    side effect (player, volume, replies); those go to Hermes, which can say [IGNORE]."""
    return origin != "armed" or intent.name in ARMED_OK


def match(text, origin="wake"):
    """The Intent for a whole-utterance command, or None (send it to Hermes). `origin` is
    the session's origin from the listener; a bare "play" needs "wake"."""
    core = normalize(text)
    if not core or (core in WAKE_ONLY and origin != "wake"):
        return None
    for name, patterns, handler in INTENTS:
        m = first_match(core, patterns)
        if m:
            return Intent(name, handler, m.groupdict(), core)
    return None
