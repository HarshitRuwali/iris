"""The desk lamp: runs `iris-lamp` (IRIS_LAMP_BIN, default ~/.local/bin/iris-lamp), the
command that talks to the lamp over Bluetooth. The command checks the names and values
itself; an exit status of 2 is a bad request, 1 a lamp that did not answer."""

import subprocess

from ..core import Decline, Result
from ._text import first_line, tokens

NAME = "lamp"
DESCRIPTION = (
    "Desk RGB lamp: on, off, toggle, a look by name (warm, cozy, night, candle, white, "
    "daylight, reading, sunset, ocean, forest, rose, lavender or a colour), brightness, "
    "party modes (party, disco, chill, rainbow, breathe), music mode, or its state."
)
ACTIONS = (
    "on",
    "off",
    "toggle",
    "preset",
    "brightness",
    "color",
    "party",
    "music",
    "status",
)
ARGS = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        # preset or colour name, brightness 0 to 100 or up/down, "R G B", a party name or
        # "off", a music sensitivity; absent for on, off, toggle and status
        "value": {"maxLength": 40},
    },
    "required": ["action"],
}
LAMP_S = 12  # the daemon answers at once; a lamp with no daemon connects for up to 25 s
NO_VALUE = ("on", "off", "toggle", "status")
NEEDS_VALUE = ("preset", "brightness", "color")
VALUE_WORDS = {"preset": 1, "brightness": 1, "color": 3, "party": 1, "music": 1}


def command_line(args, ctx):
    """The argv for `args`, or raise Decline when the request does not fit the command."""
    action = args["action"]
    value = args.get("value")
    argv = [ctx.program("IRIS_LAMP_BIN", "iris-lamp"), action]
    if action in NO_VALUE:
        if value not in (None, ""):
            raise Decline()
        return argv
    if value in (None, ""):
        if action in NEEDS_VALUE:
            raise Decline()
        return argv
    words = tokens(value, VALUE_WORDS[action])
    if words is None:
        raise Decline()
    return argv + words


def run(args, ctx):
    argv = command_line(args, ctx)
    try:
        done = ctx.run(argv, LAMP_S)
    except FileNotFoundError:
        return Result("The lamp command is not installed.")
    except subprocess.TimeoutExpired:
        return Result("The lamp is taking too long to answer.")
    except OSError:
        return Result("I could not run the lamp command.")
    said = first_line(done.stdout)
    if done.returncode == 0:
        if args["action"] == "status":
            return Result(
                f"The lamp is {said}." if said else "No lamp state yet.", focus="lamp"
            )
        # a command that worked is posted, not said: the light changing is the answer
        return Result(f"Lamp: {said or args['action']}.", speak=False, focus="lamp")
    if done.returncode == 2:
        return Result("I do not know that lamp setting.")
    return Result("The lamp did not answer.")
