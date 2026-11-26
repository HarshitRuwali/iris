"""The personal calendar through `iris-mail`: today, what is coming up, a search by words,
and adding one event. Adding is never done on the first hearing: the skill returns the
title, day and time as a question and the relay creates the event only after a spoken yes
(Result.confirm), so a misheard title or time is caught before it is written. Not signed in
is said plainly (see _irismail)."""

import datetime
import re

from ..core import Decline, Result
from ._irismail import ACCOUNT, call, glance, refusal
from ._text import clip

NAME = "calendar"
DESCRIPTION = (
    "Personal Google calendar: what is on today, what is coming up in the next hours, "
    "find an event by words, or add an event (title, start as local ISO date and time, "
    "length in minutes). Cannot edit or delete events."
)
ARGS = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["today", "upcoming", "find", "add"]},
        "hours": {"type": "integer", "minimum": 1, "maximum": 720},
        "days": {"type": "integer", "minimum": 1, "maximum": 365},
        "text": {"type": "string", "minLength": 1, "maxLength": 80},
        "title": {"type": "string", "minLength": 1, "maxLength": 120},
        "start": {"type": "string", "minLength": 16, "maxLength": 25},
        "minutes": {"type": "integer", "minimum": 1, "maximum": 1440},
    },
    "required": ["action"],
}
START = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?")
DEFAULT_MINUTES = 60


def spoken_start(when):
    hour = when.hour % 12 or 12
    ampm = "AM" if when.hour < 12 else "PM"
    return f"{when:%A %B} {when.day} at {hour}:{when.minute:02d} {ampm}"


def create(title, start, minutes, when, ctx):
    """Create the event (after the yes) and say what happened."""
    # --opt=value: a title that starts with a dash is still a value
    done = call(
        ctx,
        [
            "calendar",
            "add",
            "--account",
            ACCOUNT,
            f"--title={title}",
            f"--start={start}",
            f"--minutes={minutes}",
        ],
    )
    if done.status == "ok":
        return Result(f"Added {clip(title, 80)} on {spoken_start(when)}.")
    if done.status == "fail" and done.why:
        return Result(f"The calendar refused that: {clip(done.why, 120)}.")
    return Result(refusal(done, "Calendar"))


def add(args, ctx):
    """The question to put to him: nothing is created until he says yes."""
    title, start = args.get("title", "").strip(), args.get("start", "")
    if not title or not START.fullmatch(start):
        raise Decline()
    try:
        when = datetime.datetime.fromisoformat(start)
    except ValueError:
        raise Decline() from None
    minutes = args.get("minutes", DEFAULT_MINUTES)
    question = f"Add {clip(title, 80)} on {spoken_start(when)} for {minutes} minutes. Yes or no?"
    return Result(
        question,
        confirm=(
            lambda: create(title, start, minutes, when, ctx),
            "Okay, I did not add it.",
        ),
    )


def read_command(args):
    """The iris-mail arguments that read the calendar for `args`; Decline when a search
    has no words."""
    action = args["action"]
    if action == "today":
        return ["calendar", "today", "--account", ACCOUNT]
    if action == "upcoming":
        hours = args.get("hours", 24)
        return ["calendar", "upcoming", f"--hours={hours}", "--account", ACCOUNT]
    text = args.get("text", "").strip()
    if not text:
        raise Decline()
    days = args.get("days", 14)
    # after "--" the words are a value even when they start with a dash
    return ["calendar", "find", f"--days={days}", "--account", ACCOUNT, "--", text]


def run(args, ctx):
    if args["action"] == "add":
        return add(args, ctx)
    done = call(ctx, read_command(args))
    if done.status != "ok":
        return Result(refusal(done, "Calendar"))
    return Result(glance(done.out) or "The calendar has nothing to say.")
