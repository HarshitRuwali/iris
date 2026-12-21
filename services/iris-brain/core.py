"""The types every part of iris-brain shares: what a skill returns, what it is given, and
the outcome of routing one request. Standard library only."""

import datetime
import os
import pathlib
import subprocess
import time
from typing import Any, NamedTuple


class Decline(Exception):
    """Raised by a skill that cannot do this request (arguments it cannot use, a thing it
    does not know): the request goes to the agent, as if the router had said so."""


class Result(NamedTuple):
    """What a skill hands back to the relay.

    text:   the reply, always non-empty for a reply (it is posted; `speak` decides whether it
            is also said). Empty only when `intent` is set: the relay's handler replies.
    speak:  True to say `text` aloud; False posts it only (a lamp or music command that
            worked says so by working).
    work:   True when `text` holds content from his work. The relay never posts it to the
            personal room and never remembers it (see the relay's brain hook).
    focus:  the subject this action makes the conversation's focus ("lamp", "music",
            "timer"), or None.
    intent: a command the relay runs itself, {"name": ..., "args": {...}} in the shape of
            the listener's intent (iris_intents.listener_intent checks it). Used for what
            the relay owns: the player and the timers. Nothing else is set with it.
    confirm: (do, declined) for an action that must be confirmed first: `text` is then the
            question (it ends with "yes or no?"), `do()` performs the action and returns the
            Result to say, `declined` is what is said on a "no". The relay asks the question
            through its own yes/no flow and calls `do` only on a spoken yes; nothing has
            been done when this is returned.
    """

    text: str
    speak: bool = True
    work: bool = False
    focus: str | None = None
    intent: dict | None = None
    confirm: tuple | None = None


class Context:
    """What a skill may touch, so a test can replace each of it. Nothing here is a secret.

    runner   subprocess.run or a stand-in; `run` calls it
    now      a callable giving the current datetime (local time)
    env      the environment mapping (settings such as IRIS_LAMP_BIN are read from it)
    home     the home directory
    data_dir the iris data directory (IRIS_DATA_DIR, default ~/.local/share/iris)
    weather  the relay's iris_weather module (forecast, spoken, desc, degrees), or None
    alerts   a reader with `latest(limit)` for the infra alerts (see skills/alerts.py), or
             None for the default file reader
    weak     True when the wake was a sound-alike of her name, not the name (keyword only)
    busy     how many utterances without a wake phrase were heard just before the wake
             (keyword only); the router tells the model both
    """

    SEAMS = ("runner", "now", "env", "home", "data_dir", "weather", "alerts")

    def __init__(
        self, text="", origin="wake", focus=None, *, weak=False, busy=0, **seams
    ):
        extra = set(seams) - set(self.SEAMS)
        if extra:
            raise TypeError(f"unknown Context setting: {min(extra)}")
        self.text, self.origin, self.focus = text, origin, focus
        self.weak, self.busy = weak, busy  # how the listener heard the wake, see route
        self.runner = seams.get("runner", subprocess.run)
        self.now = seams.get("now", datetime.datetime.now)
        env = seams.get("env")
        self.env = os.environ if env is None else env
        home = seams.get("home")
        self.home = pathlib.Path(home) if home else pathlib.Path.home()
        configured = self.env.get("IRIS_DATA_DIR")
        self.data_dir = pathlib.Path(
            seams.get("data_dir") or configured or self.home / ".local/share/iris"
        )
        self.weather = seams.get("weather")
        self.alerts = seams.get("alerts")

    def run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
        """Run a command with no stdin, capturing text; raises what subprocess raises
        (OSError, TimeoutExpired). The caller decides what a failure is."""
        return self.runner(
            cmd,
            env=dict(self.env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def program(self, setting: str, default: str) -> str:
        """The path of a command: the environment setting `setting`, else `default` under
        the home directory (`~/.local/bin/<default>`)."""
        return self.env.get(setting) or str(self.home / ".local/bin" / default)


class Routed(NamedTuple):
    """The outcome of iris_brain.route for one request.

    kind:   "intent" (tier 0: `intent` is an iris_intents.Intent), "skill" (tier 1: `result`
            is the skill's Result), "ignore" (tier 1: the words were not meant for Iris, the
            relay drops them) or "agent" (tier 2: nothing here answers it).
    tier:   0, 1 or 2.
    skill:  the skill's name, or the intent's name for tier 0, or "-".
    model:  the model that picked the skill, or "-".
    ms:     milliseconds from the start of routing to the end (the skill ran included).
    reason: for "agent", a fixed word saying why (never his words).
    """

    kind: str
    tier: int
    skill: str = "-"
    model: str = "-"
    ms: int = 0
    result: Result | None = None
    intent: Any = None
    reason: str = ""

    @property
    def line(self) -> str:
        """The metrics line the relay logs: one per request."""
        return f"brain: tier={self.tier} skill={self.skill} ms={self.ms} model={self.model}"


def millis(since: float) -> int:
    """Milliseconds since the monotonic time `since`."""
    return round((time.monotonic() - since) * 1000)
