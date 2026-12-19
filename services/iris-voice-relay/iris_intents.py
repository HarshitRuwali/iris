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
for "lamp", "party more", a lost first sound of "pause the music"); `match` applies it (and
`context_match` for a lamp follow-up), and nothing else rewrites a transcript for matching:
the only other repair is the one-edit slip in a look name, a rule and not a word list. Hermes
always gets the transcript as heard.
The file is libs/iris-intents/data/aliases.json, which the Rust grammar embeds; beside this
module it is a link to that one file.
`aliases.learned.json` is the machine-written twin (tools/iris-learn): whole misheard
utterances that meant a known command. It lives in the data directory (IRIS_DATA_DIR, default
~/.local/share/iris), not beside this file; one left beside it by an earlier install is read
only while the data directory has none. It is reloaded when its mtime or size changes, so a
running relay picks up new entries; a missing file is no entries and a malformed one is logged
once to stderr and ignored.

Basic mode: only sessions that carried a wake phrase ("wake", or "follow", the speech right
after one) are conversation. The two origins without a wake phrase may be the TV:
  - "heard": one short utterance with a media word, said outside any conversation window;
  - "armed": speech in the short answer window the relay opens after it asks a yes/no
    question (the relay itself decides whether it answers that question).
Both may run only the music and volume commands in HEARD_OK, and only when the words that
were said hold a media word (MEDIA_WORDS), so a bare "pause" or "next" never runs; an alias
that rewrites the words ("or all" to "pause the music") does not supply one. One more intent
may run from them: `play_playlist` (HEARD_IN_CONTEXT), only while the relay's `in_context` probe
says music is going (a wake or follow session ran a music command lately, or the player is
playing), because the playlist's name is free text. `allowed(intent, origin, in_context)` is that
set check and `heard_command(text, playing, in_context)` the whole rule. Nothing else from these
origins is acted on.

The lamp commands (lamp_*: "lamp on", "turn off the lights", "make the lamp warm", "party mode")
need the words "lamp", "light(s)" or a party name in the sentence and are not in HEARD_OK: a
session without a wake phrase may be the TV ("turn off the lights" is a line in a film), so
the lamp answers only to wake and follow sessions, whoever is speaking; "party" and the other
mode names never reach the music commands (every music pattern needs a play, pause or similar
verb), and "stop" alone still stops speech.

