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
"Iris" and "Friday" (both names for her) are wake words and are stripped like fillers. "Friday"
is stripped only at the start ("Friday, pause the music", "hey friday ..."): at the end it is
an everyday word ("pause the music on Friday"), so it stays and the sentence goes to Hermes.

Basic mode: only sessions that carried a wake phrase ("wake", or "follow", the speech right
after one) are conversation. The two origins without a wake phrase may be the TV:
  - "heard": one short utterance with a media word, said outside any conversation window;
  - "armed": speech in the short answer window the relay opens after it asks a yes/no
    question (the relay itself decides whether it answers that question).
Both may run only the music and volume commands in HEARD_OK, and only when the text also
holds a media word (MEDIA_WORDS), so a bare "pause" or "next" never runs. `allowed(intent,
origin)` is that set check and `heard_command(text)` the whole rule. Nothing else from
these origins is acted on.

The lamp commands (lamp_*: "lamp on", "turn off the lights", "make the lamp warm", "party mode")
need the words "lamp", "light(s)" or a party name in the sentence and are not in HEARD_OK: a
session without a wake phrase may be the TV ("turn off the lights" is a line in a film), so
the lamp answers only to wake and follow sessions, whoever is speaking; "party" and the other
mode names never reach the music commands (every music pattern needs a play, pause or similar
verb), and "stop" alone still stops speech.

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
    "hey friday",
    "hi friday",
    "okay friday",
    "ok friday",
    "can you",
    "could you",
    "would you",
    "will you",
    "iris",
    "friday",
    "hey",
    "okay",
    "ok",
    "please",
    "just",
    "um",
    "uh",
    "so",
)
# "friday" is deliberately not here: a trailing "Friday" is not a wake.
TRAIL = ("for me", "please", "iris")

