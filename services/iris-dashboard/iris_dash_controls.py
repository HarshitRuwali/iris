"""The dashboard's controls. Every control is an entry in a fixed table: it names the existing
command it runs and the allowlist each argument must pass. Commands are argument lists, never
shell strings, and nothing from a request reaches a command unless it matched an allowlist.
"""

import os
import re
import threading
from pathlib import Path

from iris_dash_core import Cache, redact, run, which

LAMP_TIMEOUT_S = 30.0
MUSIC_TIMEOUT_S = 8.0
RESTART_TIMEOUT_S = 20.0
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")
PRESENCE_MODES = ("away", "home", "auto")
LAMP_SWITCH = ("on", "off")
LAMP_STEPS = ("up", "down")

_lamp_names = Cache(300)
_lock = threading.Lock()  # nosafe: SAFE401


class ControlError(Exception):
    """A request that is refused: unknown control, bad argument or tool not installed."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _lamp_word(line):
    """The look or mode name at the start of an indented `iris-lamp list` line, or None."""
    words = line.split()
    ok = words and NAME_RE.fullmatch(words[0]) and words[0] != "music"
    return words[0] if ok else None


def parse_lamp_list(text):
    """(looks, party modes) from `iris-lamp list` output; only names that look like names."""
    looks, parties, section = [], [], None
    for line in text.splitlines():
        if line.startswith(("looks:", "party modes:")):
            section = looks if line.startswith("looks:") else parties
        elif not line.startswith("  "):
            section = None
        elif section is not None and _lamp_word(line):
            section.append(_lamp_word(line))
    return looks, parties


def lamp_names():
    """(looks, party modes) from the lamp tool itself, cached for five minutes. Empty when it
    cannot be asked, which makes every named lamp control refuse."""

    def fetch():
        r = run(["iris-lamp", "list"], timeout=5)
        return parse_lamp_list(r.out) if r.ok else ([], [])

    return _lamp_names.get("list", fetch)


def corpus_pause_file():
    return Path(
        os.path.expanduser(
            os.environ.get("CORPUS_PAUSE_FILE") or "~/.config/iris/corpus-paused"
        )
    )


def presence_installed():
    return which("iris-presence") is not None


def soloist_ok():
    return which("soloist") is not None


def _int(value, low, high, what):
    if isinstance(value, bool):
        raise ControlError(f"{what} must be a whole number from {low} to {high}")
    if isinstance(value, str) and re.fullmatch(r"\d{1,3}", value):
        value = int(value)
    if not isinstance(value, int) or not low <= value <= high:
        raise ControlError(f"{what} must be a whole number from {low} to {high}")
    return value


def _choice(value, allowed, what):
    if not isinstance(value, str) or value not in allowed:
        raise ControlError(
            f"{what} must be one of: {', '.join(allowed) or 'none available'}"
        )
    return value


def _no_args(args):
    if args:
        raise ControlError("this control takes no arguments")


def _only(args, allowed):
    extra = set(args) - set(allowed)
    if extra:
        raise ControlError(f"unexpected argument: {min(extra)[:24]}")


def _lamp_switch(action, args):
    _no_args(args)
    return ["iris-lamp", action.split(".")[1]], LAMP_TIMEOUT_S


def _lamp_preset(action, args):
    _only(args, ("name",))
    return [
        "iris-lamp",
        "preset",
        _choice(args.get("name"), lamp_names()[0], "name"),
    ], LAMP_TIMEOUT_S


def _lamp_party(action, args):
    _only(args, ("name",))
    modes = lamp_names()[1]
    allowed = [*modes, "off"] if modes else []
    return [
        "iris-lamp",
        "party",
        _choice(args.get("name"), allowed, "name"),
    ], LAMP_TIMEOUT_S


def _lamp_music(action, args):
    _only(args, ("sensitivity",))
    argv = ["iris-lamp", "music"]
    if "sensitivity" in args:
        argv.append(str(_int(args["sensitivity"], 0, 100, "sensitivity")))
    return argv, LAMP_TIMEOUT_S


def _lamp_brightness(action, args):
    _only(args, ("value",))
    value = args.get("value")
    if isinstance(value, str) and value in LAMP_STEPS:
        return ["iris-lamp", "brightness", value], LAMP_TIMEOUT_S
    return [
        "iris-lamp",
        "brightness",
        str(_int(value, 0, 100, "value")),
    ], LAMP_TIMEOUT_S


def _music_verb(action, args):
    _no_args(args)
    return ["soloist", "ctl", action.split(".")[1]], MUSIC_TIMEOUT_S


def _music_volume(action, args):
    _only(args, ("value",))
    return [
        "soloist",
        "ctl",
        "volume",
        str(_int(args.get("value"), 0, 100, "value")),
    ], MUSIC_TIMEOUT_S


def _presence_set(action, args):
    _only(args, ("mode",))
    if not presence_installed():
        raise ControlError("iris-presence is not installed", 404)
    return [
        "iris-presence",
        _choice(args.get("mode"), PRESENCE_MODES, "mode"),
    ], MUSIC_TIMEOUT_S


def _corpus_file(action, args):
    _no_args(args)
    return "file", action.split(".")[1]


def _lamp_restart(action, args):
    _no_args(args)
    return ["systemctl", "--user", "restart", "iris-lamp.service"], RESTART_TIMEOUT_S


BUILDERS = {
    "lamp.on": _lamp_switch,
    "lamp.off": _lamp_switch,
    "lamp.preset": _lamp_preset,
    "lamp.party": _lamp_party,
    "lamp.music": _lamp_music,
    "lamp.brightness": _lamp_brightness,
    "music.play": _music_verb,
    "music.pause": _music_verb,
    "music.next": _music_verb,
    "music.prev": _music_verb,
    "music.volume": _music_volume,
    "presence.set": _presence_set,
    "corpus.pause": _corpus_file,
    "corpus.resume": _corpus_file,
    "lamp.restart": _lamp_restart,
}


def build(action, args):
    """Validate a request. Returns (argv, timeout) for a command, or ("file", verb) for the
    corpus pause file. Raises ControlError."""
    if not isinstance(args, dict):
        raise ControlError("args must be an object")
    builder = BUILDERS.get(action) if isinstance(action, str) else None
    if builder is None:
        raise ControlError("unknown control", 404)
    return builder(action, args)


def toggle_corpus(verb):
    """Pause or resume the speech corpus through its pause file; returns a sentence."""
    path = corpus_pause_file()
    if verb == "pause":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        return "corpus paused"
    path.unlink(missing_ok=True)
    return "corpus resumed"


def _corpus_result(verb):
    try:
        return True, toggle_corpus(verb)
    except OSError as e:
        return False, f"corpus pause file: {e.strerror}"


def execute(action, args):
    """Run one control. Returns (ok, detail). Raises ControlError for a refused request."""
    argv, extra = build(action, args)
    with _lock:
        if argv == "file":
            return _corpus_result(extra)
        r = run(argv, timeout=extra)
    text = redact(
        r.out.strip() or r.err.strip() or ("done" if r.ok else f"exit {r.code}")
    )[:300]
    return r.ok, text


def describe(action, args):
    """A short, log-safe description of a request (validated values only)."""
    keys = ",".join(
        f"{k}={str(v)[:24]}" for k, v in sorted(args.items()) if isinstance(args, dict)
    )
    return f"{action} {keys}".strip()


def options():
    """What the Controls tab may offer: names from the lamp tool and which tools exist."""
    looks, parties = lamp_names()
    return {
        "lamp": {
            "looks": looks,
            "party": [*parties, "off"] if parties else [],
            "available": which("iris-lamp") is not None,
        },
        "music": {"available": soloist_ok()},
        "presence": {"installed": presence_installed(), "modes": list(PRESENCE_MODES)},
        "corpus": {"paused": corpus_pause_file().exists()},
        "restart_hints": [
            {"unit": "iris-listen", "command": "systemctl --user restart iris-listen"},
            {
                "unit": "iris-voice-relay",
                "command": "systemctl --user restart iris-voice-relay",
            },
            {
                "unit": "hermes-gateway",
                "command": "systemctl --user restart hermes-gateway",
            },
        ],
    }


def reset_caches():
    _lamp_names.clear()