Follow-ups that depend on what was just done ("chill", "brighter", "next", "add five
minutes", "again", and a "stop" that means the party or the music) are not in INTENTS: they
live in CONTEXT_ROWS and run only through `context_match(text, origin, subject, ...)`, which
the relay calls while its focus (the subject of the last action: lamp, music or timer) has
not expired. A mishearing of a lamp phrase ("lamb", "party more", "chilly") is a row of
aliases.json like any other; a one-letter slip in a look name is repaired only for lamp rows,
see `fuzzy_lamp`. The listener's early close does not use either (it never needs the focus);
the Rust grammar of libs/iris-intents has both, and the parity run (test_intents_parity.py,
next to this relay's tests) holds it to this module.

To add an intent, add one row to INTENTS (name, patterns, handler) and a `do_<handler>`
method on `Local` in iris_voice_relay.py. Patterns run against the normalised text: lower
case, no punctuation or apostrophes, "what's" written "what is", "%" written " percent".
"""

import difflib
import json
import os
import re
import sys
import unicodedata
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
# A playlist name said before the word "playlist" ("play the chill playlist"): not a
# determiner or "songs ..." (that is the request's own words), and no "from" in it ("play party
# music from my playlist" names no playlist).
# A place in the queue is no name: "switch to the next playlist" is the player's, not a list "next".
PLAYLIST_REFERENCE = r"(?:the next|next|the previous|previous|the last|last|another)"
LEAD_NAME = (
    rf"(?!{PLAYLIST_REFERENCE} playlist(?: |$))"
    r"(?P<q>(?!(?:the|my|some|songs|music|tracks|from) )(?!from )[^ ]+(?: (?!from )[^ ]+)*?)"
)
# The name after the word "playlist", unless that is all a place in the queue.
PLAYLIST_NAME = rf"(?!{PLAYLIST_REFERENCE}$)(?P<q>.+?)"
# What may follow a playlist's name, as for a track.
PLAY_SUFFIX = (
    r"(?: (?:on|from|in|with|using) (?:my )?spotify)?(?: on the(?: desk)? speaker)?"
)
# A verb that does something else to a playlist is not a misheard "play".
NOT_A_PLAYLIST_VERB = (
    r"(?!(?:add|remove|delete|clear|copy|move|save|share|merge|import|export|rename"
    r"|show|find|open|list|create|make|stop|pause|skip|next|not|dont|no) )"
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
# Intents a session without a wake phrase may also run, but only inside a music context (the
# relay's `in_context` probe: music was started by a wake or follow session lately, or the
# player is playing now): the name of a playlist is free text, so there is no other check on it.
HEARD_IN_CONTEXT = frozenset({"play_playlist"})
# What counts as starting music for that context: a wake or follow session ran one of these.
MUSIC_CONTEXT_INTENTS = frozenset(
    {
        "play_music",
        "play_named",
        "play_artist",
        "play_playlist",
        "resume",
        "next",
        "previous",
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
        "playlist",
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
        # one of his own playlists, by name: before play_artist and play_named, which leave a
        # playlist request alone. The misheard verb ("leave from the playlist X", "songs from
        # the playlist X" once "please" is stripped) is one optional word of anything but a
        # verb that changes a playlist.
        "play_playlist",
        rows(
            rf"play(?: me)?(?: some| the)?(?: songs| music| tracks)? from(?: the| my)? playlist"
            rf" {PLAYLIST_NAME}{PLAY_SUFFIX}",
            rf"play(?: the| my)? playlist {PLAYLIST_NAME}{PLAY_SUFFIX}",
            rf"play(?: me)?(?: some| the)?(?: songs| music| tracks)? from(?: the| my)?"
            rf" {LEAD_NAME} playlist{PLAY_SUFFIX}",
            rf"play(?: the| my)? {LEAD_NAME} playlist{PLAY_SUFFIX}",
            rf"(?:switch|change)(?: it| the music| the playlist)? to(?: the| my)? playlist"
            rf" {PLAYLIST_NAME}{PLAY_SUFFIX}",
            rf"(?:switch|change)(?: it| the music| the playlist)? to(?: the| my)?"
            rf" {LEAD_NAME} playlist{PLAY_SUFFIX}",
            rf"put on(?: the| my)? playlist {PLAYLIST_NAME}{PLAY_SUFFIX}",
            rf"put on(?: the| my)? {LEAD_NAME} playlist{PLAY_SUFFIX}",
            rf"(?:{NOT_A_PLAYLIST_VERB}[a-z0-9]+ )?(?:songs |music )?from(?: the| my)? playlist"
            rf" {PLAYLIST_NAME}{PLAY_SUFFIX}",
        ),
        "play_playlist",
    ),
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
        rows(rf"(?:turn|switch|toggle) {LAMP_WORD}"),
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


SPLIT_PLAYLIST = re.compile(r"\b(the|my|a|from|this|that) play list\b")


def normalize(text):
    """Lower case, no punctuation, no wake/filler words at either end."""
    t = text.lower().replace("’", "'").replace("%", " percent ")
    t = re.sub(r"\bwhat(?:'s|s)\b", "what is", t)
    t = re.sub(r"[^a-z0-9 ]", " ", t.replace("'", ""))
    # the recogniser splits "playlist" in two ("from the play list"): one word again
    t = SPLIT_PLAYLIST.sub(r"\1 playlist", " ".join(t.split()))
    return strip_edges(t)


def first_match(core, patterns):
    """The first pattern's match covering all of `core`, or None."""
    for p in patterns:
        m = p.fullmatch(core)
        if m:
            return m
    return None


# ---- lamp mishearings and the focus follow-ups ---------------------------------------------
# Words the speech model writes for the words of a lamp command ("lamb", "chilly", "party
# more") are rows of aliases.json, the one table; `alias` applies it, in `match` and to a lamp
# focus follow-up. What stays in code is the one-edit repair of a look or party mode name
# (`fuzzy_name`), which is a rule and not a list of words.
FUZZY_NAMES = tuple(
    n for n in (*LOOKS, *PARTY_MODES, "brighter", "dimmer") if len(n) >= 5
)
# Words one edit away from a lamp name that are plain words: never read as that name.
NOT_A_LOOK = frozenset(
    {
        "light",
        "lights",
        "right",
        "might",
        "sight",
        "tight",
        "fight",
        "while",
        "write",
        "whine",
        "there",
        "where",
        "these",
        "those",
        "three",
        "other",
        "about",
        "music",
        "songs",
        "track",
        "volume",
        "pause",
        "child",
        "parts",
        "leading",
        "heading",
        "discs",
        "greet",
    }
)
# The words that make a sentence a lamp one (the gate of the one-edit repair and of
# lamp_extra): the same words as LAMP, plural included ("set the lamps to rainbow").
LAMP_WORDS = re.compile(r"\b(?:lamps?|lights?)\b")
# Relay-only phrasings the lamp rows do not have: "change the lamp to party mode", "make the
# lamp disco", "lamp to music" (the listener's grammar has no row for them, so only the relay,
# with a lamp word in the text, reads them). Each is (intent name, patterns); they need no
# mishearing to be repaired first (lamp_extra).
LAMP_EXTRA = (
    (
        "lamp_party",
        rows(
            rf"(?:make|turn|set|change|switch|put) {LAMP_WORD} (?:to |in |into |on )?(?:the )?{PMODE}"
            r"(?: mode)?",
        ),
    ),
    (
        "lamp_music",
        rows(
            rf"{LAMP_WORD} to music(?: mode)?",
            rf"(?:make|turn|set|change|switch) {LAMP_WORD} (?:to )?music(?: mode)?",
        ),
    ),
)


def within_one_edit(a, b):
    """True when `a` and `b` differ by at most one insertion, deletion or substitution."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1 :] == b[i + 1 :]
    return a[i:] == b[i + 1 :]


def fuzzy_name(word):
    """The one lamp name (FUZZY_NAMES) `word` is a one-edit slip of, or `word` itself: only
    words of five or more letters, never a name or a plain word, and only when exactly one
    name fits."""
    if len(word) < 5 or word in FUZZY_NAMES or word in NOT_A_LOOK:
        return word
    near = [n for n in FUZZY_NAMES if within_one_edit(word, n)]
    return near[0] if len(near) == 1 else word


def fuzzy_lamp(core):
    """`core` (normalised) with every word one edit from a look or party mode name
    corrected (fuzzy_name). The caller decides when that is safe: a lamp word in the text,
    or an active lamp focus."""
    return " ".join(fuzzy_name(w) for w in core.split())


def lamp_intent(core, patterns_by_row):
    for name, patterns, handler in patterns_by_row:
        m = first_match(core, patterns)
        if m:
            return Intent(name, handler, m.groupdict(), core)
    return None


LAMP_ROWS = [row for row in INTENTS if row[0].startswith("lamp_")]


def lamp_extra(core):
    """The Intent of a relay-only lamp phrasing (LAMP_EXTRA) that is all of `core`, or None.
    The text must hold the word lamp or light(s)."""
    if not LAMP_WORDS.search(core):
        return None
    for name, patterns in LAMP_EXTRA:
        m = first_match(core, patterns)
        if m:
            return Intent(name, name, m.groupdict(), core)
    return None


def match_repaired_lamp(core):
    """The lamp Intent for `core` once a look name is repaired, or None. `core` has had the
    aliases applied already (match does that), so only the one-edit repair of a look or
    party mode name is left, and only when the text holds the word lamp or light(s). Only
    the lamp rows are tried on a text that was repaired. The relay-only phrasings
    (lamp_extra) are tried on the repaired text, or on the text as it was when nothing
    needed repair."""
    fixed = fuzzy_lamp(core) if LAMP_WORDS.search(core) else core
    found = lamp_intent(fixed, LAMP_ROWS) if fixed != core else None
    return found or lamp_extra(fixed)


LAMP_SUBJECT, MUSIC_SUBJECT, TIMER_SUBJECT = "lamp", "music", "timer"
# The subject an intent acts on: what the relay's focus becomes when a local handler ran.
SUBJECTS = {
    **{name: LAMP_SUBJECT for name, _, _ in LAMP_ROWS},
    **{
        name: MUSIC_SUBJECT
        for name in (
            "pause",
            "resume",
            "play_music",
            "play_named",
            "play_artist",
            "play_playlist",
            "next",
            "previous",
            "now_playing",
            "volume_up",
            "volume_down",
            "set_volume",
            "mute",
            "unmute",
        )
    },
    **{
        name: TIMER_SUBJECT
        for name in ("timer_set", "timer_cancel", "timer_left", "timer_add")
    },
}
# What "again", "more" and "a bit more" repeat: the last directional step of the same subject.
REPEATABLE = {
    "volume_up": MUSIC_SUBJECT,
    "volume_down": MUSIC_SUBJECT,
    "next": MUSIC_SUBJECT,
    "previous": MUSIC_SUBJECT,
    "lamp_brighter": LAMP_SUBJECT,
    "lamp_dimmer": LAMP_SUBJECT,
}
# One short question per subject, for a garbled follow-up (see short_unmatched).
FOCUS_PROMPTS = {
    LAMP_SUBJECT: "Which light setting?",
    MUSIC_SUBJECT: "Louder or quieter?",
    TIMER_SUBJECT: "Sorry, what about the timer?",
}
CONTEXT_ORIGINS = frozenset({"wake", "follow"})
SHORT_MAX_WORDS = 3
# A look said alone is a command in the lamp focus, except the ones that are also what he
# says about a result ("cool", "focus"): those need "make it ..." in front.
BARE_LOOK = "(?P<look>" + "|".join(w for w in LOOKS if w not in ("cool", "focus")) + ")"
NOW = r"(?:(?:now|and|then) )*"
VERB = r"(?:make it|set it to|set it|change it to|change to|switch it to|switch to|go to|go) "
REPEAT = r"(?:again|more|even more|once more|one more time|(?:a )?(?:bit|little)(?: bit)? more)"


class Row(NamedTuple):
    subject: str
    name: str  # the intent name the row produces
    patterns: list  # each must cover the whole text
    fixed: dict  # arguments the row supplies


def row(subject, name, bare=(), verbed=(), plain=(), fixed=None):
    """A context row. `bare` patterns are a command said alone or after "make it", "set it
    to", "go", ... (and after "now", "and", "then"); `verbed` ones only after such a verb;
    `plain` ones only alone, because with a verb in front they would mean something else
    ("go on")."""
    patterns = [re.compile(NOW + p) for p in (*bare, *plain)]
    patterns += [re.compile(NOW + VERB + p) for p in (*bare, *verbed)]
    return Row(subject, name, patterns, fixed or {})


CONTEXT_ROWS = [
    # the lamp: a look, a party mode, brightness, power, "normal"
    row(LAMP_SUBJECT, "lamp_look", bare=[rf"(?:back to )?{BARE_LOOK}"], verbed=[LOOK]),
    row(
        LAMP_SUBJECT,
        "lamp_look",
        plain=[
            r"(?:back to |go back to |return to |reset to )?(?:the )?(?:normal|default|usual)",
            r"reset(?: it)?",
        ],
        fixed={"look": "default"},
    ),
    row(LAMP_SUBJECT, "lamp_party", bare=[rf"(?:the )?{PMODE}(?: mode)?"]),
    row(
        LAMP_SUBJECT,
        "lamp_brighter",
        bare=[rf"{LITTLE}(?:much )?brighter(?: it)?", r"brighten(?: it)?(?: up)?"],
    ),
    row(
        LAMP_SUBJECT,
        "lamp_dimmer",
        bare=[
            rf"{LITTLE}(?:much )?(?:dimmer|darker)(?: it)?",
            r"dim(?: it)?(?: down)?",
        ],
    ),
    row(
        LAMP_SUBJECT,
        "lamp_level",
        bare=[rf"{PCT} percent"],
        verbed=[rf"{PCT}"],
        plain=[rf"(?:brightness )?(?:to |at )?{PCT} percent", rf"brightness {PCT}"],
    ),
    row(
        LAMP_SUBJECT,
        "lamp_on",
        plain=[r"(?:turn |switch |put )?(?:it )?on", r"(?:turn|switch|put) on"],
    ),
    row(
        LAMP_SUBJECT,
        "lamp_off",
        plain=[r"(?:turn |switch |put )?(?:it )?off", r"(?:turn|switch|put) off"],
    ),
    row(LAMP_SUBJECT, "lamp_music", plain=[r"music mode(?: on)?"]),
    # the music: more of the same, or the neighbouring track
    row(
        MUSIC_SUBJECT,
        "next",
        plain=[
            r"another(?: one)?",
            r"next(?: one)?",
            r"skip(?: it)?",
            r"something else",
        ],
    ),
    row(
        MUSIC_SUBJECT,
        "previous",
        plain=[r"back", r"go back", r"previous(?: one)?", r"(?:the )?last one"],
    ),
    row(
        MUSIC_SUBJECT,
        "volume_up",
        plain=[r"up", r"much louder", r"turn it up (?:more|again)"],
    ),
    row(
        MUSIC_SUBJECT,
        "volume_down",
        plain=[r"down", r"much quieter", r"turn it down (?:more|again)"],
    ),
    # the timer: add time, cancel it, how long is left
    row(
        TIMER_SUBJECT,
        "timer_add",
        plain=[
            rf"(?:add|plus|give it|extend it by|extend by|another) {DUR}(?: more| extra| longer)?",
            rf"{DUR} (?:more|extra|longer)",
        ],
    ),
    row(
        TIMER_SUBJECT,
        "timer_cancel",
        plain=[r"(?:cancel|delete|clear|stop|forget)(?: it| that| them)?"],
    ),
    row(
        TIMER_SUBJECT,
        "timer_left",
        plain=[
            r"how (?:long|much longer|much time)(?: is)?(?: left| remaining| to go)?",
            r"time (?:left|remaining)",
            r"how long to go",
        ],
    ),
]
HANDLERS = {name: handler for name, _, handler in INTENTS}
HANDLERS["timer_add"] = "timer_add"
STOP = re.compile(NOW + r"(?:stop|stop it|stop that)")
REPEAT_ASK = re.compile(NOW + REPEAT)


def stop_intent(core, subject, lamp_party):
    """What "stop" means in the focus: end the lamp's party or music mode (only while it is
    in one), pause the music; None leaves it to the global rows (cut off speech)."""
    name = {LAMP_SUBJECT: "lamp_party_stop", MUSIC_SUBJECT: "pause"}.get(subject)
    if name is None or (name == "lamp_party_stop" and not lamp_party):
        return None
    return Intent(name, HANDLERS[name], {}, core)


def repeat_intent(core, subject, last_step):
    """The last directional step again, for "again", "more", "a bit more": only a step of the
    same subject."""
    if last_step and REPEATABLE.get(last_step) == subject:
        return Intent(last_step, HANDLERS[last_step], {}, core)
    return None


def row_intent(core, subject):
    """The first context row of `subject` whose pattern covers `core`, as an Intent, or
    None."""
    for r in CONTEXT_ROWS:
        m = first_match(core, r.patterns) if r.subject == subject else None
        if m:
            args = {k: v for k, v in m.groupdict().items() if v is not None}
            return Intent(r.name, HANDLERS[r.name], {**args, **r.fixed}, core)
    return None


def context_match(text, origin, subject, lamp_party=False, last_step=None):
    """The Intent for a short follow-up that only means something after the last action,
    or None. `subject` is the relay's active focus (LAMP_SUBJECT, MUSIC_SUBJECT or
    TIMER_SUBJECT; anything else gives None), `lamp_party` whether the lamp is in a party
    or music mode, `last_step` the name of the relay's last directional intent ("again",
    "more" and "a bit more" repeat it when it is of the same subject). Only wake and follow
    sessions: one without a wake phrase may be the TV. While the lamp is the focus a lamp
    phrase is read with the aliases applied and its look names matched one edit away."""
    core = (
        normalize(text)
        if origin in CONTEXT_ORIGINS and subject in FOCUS_PROMPTS
        else ""
    )
    if subject == LAMP_SUBJECT:
        core = fuzzy_lamp(alias(core))
    if not core:
        return None
    if STOP.fullmatch(core):
        return stop_intent(core, subject, lamp_party)
    if REPEAT_ASK.fullmatch(core):
        return repeat_intent(core, subject, last_step)
    return row_intent(core, subject)


def subject_of(intent):
    """The focus subject an intent acts on (LAMP_SUBJECT ...), or None."""
    return SUBJECTS.get(intent.name)


def short_unmatched(text, subject):
    """The one short question to ask for a garbled follow-up while `subject` is the focus,
    or None: the text is one to three words that look like a mishearing, not a request
    (REQUEST_WORDS), and the subject has a question (FOCUS_PROMPTS)."""
    words = normalize(text).split()
    if subject not in FOCUS_PROMPTS or not 1 <= len(words) <= SHORT_MAX_WORDS:
        return None
    return None if words[0] in REQUEST_WORDS else FOCUS_PROMPTS[subject]


# A first word that makes a short text a request or a question of its own: it goes to Hermes.
REQUEST_WORDS = frozenset(
    {
        "what",
        "whats",
        "who",
        "whose",
        "when",
        "where",
        "why",
        "how",
        "which",
        "is",
        "are",
        "was",
        "can",
        "could",
        "would",
        "will",
        "do",
        "does",
        "did",
        "tell",
        "show",
        "give",
        "read",
        "check",
        "search",
        "find",
        "look",
        "open",
        "remind",
        "call",
        "send",
        "text",
        "email",
        "play",
        "weather",
        "news",
        "set",
        "add",
        "remove",
        "delete",
        "create",
        "write",
        "turn",
        "switch",
        "put",
        "make",
        "start",
        "stop",
        "pause",
        "resume",
        "thanks",
        "thank",
        "bye",
        "goodbye",
        "yes",
        "no",
        "yeah",
        "yep",
        "nope",
        "okay",
        "sure",
    }
)


def allowed(intent, origin, in_context=None):
    """Whether a session of this `origin` may run `intent` locally. A session without a
    wake phrase ("heard", "armed"; maybe the TV) runs only the music and volume intents in
    HEARD_OK, and the ones in HEARD_IN_CONTEXT while `in_context` (a probe, called only for
    such an intent) says music is going; the other origins run any intent."""
    if origin not in NO_WAKE_ORIGINS or intent.name in HEARD_OK:
        return True
    return intent.name in HEARD_IN_CONTEXT and bool(in_context and in_context())


def has_media_word(core):
    """True when the normalised text holds a player or volume word (MEDIA_WORDS)."""
    return any(w in MEDIA_WORDS for w in core.split())


# ---- naming one of his playlists -------------------------------------------------------------
# The recogniser writes a short or odd name by its sound ("chr c" for an acronym, "richer si
# war"), so a playlist is found by a score and not by equality: see `match_playlist`.
PLAYLIST_ACCEPT = 0.70  # the best score a name needs
PLAYLIST_MARGIN = 0.05  # and the lead it needs over the next name
PLAYLIST_TIGHT_MARGIN = 0.02  # the lead among names that hold the query as whole words
PLAYLIST_SUBSTRING = 0.9  # a name holding the query as whole words scores at least this
SMALL_NUMBERS = {
    w: str(i)
    for i, w in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
            "twenty",
        ]
    )
}
# How the letters a to z are said, in order (an acronym is read out by them: "HRC").
LETTER_NAMES = [
    "ay",
    "bee",
    "see",
    "dee",
    "ee",
    "ef",
    "jee",
    "aitch",
    "eye",
    "jay",
    "kay",
    "el",
    "em",
    "en",
    "oh",
    "pee",
    "cue",
    "ar",
    "es",
    "tee",
    "you",
    "vee",
    "doubleyou",
    "ex",
    "why",
    "zed",
]
# A query of these alone names nothing ("play a playlist").
NOT_A_PLAYLIST_NAME = frozenset(
    {"a", "an", "the", "my", "some", "any", "one", "it", "this", "that"}
)


def plain_name(text):
    """`text` for comparing: NFKD, lower case, only a-z, 0-9 and single spaces (accents,
    apostrophes, emoji and punctuation gone), and the number words zero to twenty written as digits."""
    t = (
        unicodedata.normalize("NFKD", text)
        .lower()
        .replace("'", "")
        .replace("\u2019", "")
    )
    t = "".join(c for c in t if not unicodedata.combining(c))  # accents
    words = re.sub(r"[^a-z0-9 ]", " ", t).split()
    return " ".join(SMALL_NUMBERS.get(w, w) for w in words)


def sound_key(text):
    """A crude sound of `text`: letters only, vowel runs one "a", doubled letters one, "ph" as
    f, "ch", "ck" and "c" as k, z as s, no w."""
    t = re.sub(r"[^a-z]", "", text)
    t = re.sub(r"ph", "f", t)
    t = re.sub(r"[aeiouy]+", "a", t)
    t = re.sub(r"(.)\1+", r"\1", t)
    return (
        t.replace("ch", "c")
        .replace("ck", "k")
        .replace("c", "k")
        .replace("z", "s")
        .replace("w", "")
    )


def name_forms(name):
    """The strings a playlist `name` may be said as: its plain form, and for an acronym-like
    name (two to five letters once only letters are kept, all capitals or no vowel) its
    letters said ("HRC" as "aitch ar see") and spelled ("h r c")."""
    forms = [plain_name(name)]
    letters = re.sub(r"[^A-Za-z]", "", unicodedata.normalize("NFKD", name))
    if 2 <= len(letters) <= 5 and (
        letters.isupper() or not re.search("[aeiou]", letters.lower())
    ):
        forms.append(" ".join(LETTER_NAMES[ord(c) - ord("a")] for c in letters.lower()))
        forms.append(" ".join(letters.lower()))
    return [f for f in forms if f]


def playlist_score(query, name):
    """How well the normalised `query` says the playlist `name`, 0 to 1 (see match_playlist)."""
    flat = query.replace(" ", "")
    plain = plain_name(name)
    if len(plain.replace(" ", "")) < 2:  # "I", "U": said as a name only exactly
        return 1.0 if query == plain else 0.0
    # numbers name the playlist: "daily mix three" is not "Daily Mix 1", "party 2019" not "Party 2025"
    if re.findall(r"\d+", query) != re.findall(r"\d+", plain):
        return 0.0
    best = 0.0
    for form in name_forms(name):
        if query == form:
            return 1.0
        bare = form.replace(" ", "")
        best = max(best, difflib.SequenceMatcher(None, flat, bare).ratio())
        heard, said = sound_key(query), sound_key(form)
        if heard and said:  # two empty sounds (digits only) are not alike
            best = max(best, difflib.SequenceMatcher(None, heard, said).ratio())
        if f" {query} " in f" {form} ":
            best = max(
                best,
                PLAYLIST_SUBSTRING + (1 - PLAYLIST_SUBSTRING) * len(flat) / len(bare),
            )
    return best


def match_playlist(query, playlists):
    """The entry of `playlists` (dicts with a "name") that `query`, as heard, names, or None.
    Every name is scored (playlist_score: the best of a spelling and a sound comparison over
    the forms of the name; the query as whole words inside a name scores at least
    PLAYLIST_SUBSTRING, tighter names higher). The best is taken when it scores at least
    PLAYLIST_ACCEPT and leads the next name by PLAYLIST_MARGIN (PLAYLIST_TIGHT_MARGIN when
    both hold the query as whole words: "taylor" is the short name, not every name with it in).
    A query of one character, or of a determiner alone, takes an exact name only."""
    q = plain_name(query)
    if not q or q in NOT_A_PLAYLIST_NAME:
        return None
    scored = sorted(
        (
            (playlist_score(q, p["name"]), i)
            for i, p in enumerate(playlists)
            if p.get("name")
        ),
        key=lambda t: (-t[0], t[1]),
    )
    if not scored:
        return None
    best, first = scored[0]
    if len(q.replace(" ", "")) < 2:
        return playlists[first] if best >= 1.0 else None
    exact = [p for p in playlists if p.get("name") and plain_name(p["name"]) == q]
    # said exactly: no lead needed ("chill" beside "Chill 2"); the first of a name
    if exact:
        return exact[0]
    if best < PLAYLIST_ACCEPT:
        return None
    return playlists[first] if leads_the_rest(scored, playlists) else None


def leads_the_rest(scored, playlists):
    """Whether the best of `scored` ((score, index), best first) leads the next name by the
    margin. Two entries of one name are one playlist to the voice: the next name is another one."""
    best, first = scored[0]
    rest = [
        t
        for t in scored[1:]
        if plain_name(playlists[t[1]]["name"]) != plain_name(playlists[first]["name"])
    ]
    if not rest:
        return True
    tight = (
        best >= PLAYLIST_SUBSTRING and rest[0][0] >= PLAYLIST_SUBSTRING and best < 1.0
    )
    return best - rest[0][0] >= (PLAYLIST_TIGHT_MARGIN if tight else PLAYLIST_MARGIN)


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


# A replacement may itself hold an aliased phrase ("chilly more" is "chill more", which is
# "chill mode"): the table is applied again to what it produced, this many times in all.
ALIAS_PASSES = 2


def alias(core, aliases=None):
    """`core` (a normalised utterance) with every aliased word or phrase replaced, whole words
    only; the same text when none is in it. The table is applied up to ALIAS_PASSES times, so
    two mishearings in one phrase ("chilly more") are both repaired."""
    a = aliases or ALIASES
    if not a.replace:
        return core
    for _ in range(ALIAS_PASSES):
        fixed = a.replace.sub(lambda m: a.table[m.group(0)], core)
        if fixed == core:
            break
        core = fixed
    return core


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
    return match_repaired_lamp(core)


LEARNED_NAME = "aliases.learned.json"
# Where the learned file lives: the data directory the relay uses (IRIS_DATA_DIR, read once at
# import like the relay does), not the directory of the commands (a PATH directory).
LEARNED_PATH = os.path.join(
    os.environ.get("IRIS_DATA_DIR", os.path.expanduser("~/.local/share/iris")),
    LEARNED_NAME,
)
# Where earlier installs kept it: beside this file. Read only while LEARNED_PATH has no file.
LEGACY_LEARNED_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), LEARNED_NAME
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
    """The entries of one learned-aliases file, cached by (path, mtime_ns, size) of the file
    and reloaded when that changes. `path` is the file; `fallback`, when given, is read only
    while `path` has no file. Never raises: a missing file has no entries, a malformed one is
    logged once per version to stderr and has none."""

    def __init__(self, path, fallback=None):
        self.paths = tuple(p for p in (path, fallback) if p)
        self.stamp = None
        self.entries = ()

    def locate(self):
        """(path, stamp) of the first of the files that exists, or (None, None)."""
        for path in self.paths:
            stamp = file_stamp(path)
            if stamp:
                return path, (path, *stamp)
        return None, None

    def current(self):
        """The LearnedEntry tuple for the file as it is now."""
        path, stamp = self.locate()
        if stamp != self.stamp:
            self.stamp = stamp
            self.entries = self.reload(path) if stamp else ()
        return self.entries

    def reload(self, path):
        """The entries of the file `path`, or () after a note on stderr when it cannot be read."""
        try:
            rows = load_learned_file(path)
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(
                f"iris_intents: ignoring {path}: {type(e).__name__}",
                file=sys.stderr,
            )
            return ()
        return tuple(e for e in map(learned_entry, rows) if e)


LEARNED = LearnedAliases(LEARNED_PATH, LEGACY_LEARNED_PATH)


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
    are matched first, but an intent that takes free text (`play_named`, `play_artist`, and a
    reminder's `what`) is taken from the words as heard, so "play lamb of god" is never a
    search for "lamp of god" and "remind me to feed the lamb" never stores "feed the lamp".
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
# the arguments that are free text (a song or artist name, what a reminder is about): an intent
# with one is never matched on aliased words, so the words are the ones that were said. Every
# other argument is a fixed alternation (a number, a unit, a look, a party mode).
FREE_TEXT = frozenset({"q", "what"})
DIGITS = re.compile(r"[0-9]{1,3}")
COUNT = re.compile(NUM)  # what the timer patterns accept as a count, and nothing else
UNIT_WORD = re.compile(UNIT)
Q_MAX = 200  # characters of a name to search for; longer is not a song or artist name


def missing_arg(name, args):
    """Why `args` lack what intent `name` needs, or "" when they have it."""
    if name in ("play_named", "play_artist", "play_playlist"):
        q = args.get("q", "").strip()
        return "" if 0 < len(q) <= Q_MAX else "bad q"
    if name in ("set_volume", "lamp_level"):
        n = args.get("n", "")
        return "" if DIGITS.fullmatch(n) and int(n) <= 100 else "bad n"
    if name == "timer_set":
        return bad_duration(args)
    if name == "call_start" and "n" in args:
        return "" if COUNT.fullmatch(args["n"]) else "bad n"
    return bad_lamp_arg(name, args)


def bad_lamp_arg(name, args):
    """Why a lamp intent's look or party mode is not one the lamp patterns produce (LOOKS,
    PARTY_MODES), or "" when it is or the intent has neither."""
    if name == "lamp_look":
        return "" if args.get("look") in LOOKS else "bad look"
    if name == "lamp_party":
        return "" if args.get("mode", "party") in PARTY_MODES else "bad mode"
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


def origin_refusal(intent, origin, in_context=None):
    """Why a session of this `origin` may not run `intent` locally, or "" when it may: the
    same rules match() and heard_command() apply. `in_context` is as for `allowed`."""
    core = normalize(intent.text)
    if not allowed(intent, origin, in_context):
        return "origin"
    if origin in NO_WAKE_ORIGINS and not has_media_word(core):
        return "no media word"
    if intent.name == "play_music" and core in WAKE_ONLY and origin != "wake":
        return "origin"
    if intent.name == "call_start" and origin != "wake":
        return "origin"
    return ""


def listener_intent(raw, text, origin, in_context=None):
    """(Intent, "") for the intent the listener sent with a session, or (None, reason)
    when it is invalid (intent_problem) or the relay's own origin rules refuse it
    (origin_refusal). The Intent's text is `text` normalised the way match() does it, so a
    handler reads the same text either way; the relay trusts the listener's name and
    arguments only as far as these checks. `in_context` is as for `allowed`."""
    why = intent_problem(raw)
    if why:
        return None, why
    name = raw["name"]
    intent = Intent(name, ROWS[name][0], dict(raw.get("args", {})), normalize(text))
    why = origin_refusal(intent, origin, in_context)
    return (None, why) if why else (intent, "")


# ---- stop, hold and resume: whole-utterance phrases ----------------------------------------
# The contract with iris-listen (docs/voice/behaviour.md "Stop and hold"): the listener
# writes SPOOL/.barge as `stop`, `hold` or `name` from these same lists, and the relay reads
# the same lists for a session that reaches it. A phrase counts only as the WHOLE utterance
# (said twice is the same phrase: "stop stop"). Apostrophes are dropped before matching.
BARGE_LEAD = frozenset(
    {"hey", "hi", "ok", "okay", "so", "um", "uh", "hmm", "iris", "friday"}
)
BARGE_TRAIL = frozenset({"please", "iris", "friday"})
STOP_PHRASES = frozenset(
    {
        "stop",
        "stop it",
        "stop that",
        "stop talking",
        "cancel",
        "cancel it",
        "cancel that",
        "never mind",
        "nevermind",
        "forget it",
        "forget that",
        "enough",
        "thats enough",
        "shut up",
        "be quiet",
        "quiet",
    }
)
HOLD_PHRASES = frozenset(
    {
        "wait",
        "wait a sec",
        "wait a second",
        "wait a minute",
        "hold on",
        "hold up",
        "one sec",
        "one second",
        "just a sec",
        "just a second",
        "hang on",
        "pause",
    }
)
RESUME_PHRASES = frozenset(
    {
        "go on",
        "continue",
        "carry on",
        "go ahead",
        "resume",
        "keep going",
        "ok go on",
        "okay go on",
        "yes go on",
        "you can continue",
        "please continue",
    }
)


def barge_words(text):
    """The words of `text` for stop, hold and resume matching: lower case, no punctuation or
    apostrophes, leading address words (BARGE_LEAD) and a trailing "please" or her name
    dropped, and a phrase said twice reduced to one."""
    t = re.sub(r"[^a-z0-9 ]", " ", text.lower().replace("\u2019", "").replace("'", ""))
    words = t.split()
    while words and words[0] in BARGE_LEAD:
        words.pop(0)
    while words and words[-1] in BARGE_TRAIL:
        words.pop()
    half = len(words) // 2
    if len(words) % 2 == 0 and half and words[:half] == words[half:]:
        words = words[:half]
    return " ".join(words)


def barge_phrase(text):
    """ "stop", "hold" or "resume" when the whole of `text` is one of those phrases (the
    lists above), else None. Pure; the relay decides whether anything is in flight."""
    core = barge_words(text)
    if core in STOP_PHRASES:
        return "stop"
    if core in HOLD_PHRASES:
        return "hold"
    if core in RESUME_PHRASES:
        return "resume"
    return None


def heard_command(text, playing=None, in_context=None):
    """The Intent a session without a wake phrase ("heard", "armed") may run, or None
    (drop it): a HEARD_OK intent when the words that were said hold a media word, or a
    HEARD_IN_CONTEXT one while `in_context` (as for `allowed`) says music is going. The test
    is on what was said, not on the Intent's text: an alias rewrites "or all" into "pause the
    music", and that "music" is not something he said. `playing` is as for `match`."""
    intent = match(text, "heard", playing)
    if (
        intent
        and allowed(intent, "heard", in_context)
        and has_media_word(normalize(text))
    ):
        return intent
    return None


