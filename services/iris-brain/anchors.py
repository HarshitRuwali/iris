"""Lexical anchors: the words a transcript must hold before a skill that acts may run.

A speech recogniser turns noise into words, and a model asked to pick a skill for noise
will sometimes pick one ("See it's it." became a lamp command). So a skill that changes a
device or writes something is run only when the transcript itself carries a word that
belongs to it, or the conversation is already about that thing (the focus). The check is
plain Python on the words, never a model's opinion. Without an anchor the request goes to
the agent, which can ask what was meant. Read-only skills (weather, time, mail, ...) need
none: a wrong guess there costs a wrong sentence, not a changed light."""

import re

WORD = re.compile(r"[a-z']+")

# the lamp, as the recogniser also writes it ("lamb", "lump"), then its looks and modes
LAMP = {"lamp", "lamps", "light", "lights", "lamb", "lump"} | {
    "warm", "cozy", "night", "candle", "white", "daylight", "reading", "sunset",
    "ocean", "forest", "rose", "lavender",
    "party", "disco", "chill", "rainbow", "breathe",
}  # fmt: skip
MUSIC = {
    "music", "song", "songs", "track", "tracks", "play", "playing", "pause", "paused",
    "resume", "skip", "next", "previous", "volume", "louder", "quieter", "mute",
    "unmute", "spotify", "artist", "album",
}  # fmt: skip
TIMER = {
    "timer", "timers", "alarm", "remind", "reminder", "minute", "minutes", "hour",
    "hours", "second", "seconds", "countdown", "cancel", "left", "wake",
}  # fmt: skip
CALENDAR_ADD = {"add", "put", "schedule", "remind", "book", "block"}


def words(text):
    return set(WORD.findall(text.lower()))


def lamp(args, said, focus):
    return focus == "lamp" or bool(said & LAMP)


def music(args, said, focus):
    return focus == "music" or bool(said & MUSIC)


def timer(args, said, focus):
    return focus == "timer" or bool(said & TIMER)


def calendar(args, said, focus):
    """Only adding is checked: reading the calendar changes nothing."""
    return args.get("action") != "add" or bool(said & CALENDAR_ADD)


def may_act(text, focus=None):
    """True when the words (or the focus) could anchor a skill that acts: such a request
    may be a lamp, music, timer or calendar command, so the relay does not start a Hermes
    run beside the brain for it (Hermes has the same tools and could act twice)."""
    said = words(text)
    return bool(
        focus in ("lamp", "music", "timer")
        or said & (LAMP | MUSIC | TIMER | CALENDAR_ADD)
    )


CHECKS = {"lamp": lamp, "music": music, "timer": timer, "calendar": calendar}


def anchored(skill, args, text, focus=None):
    """True when `text` (or the active `focus`) holds an anchor for `skill`, or the skill
    needs none."""
    check = CHECKS.get(skill)
    return True if check is None else check(args or {}, words(text), focus)
