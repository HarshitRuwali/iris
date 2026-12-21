"""The time and the date, from the clock of the machine."""

from ..core import Result

NAME = "time"
DESCRIPTION = "What time it is, what day or date it is today, or both."
ARGS = {
    "type": "object",
    "properties": {"what": {"type": "string", "enum": ["time", "date", "both"]}},
}


def say_time(now):
    hour = now.hour % 12 or 12
    if now.minute == 0:
        return f"It's {hour} o'clock."
    return f"It's {hour}:{now.minute:02d}."


def say_date(now):
    return f"It's {now:%A}, {now:%B} {now.day}."


def run(args, ctx):
    now, what = ctx.now(), args.get("what", "time")
    if what == "date":
        return Result(say_date(now))
    if what == "both":
        return Result(f"{say_time(now)} {say_date(now)}")
    return Result(say_time(now))
