"""iris_intents: the voice relay's local fast path. Stdlib only; the only I/O is reading
`aliases.json` (beside this file) once at import and a stat of `aliases.learned.json` on use.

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

Spoken-word aliases: `aliases.json` is the one table of what the recogniser writes wrong ("lamb"
for "lamp", "party more", a lost first sound of "pause the music"); `match` applies it, and
nothing else rewrites a transcript for matching. Hermes always gets the transcript as heard.
`aliases.learned.json`, beside it, is the machine-written twin (tools/iris-learn): whole
misheard utterances that meant a known command. It is reloaded when its mtime or size changes,
so a running relay picks up new entries; a missing file is no entries and a malformed one is
logged once to stderr and ignored.

Basic mode: only sessions that carried a wake phrase ("wake", or "follow", the speech right
after one) are conversation. The two origins without a wake phrase may be the TV:
  - "heard": one short utterance with a media word, said outside any conversation window;
  - "armed": speech in the short answer window the relay opens after it asks a yes/no
    question (the relay itself decides whether it answers that question).
Both may run only the music and volume commands in HEARD_OK, and only when the text also
holds a media word (MEDIA_WORDS), so a bare "pause" or "next" never runs. `allowed(intent,
origin)` is that set check and `heard_command(text)` the whole rule. Nothing else from
these origins is acted on.

To add an intent, add one row to INTENTS (name, patterns, handler) and a `do_<handler>`
method on `Local` in iris_voice_relay.py. Patterns run against the normalised text: lower
case, no punctuation or apostrophes, "what's" written "what is", "%" written " percent".
"""