PCT = r"(?P<n>100|[1-9]?\d)"  # 0 to 100 only: "volume 150" is a mishear, not a command
PLAYER = r"(?: music| songs?| tracks?| playback| spotify| player)"
TRACK = r"(?:song|track)"
# "play <name>": the name may not begin with a word that makes it another command or a
# choice for Hermes ("play something", "play it again", "play my ..."), and a playlist,
# album, show or artist request is Hermes's (its Spotify tools cover them).
NOT_A_NAME = (
    r"(?!(?:some|something|anything|more|again|it|this|that|my|the next|next"
    r"|the previous|previous|the last|last|music|songs?|tracks?|tunes) )"
)
NOT_A_TRACK_REQUEST = (
    r"(?!.*\b(?:playlist|album|podcast|radio|station|episode|audiobook|liked|artist)\b)"
)
# Timers: a count (digits or the words below) and a unit, or "half an hour".
NUMBER_WORDS = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "fifteen": 15,
    "twenty": 20,
    "twenty five": 25,
    "thirty": 30,
    "forty": 40,
    "forty five": 45,
    "fifty": 50,
    "sixty": 60,
    "ninety": 90,
}
NUM = r"(?P<n>\d{1,3}|" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True)) + ")"
UNIT = r"(?P<u>seconds?|secs?|minutes?|mins?|hours?|hrs?)"
DUR = rf"(?:{NUM} {UNIT}|(?P<half>half an hour))"
# What a bare "play" needs: a wake phrase in the session.
WAKE_ONLY = frozenset({"play"})
# Origins that carry no wake phrase and may be the TV: "heard" and "armed".
NO_WAKE_ORIGINS = frozenset({"heard", "armed"})
# The only intents such a session may run, and only with a media word in the text.
HEARD_OK = frozenset(
    {
        "pause",
        "resume",
        "next",
        "previous",
        "now_playing",
        "volume_up",
        "volume_down",
        "set_volume",
        "mute",
        "unmute",
    }
)
MEDIA_WORDS = frozenset(
    {
        "music",
        "song",
        "songs",
        "track",
        "spotify",
        "player",
        "playback",
        "volume",
        "louder",
        "quieter",
        "softer",
    }
)
# The lamp's looks and party modes the voice commands name: the preset and mode names of
# `iris-lamp list` (services/iris-lamp), one word each. "dim" is left out of LOOKS on purpose:
# "lamp dim" is a request for dimmer. A repo-level test compares these with the lamp's own names.
LOOKS = [
    "warm",
    "cozy",
    "cosy",
    "night",
    "candle",
    "white",
    "neutral",
    "daylight",
    "cool",
    "reading",
    "focus",
    "sunset",
    "ocean",
    "forest",
    "rose",
    "lavender",
    "red",
    "green",
    "blue",
    "purple",
    "pink",
    "orange",
    "yellow",
    "cyan",
    "default",
]
PARTY_MODES = ("party", "disco", "chill", "rainbow", "breathe")
LOOK = "(?P<look>" + "|".join(LOOKS) + ")"
PMODE_ANY = "(?:" + "|".join(PARTY_MODES) + ")"
PMODE = "(?P<mode>" + "|".join(PARTY_MODES) + ")"
LAMP = r"(?:lamp|lights?)"
LAMP_WORD = r"(?:the |my )?" + LAMP
LITTLE = r"(?:a bit |a little |a little bit )?"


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
            # "sto": the speech model drops the p of "stop" before "the" ("Sto the songs.")
            rf"stop?(?: the)?{PLAYER}",
            r"stop? playing(?: the)?(?: music| songs?)?",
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
        "play_artist",  # "play songs by X": after play_music, so "... from spotify" is not X
        rows(
            r"play(?: me)?(?: some| a few| a couple of)?(?: of)?(?: the)?"
            r" (?:songs?|music|tracks?|tunes|something|anything)"
            # not "my ..." or a playlist, album or radio: Hermes's (its tools cover them)
            r" (?:by|from|of) (?!my )(?!spotify$)"
            r"(?!.*\b(?:playlist|album|podcast|radio|station|episode|audiobook|liked)\b)"
            r"(?P<q>.+?)"
            r"(?: (?:on|from|in|with|using) (?:my )?spotify)?(?: on the(?: desk)? speaker)?"
        ),
        "play_artist",
    ),
    (
        "play_named",  # after every other play command, so "play the next song" is "next"
        rows(
            rf"play(?: me)?(?: the)?(?: {TRACK})? {NOT_A_NAME}{NOT_A_TRACK_REQUEST}(?P<q>.+?)"
            r"(?: (?:on|from|in|with|using) (?:my )?spotify)?(?: on the(?: desk)? speaker)?"
        ),
        "play_named",
    ),
    (
        "timer_set",
        rows(
            rf"(?:set |start |put on )?(?:a |an )?(?:timer|alarm) for {DUR}",
            rf"(?:set |start |put on )?(?:a |an )?{DUR} timer",
            rf"remind me in {DUR} to (?P<what>.+)",
            rf"remind me to (?P<what>.+?) in {DUR}",
            rf"in {DUR} remind me to (?P<what>.+)",
        ),
        "timer_set",
    ),
    (
        "timer_cancel",
        rows(
            r"(?:cancel|stop|clear|delete) (?:the |my |that )?(?:timer|alarm|reminder)s?"
        ),
        "timer_cancel",
    ),
    (
        "timer_left",
        rows(
            r"how (?:long|much time) (?:is )?(?:left|remaining)(?: on (?:the|my) timer)?",
            r"(?:what is|how much|how long) left on (?:the|my) timer",
            r"time left on (?:the|my) timer",
        ),
        "timer_left",
    ),
    (
        "lamp_on",
        rows(
            rf"{LAMP_WORD} on",
            rf"(?:turn|switch|put) on {LAMP_WORD}",
            rf"(?:turn|switch|put) {LAMP_WORD} on",
        ),
        "lamp_on",
    ),
    (
        "lamp_off",
        rows(
            rf"{LAMP_WORD} off",
            rf"(?:turn|switch|put) off {LAMP_WORD}",
            rf"(?:turn|switch|put) {LAMP_WORD} off",
        ),
        "lamp_off",
    ),
    (
        "lamp_brighter",
        rows(
            rf"{LAMP_WORD} {LITTLE}brighter",
            rf"(?:make|turn) {LAMP_WORD} {LITTLE}brighter",
            rf"(?:turn up|brighten|raise|increase) {LAMP_WORD}(?: brightness)?",
        ),
        "lamp_brighter",
    ),
    (
        "lamp_dimmer",
        rows(
            rf"{LAMP_WORD} {LITTLE}dimmer",
            rf"(?:make|turn) {LAMP_WORD} {LITTLE}dimmer",
            rf"(?:turn down|dim|lower|decrease|reduce) {LAMP_WORD}(?: brightness)?",
            rf"{LAMP_WORD} dim",
        ),
        "lamp_dimmer",
    ),
    (
        "lamp_level",
        rows(
            rf"(?:set )?{LAMP_WORD}(?: brightness)? (?:to |at )?{PCT}(?: percent)?",
            rf"(?:turn|put|bring|set) {LAMP_WORD}(?: brightness)? (?:to|at) {PCT}(?: percent)?",
        ),
        "lamp_level",
    ),
    (
        "lamp_look",
        rows(
            rf"{LAMP_WORD} (?:to )?{LOOK}",
            rf"(?:make|turn|set|change|switch) {LAMP_WORD} (?:to |to be )?(?:a )?{LOOK}"
            r"(?: colou?r)?",
            r"(?:turn on |switch on |put on )?(?:the )?(?P<look>night|reading|candle) (?:light|lamp)",
        ),
        "lamp_look",
    ),
    (
        "lamp_party",
        rows(
            r"(?:lets )?(?:start |begin |turn on )?(?:the )?party(?: mode)?(?: on)?",
            r"(?:start |begin |turn on |put the lamp in )?(?:the )?"
            rf"{PMODE} mode(?: on)?(?: on the lamp)?",
            rf"{LAMP_WORD} {PMODE}(?: mode)?",
        ),
        "lamp_party",
    ),
    (
        "lamp_party_stop",
        rows(
            rf"(?:stop|end|finish) (?:the )?{PMODE_ANY}(?: mode)?",
            rf"{PMODE_ANY} (?:mode )?(?:is )?(?:off|over)",
            rf"(?:stop|end) (?:the )?{LAMP} music(?: mode)?",
            rf"{LAMP_WORD} music(?: mode)? off",
        ),
        "lamp_party_stop",
    ),
    (
        "lamp_music",
        rows(
            rf"music mode(?: on)?(?: the)? {LAMP}",
            rf"{LAMP_WORD} music(?: mode)?",
            rf"(?:make )?{LAMP_WORD} (?:react|respond|listen) to (?:the )?(?:music|sound)",
        ),
        "lamp_music",
    ),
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