# ---- the reference for the fast tier: what he usually asks ------------------------------
#
# The fast tier's constant system prompt carries a short list of his usual commands and a few
# sound-alikes, so it can read a garbled far-field transcript by how it sounds. The list is
# built at import from this table and from aliases.json, never typed into the prompt: a phrase
# that the matcher no longer maps to its intent is left out, and `reference_gaps` (a test)
# names the intents the table does not cover. Each entry is (intent name, the phrase shown,
# a concrete utterance the matcher must map to that intent).
REFERENCE = (
    (
        "Music commands",
        (
            ("pause", "pause", "pause the music"),
            ("resume", "resume", "resume the music"),
            ("next", "next", "next song"),
            ("previous", "previous", "previous song"),
            ("now_playing", "what's playing", "what is playing"),
            ("volume_up", "volume up", "volume up"),
            ("volume_down", "volume down", "volume down"),
            ("set_volume", "volume 40", "set volume to 40"),
            ("mute", "mute", "mute"),
            ("play_music", "play music", "play some music"),
            ("play_named", "play <song>", "play hotel california"),
            ("play_artist", "play music by <artist>", "play music by metallica"),
        ),
    ),
    (
        "Lamp commands",
        (
            ("lamp_on", "on", "lamp on"),
            ("lamp_off", "off", "lamp off"),
            ("lamp_brighter", "brighter", "lamp brighter"),
            ("lamp_dimmer", "dimmer", "lamp dimmer"),
            ("lamp_look", "warm, red", "lamp warm"),
            ("lamp_party", "party, disco, rainbow mode", "lamp party mode"),
        ),
    ),
    (
        "Timers",
        (
            ("timer_set", "timer for 5 minutes", "set a timer for 5 minutes"),
            ("timer_cancel", "cancel the timer", "cancel the timer"),
            ("timer_left", "time left", "how long is left on the timer"),
        ),
    ),
    (
        "Also",
        (
            ("time", "what time is it", "what time is it"),
            ("date", "what's the date", "what is the date"),
            ("stop_speech", "stop talking", "stop talking"),
        ),
    ),
)
# Intents that are no usual request to list (pleasantries, call mode, or one the entries above
# already cover in other words, which keeps the reference short); every other INTENTS row must be in REFERENCE.
REFERENCE_SKIPPED = frozenset(
    {
        "thanks",
        "goodbye",
        "good_morning",
        "call_start",
        "call_end",
        "lamp_toggle",
        "lamp_party_stop",
        "unmute",  # said like "mute", which is listed
        "lamp_level",  # "lamp ... percent", said like the other lamp commands
        "lamp_music",
        "play_playlist",  # a free-text name, said like "play <song>"; never a guess
    }
)
# The "replace" targets whose misheard words are shown, and the "bent" words shown for the
# lost first sound of "pause the music" (kept only while aliases.json still lists them).
SOUND_ALIKE_TARGETS = ("lamp",)
SOUND_ALIKE_BENT = ("person", "puzzle")
SOUND_ALIKE_PER_TARGET = 2