import json
import os
import re
import sys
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
# Call mode: "for N minutes" after "I'm on a call" (a count and "minutes", nothing else).
CALL_FOR = rf"(?: for {NUM} (?:minutes?|mins?))?"
REST = r"(?: .*)?"  # anything may follow the phrase
CALL_ENDS = r"(?: now| thanks| thank you| please)?"  # said after "call's over"
CALL_MIN, CALL_MAX = 1, 180  # minutes a spoken length may ask for (call_minutes clamps)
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
# "lamp dim" is a request for dimmer.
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
LAMP = r"(?:lamps?|lights?)"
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
        # "turn the lamp" with its last word lost: the lamp knows its own state
        "lamp_toggle",
        rows(rf"(?:turn|switch|toggle) {LAMP_WORD}", rf"toggle {LAMP_WORD}"),
        "lamp_toggle",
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
            rf"(?:make|turn|set|change|switch) {LAMP_WORD} (?:to )?{PMODE}(?: mode)?",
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
            rf"{LAMP_WORD} (?:to )?music(?: mode)?",
            rf"(?:make|turn|set|change|switch) {LAMP_WORD} (?:to )?music(?: mode)?",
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
        "good_morning",
        rows(r"(?:a )?(?:very )?good morning", r"morning"),
        "good_morning",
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
    (
        # a command that STARTS with one of these is call_start, whatever follows ("I'm on
        # a call yeah so anyway ..."): the far end keeps talking. "call mom" is not.
        "call_start",
        rows(
            rf"(?:(?:i am|im) )?on (?:a call|the phone){CALL_FOR}{REST}",
            rf"call mode on{CALL_FOR}{REST}",
            rf"(?:im )?taking a call{CALL_FOR}{REST}",
        ),
        "call_start",
    ),
    (
        "call_end",
        rows(
            rf"(?:the )?(?:calls|call is) over{CALL_ENDS}",
            rf"call over{CALL_ENDS}",
            rf"(?:the )?call ended{CALL_ENDS}",
            rf"(?:im )?off the (?:call|phone){CALL_ENDS}",
            rf"call mode off{CALL_ENDS}",
            rf"end call mode{CALL_ENDS}",
        ),
        "call_end",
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


ALIASES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aliases.json")


class Aliases(NamedTuple):
    replace: object  # compiled whole-word pattern of every "replace" key, or None
    table: dict  # the "replace" table: written -> said
    bent: tuple  # (compiled whole-utterance pattern, command text) per "bent" entry


NO_ALIASES = Aliases(None, {}, ())


def alt(words):
    """A regex alternation of `words`, longest first so a longer phrase wins."""
    return "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))


def bent_pattern(entry):
    """The whole-utterance pattern of one "bent" entry: up to three lead words, one of the
    sounds the recogniser wrote for the command's first word, then an optional determiner and
    an object with an optional tail, or one of the bare endings ("all", "all the songs")."""
    lead = rf"(?:(?:{alt(entry['lead'])}) ){{0,3}}"
    obj = (
        rf"(?:(?:{alt(entry['determiners'])}) )?(?:{alt(entry['objects'])})"
        rf"(?: (?:{alt(entry['tails'])}))?"
    )
    return re.compile(
        rf"{lead}(?:{alt(entry['heard'])}) (?:(?:all )?{obj}|{alt(entry['bare'])})"
    )


def load_aliases(path):
    """The compiled alias table in the JSON file `path`; no aliases when the file is absent
    (the installed relay without it still runs), a ValueError on one that is malformed."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return NO_ALIASES
    table = {k.lower(): v.lower() for k, v in raw.get("replace", {}).items()}
    replace = (
        re.compile(rf"(?<![a-z0-9])(?:{alt(table)})(?![a-z0-9])") if table else None
    )
    bent = tuple((bent_pattern(e), normalize(e["to"])) for e in raw.get("bent", []))
    return Aliases(replace, table, bent)


ALIASES = load_aliases(ALIASES_PATH)


def alias(core, aliases=None):
    """`core` (a normalised utterance) with every aliased word or phrase replaced, whole words
    only; the same text when none is in it."""
    a = aliases or ALIASES
    return a.replace.sub(lambda m: a.table[m.group(0)], core) if a.replace else core


def first_intent(core, origin):
    """The first INTENTS row that covers all of `core`, as an Intent, or None."""
    if not core or (core in WAKE_ONLY and origin != "wake"):
        return None
    for name, patterns, handler in INTENTS:
        m = first_match(core, patterns)
        if not m:
            continue
        if name == "call_start" and origin != "wake":
            return None  # room talk in a follow window must not start call mode
        return Intent(name, handler, m.groupdict(), core)
    return None


LEARNED_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "aliases.learned.json"
)
# Origins a learned entry that is not tied to playing music may serve.
LEARNED_ORIGINS = frozenset({"wake", "follow"})


class LearnedEntry(NamedTuple):
    heard: str  # the whole normalised utterance the recogniser wrote
    to: str  # the normalised command phrase it meant
    while_playing: bool  # applies only while music plays


def learned_entry(raw):
    """The LearnedEntry for one row of the learned file, or None when the row is not a
    {"heard": str, "to": str} whose `to` is a command the patterns know."""
    if not isinstance(raw, dict):
        return None
    heard, to = raw.get("heard"), raw.get("to")
    if not isinstance(heard, str) or not isinstance(to, str):
        return None
    heard, to = normalize(heard), normalize(to)
    if not heard or first_intent(to, "wake") is None:
        return None
    return LearnedEntry(heard, to, raw.get("while_playing") is True)


def load_learned_file(path):
    """The rows of the "learned" list in the JSON file `path`; a ValueError, KeyError,
    TypeError or OSError when the file cannot be read as that."""
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)["learned"]
    if not isinstance(rows, list):
        raise TypeError("learned is not a list")
    return rows


def file_stamp(path):
    """(mtime_ns, size) of the file `path`, or None when there is none (or it cannot be
    read, after a note on stderr: a missing file is the normal state and says nothing)."""
    if not os.path.isfile(path):
        return None
    try:
        st = os.stat(path)
    except OSError as e:
        print(f"iris_intents: cannot stat {path}: {type(e).__name__}", file=sys.stderr)
        return None
    return (st.st_mtime_ns, st.st_size)


class LearnedAliases:
    """The entries of one learned-aliases file, cached by (mtime_ns, size) of the file and
    reloaded when that changes. Never raises: a missing file has no entries, a malformed one
    is logged once per version to stderr and has none."""

    def __init__(self, path):
        self.path = path
        self.stamp = None
        self.entries = ()

    def current(self):
        """The LearnedEntry tuple for the file as it is now."""
        stamp = file_stamp(self.path)
        if stamp != self.stamp:
            self.stamp = stamp
            self.entries = self.reload() if stamp else ()
        return self.entries

    def reload(self):
        """The entries of the file, or () after a note on stderr when it cannot be read."""
        try:
            rows = load_learned_file(self.path)
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(
                f"iris_intents: ignoring {self.path}: {type(e).__name__}",
                file=sys.stderr,
            )
            return ()
        return tuple(e for e in map(learned_entry, rows) if e)


LEARNED = LearnedAliases(LEARNED_PATH)


def entry_applies(entry, origin, playing):
    """Whether a learned `entry` may run for a session of `origin`: with while_playing only
    when `playing` is given and true, otherwise only for the LEARNED_ORIGINS."""
    if entry.while_playing:
        return playing is not None and playing()
    return origin in LEARNED_ORIGINS


def learned_intent(core, origin, playing, learned):
    """The Intent of the learned entry whose `heard` is the whole of `core`, or None. An
    entry with while_playing needs `playing` given and true (called only when one matched);
    any other entry serves the wake and follow origins only."""
    for e in learned.current():
        found = e.heard == core and entry_applies(e, origin, playing)
        if found:
            return first_intent(e.to, origin)
    return None


def once(playing):
    """`playing` wrapped so the relay's probe runs at most once per match, or None."""
    if playing is None:
        return None
    seen = []

    def probe():
        if not seen:
            seen.append(bool(playing()))
        return seen[0]

    return probe


def match(text, origin="wake", playing=None, aliases=None, learned=None):
    """The Intent for a whole-utterance command, or None (send it to Hermes). `origin` is
    the session's origin from the listener; a bare "play" needs "wake".

    The spoken-word aliases (aliases.json) are applied here, and only here: the aliased words
    are matched first, but an intent that takes free text (`play_named`, `play_artist`) is
    taken from the words as heard, so "play lamb of god" is never a search for "lamp of god".
    A whole utterance that is a command with its first sound lost ("or the songs") is that
    command only when `playing()` says music is playing; `playing` is called at most once and
    only for such an utterance. With no `playing` it never matches.

    Last come the learned aliases (`aliases.learned.json`, see `LearnedAliases`): a whole
    utterance a past week showed to be a misheard command. They share the one `playing` call."""
    a = aliases or ALIASES
    core = normalize(text)
    found = first_intent(alias(core, a), origin)
    if found and not FREE_TEXT & set(found.args):
        return found
    found = first_intent(core, origin)
    if found:
        return found
    probe = once(playing)
    return bent_intent(core, origin, probe, a) or learned_intent(
        core, origin, probe, learned or LEARNED
    )


def bent_intent(core, origin, playing, aliases):
    """The Intent of the "bent" command that is the whole of `core`, or None: only when
    `playing` is given and says music is playing (it is called only when one matches)."""
    if playing is None:
        return None
    command = next((c for pattern, c in aliases.bent if pattern.fullmatch(core)), None)
    return first_intent(command, origin) if command and playing() else None


# name -> (handler, the argument names its patterns fill), for the listener's intents.
ROWS = {
    name: (handler, frozenset(g for p in patterns for g in p.groupindex))
    for name, patterns, handler in INTENTS
}
# the intents whose argument is free text (a song or artist name): never matched on aliased words
FREE_TEXT = frozenset({"q"})
DIGITS = re.compile(r"[0-9]{1,3}")
COUNT = re.compile(NUM)  # what the timer patterns accept as a count, and nothing else
UNIT_WORD = re.compile(UNIT)
Q_MAX = 200  # characters of a name to search for; longer is not a song or artist name


def missing_arg(name, args):
    """Why `args` lack what intent `name` needs, or "" when they have it."""
    if name in ("play_named", "play_artist"):
        q = args.get("q", "").strip()
        return "" if 0 < len(q) <= Q_MAX else "bad q"
    if name == "set_volume":
        n = args.get("n", "")
        return "" if DIGITS.fullmatch(n) and int(n) <= 100 else "bad n"
    if name == "timer_set":
        return bad_duration(args)
    if name == "call_start" and "n" in args:
        return "" if COUNT.fullmatch(args["n"]) else "bad n"
    return ""


def call_minutes(args):
    """The length in minutes a call_start intent asks for, clamped to CALL_MIN..CALL_MAX, or
    None when it names none (the relay's default applies)."""
    n = args.get("n") or ""
    count = int(n) if n.isdigit() else NUMBER_WORDS.get(n)
    return None if count is None else max(CALL_MIN, min(CALL_MAX, count))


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
    if intent.name == "call_start" and origin != "wake":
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


def heard_command(text, playing=None):
    """The Intent a session without a wake phrase ("heard", "armed") may run, or None
    (drop it): a HEARD_OK intent whose text also holds a media word. `playing` is as for
    `match`."""
    intent = match(text, "heard", playing)
    if intent and allowed(intent, "heard") and has_media_word(intent.text):
        return intent
    return None