def duration_seconds(args):
    """The seconds a timer intent asks for, from its groups (`n` and `u`, or `half`), or
    None when the count is not one this knows."""
    if args.get("half"):
        return 1800
    n, unit = args.get("n") or "", args.get("u") or ""
    count = int(n) if n.isdigit() else NUMBER_WORDS.get(n)
    if count is None:
        return None
    per_unit = 3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1
    return count * per_unit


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
    """Whether a session of this `origin` may run `intent` locally. A session without a
    wake phrase ("heard", "armed"; maybe the TV) runs only the music and volume intents in
    HEARD_OK; the other origins run any intent."""
    return origin not in NO_WAKE_ORIGINS or intent.name in HEARD_OK


def has_media_word(core):
    """True when the normalised text holds a player or volume word (MEDIA_WORDS)."""
    return any(w in MEDIA_WORDS for w in core.split())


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


# name -> (handler, the argument names its patterns fill), for the listener's intents.
ROWS = {
    name: (handler, frozenset(g for p in patterns for g in p.groupindex))
    for name, patterns, handler in INTENTS
}
DIGITS = re.compile(r"[0-9]{1,3}")
COUNT = re.compile(NUM)  # what the timer patterns accept as a count, and nothing else
UNIT_WORD = re.compile(UNIT)
Q_MAX = 200  # characters of a name to search for; longer is not a song or artist name