def reference_gaps():
    """The INTENTS names that are neither in REFERENCE nor in REFERENCE_SKIPPED: a new
    intent must be listed for the fast tier or skipped on purpose."""
    shown = {name for _, entries in REFERENCE for name, _, _ in entries}
    return sorted({r[0] for r in INTENTS} - shown - REFERENCE_SKIPPED)


def reference_names():
    """The intent names the reference lists: the usual local commands (music, volume, lamp,
    timers, time and date, stop talking). Call start and end, goodbye and the rest of
    REFERENCE_SKIPPED are not among them."""
    return {name for _, entries in REFERENCE for name, _, _ in entries}


def reference_intent(text):
    """The Intent that `text` is when it is one of the usual commands the reference lists
    (matched as a wake session would), else None: what a "Did you mean ...?" guess may be."""
    found = match(text, "wake")
    return found if found is not None and found.name in reference_names() else None


def rewrite_of(text, origin, intent):
    """The words `intent` was matched on when they are not the words said: an alias ("lamb
    off" read as "lamp off"), a repaired lamp look, a bent or learned command. None when the
    intent stands on the words as said (a row of the table covers them whole) or when there
    is no intent. Pure: a repair of the transcript that the relay's own matcher made, for the
    repairs store."""
    core = normalize(text)
    if intent is None or not core:
        return None
    if any(first_match(core, patterns) for _, patterns, _ in INTENTS):
        return None
    return intent.text if intent.text and intent.text != core else None


