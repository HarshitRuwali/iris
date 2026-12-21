"""Timers, reminders and clock alarms. The relay owns the timers (they live in its memory
and speak when due), so this skill returns the relay's own timer command, an intent. A clock
alarm ("wake me at 7:30") is a timer for the time left until the next 7:30; the relay's
timer takes a whole count of seconds (up to 999), minutes (up to 999) or hours, so a
distance of more than about 16 minutes is rounded to the nearest minute, and one of more
than about 16 hours that is not a whole number of hours is the agent's (Decline)."""

import datetime
import re

from ..core import Decline, Result

NAME = "timer"
DESCRIPTION = (
    "Timers, reminders and alarms: set one for a duration (hours, minutes, seconds, "
    "up to 24 hours) with an optional reminder text, set an alarm at a clock time, "
    "cancel the latest, or say how long is left."
)
ARGS = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["set", "alarm", "cancel", "left"]},
        "hours": {"type": "integer", "minimum": 0, "maximum": 24},
        "minutes": {"type": "integer", "minimum": 0, "maximum": 1440},
        "seconds": {"type": "integer", "minimum": 0, "maximum": 86400},
        "at": {"type": "string", "maxLength": 5},  # "07:30", 24 hour clock
        "what": {"type": "string", "minLength": 1, "maxLength": 120},
    },
    "required": ["action"],
}
DAY_S = 24 * 3600
COUNT_MAX = 999  # the most a count of the relay's timer pattern holds
CLOCK = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")


def count_unit(seconds):
    """(count, unit) the relay's timer takes for `seconds`: whole hours or minutes when it
    is exactly that, else seconds up to 999, else the nearest minute up to 999; None when
    it is longer than that and not a whole number of minutes (the agent's cron does it)."""
    for size, unit in ((3600, "hours"), (60, "minutes")):
        if seconds % size == 0 and seconds // size <= COUNT_MAX:
            return str(seconds // size), unit
    if seconds <= COUNT_MAX:
        return str(seconds), "seconds"
    minutes = round(seconds / 60)
    return (str(minutes), "minutes") if minutes <= COUNT_MAX else None


def seconds_until(clock_text, now):
    """Seconds from `now` to the next time the clock reads `clock_text` ("7:30"), 1 to a
    day, and the hour and minute it names; None when it is not a clock time."""
    found = CLOCK.fullmatch(clock_text.strip())
    if not found:
        return None
    hour, minute = int(found.group(1)), int(found.group(2))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    return round((target - now).total_seconds()), hour, minute


def timer_intent(seconds, what):
    counted = count_unit(seconds) if 1 <= seconds <= DAY_S else None
    if counted is None:
        raise Decline()
    args = {"n": counted[0], "u": counted[1]}
    if what:
        args["what"] = what
    return {"name": "timer_set", "args": args}


def run(args, ctx):
    action, what = args["action"], args.get("what", "")
    if action == "cancel":
        return Result("", focus="timer", intent={"name": "timer_cancel", "args": {}})
    if action == "left":
        return Result("", focus="timer", intent={"name": "timer_left", "args": {}})
    if action == "alarm":
        found = seconds_until(args.get("at", ""), ctx.now())
        if found is None:
            raise Decline()
        seconds, hour, minute = found
        label = f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"
        return Result(
            "",
            focus="timer",
            intent=timer_intent(seconds, what or f"your {label} alarm"),
        )
    seconds = (
        args.get("hours", 0) * 3600
        + args.get("minutes", 0) * 60
        + args.get("seconds", 0)
    )
    return Result("", focus="timer", intent=timer_intent(seconds, what))