def missing_arg(name, args):
    """Why `args` lack what intent `name` needs, or "" when they have it."""
    if name in ("play_named", "play_artist"):
        q = args.get("q", "").strip()
        return "" if 0 < len(q) <= Q_MAX else "bad q"
    if name in ("set_volume", "lamp_level"):
        n = args.get("n", "")
        return "" if DIGITS.fullmatch(n) and int(n) <= 100 else "bad n"
    if name == "timer_set":
        return bad_duration(args)
    return bad_lamp_arg(name, args)


def bad_lamp_arg(name, args):
    """Why a lamp intent's look or party mode is not one the lamp patterns produce (LOOKS,
    PARTY_MODES), or "" when it is or the intent has neither."""
    if name == "lamp_look":
        return "" if args.get("look") in LOOKS else "bad look"
    if name == "lamp_party":
        return "" if args.get("mode", "party") in PARTY_MODES else "bad mode"
    return ""


def bad_duration(args):
    """Why a timer_set intent's duration is not one the timer patterns produce ("half an
    hour", or a count and a unit), or "" when it is."""
    if "half" in args:
        return "" if args["half"] == "half an hour" and "n" not in args else "bad half"
    n, u = args.get("n", ""), args.get("u", "")
    if not n or not u:
        return "missing duration"
    return "" if COUNT.fullmatch(n) and UNIT_WORD.fullmatch(u) else "bad duration"


def bad_arg(allowed_args, args):
    """Why an argument of the listener's intent is refused, or "" when all are fine."""
    if any(k not in allowed_args for k in args):
        return "unexpected arg"
    if any(not isinstance(v, str) for v in args.values()):
        return "non-string arg"
    return ""


def intent_problem(raw):
    """Why the listener's `raw` intent ({"name": ..., "args": {...}}) is not a valid
    intent, or "" when it is. A fixed phrase, never the transcript."""
    if not isinstance(raw, dict):
        return "not an object"
    name, args = raw.get("name"), raw.get("args", {})
    if not isinstance(name, str) or name not in ROWS:
        return "unknown name"
    if not isinstance(args, dict):
        return "args not an object"
    return bad_arg(ROWS[name][1], args) or missing_arg(name, args)


def origin_refusal(intent, origin):
    """Why a session of this `origin` may not run `intent` locally, or "" when it may: the
    same rules match() and heard_command() apply."""
    core = normalize(intent.text)
    if not allowed(intent, origin):
        return "origin"
    if origin in NO_WAKE_ORIGINS and not has_media_word(core):
        return "no media word"
    if intent.name == "play_music" and core in WAKE_ONLY and origin != "wake":
        return "origin"
    return ""


def listener_intent(raw, text, origin):
    """(Intent, "") for the intent the listener sent with a session, or (None, reason)
    when it is invalid (intent_problem) or the relay's own origin rules refuse it
    (origin_refusal). The Intent's text is `text` normalised the way match() does it, so a
    handler reads the same text either way; the relay trusts the listener's name and
    arguments only as far as these checks."""
    why = intent_problem(raw)
    if why:
        return None, why
    name = raw["name"]
    intent = Intent(name, ROWS[name][0], dict(raw.get("args", {})), normalize(text))
    why = origin_refusal(intent, origin)
    return (None, why) if why else (intent, "")


def heard_command(text):
    """The Intent a session without a wake phrase ("heard", "armed") may run, or None
    (drop it): a HEARD_OK intent whose text also holds a media word."""
    intent = match(text, "heard")
    if intent and allowed(intent, "heard") and has_media_word(intent.text):
        return intent
    return None