def transport_or_volume(name):
    """The family of the music intent `name` for telling an undo from a new command: "volume"
    for the volume intents, "transport" for the other music ones; the subject (lamp, timer)
    for the rest, the name itself when it has none."""
    subject = SUBJECTS.get(name)
    if subject == MUSIC_SUBJECT:
        return "volume" if name in VOLUME_INTENTS else "transport"
    return subject or name


VOLUME_INTENTS = frozenset({"volume_up", "volume_down", "set_volume", "mute", "unmute"})


def sound_alikes(path=None):
    """The sound-alike line of the reference from the alias file `path` (default
    ALIASES_PATH): "lamb, lump = lamp", the misheard words of SOUND_ALIKE_TARGETS (single
    words, SOUND_ALIKE_PER_TARGET of each), then the bent words as "person songs, puzzle songs
    = pause the music (while music plays)". "" when the file is absent or has none."""
    try:
        with open(path or ALIASES_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return ""
    parts = []
    table = {k.lower(): v.lower() for k, v in raw.get("replace", {}).items()}
    for target in SOUND_ALIKE_TARGETS:
        heard = [k for k, v in table.items() if v == target and " " not in k]
        if heard:
            parts.append(f"{', '.join(heard[:SOUND_ALIKE_PER_TARGET])} = {target}")
    for entry in raw.get("bent", []):
        words = [w for w in SOUND_ALIKE_BENT if w in entry.get("heard", [])]
        objects = entry.get("objects", [])
        if (
            words
            and "songs" in objects
            and normalize(entry.get("to", "")) == "pause the music"
        ):
            shown = ", ".join(f"{w} songs" for w in words)
            parts.append(f"{shown} = pause the music (while music plays)")
    return "; ".join(parts)


def usual_commands(path=None):
    """The fast tier's reference of his usual commands: one line per family of REFERENCE
    ("Music: pause, resume, ..."), only the phrases the matcher still maps to their intent,
    then the sound-alikes. Pure, and the same bytes on every call (the prompt that holds it
    must stay cacheable)."""
    lines = []
    for family, entries in REFERENCE:
        shown = [
            phrase
            for name, phrase, sample in entries
            if (found := match(sample, "wake")) is not None and found.name == name
        ]
        if shown:
            lines.append(f"{family}: {', '.join(shown)}.")
    alikes = sound_alikes(path)
    if alikes:
        lines.append(f"Sound-alikes: {alikes}.")
    return "\n".join(lines)
