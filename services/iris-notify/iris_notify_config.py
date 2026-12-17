"""Settings of iris-notify: environment variables, then ~/.config/iris/env.

Every key has a default, so a missing env file changes nothing. The sources can each be
switched off, and spoken output can be switched off as a whole (IRIS_NOTIFY_SPEAK=0 makes
every notice a Matrix post). The names and defaults are listed in docs/voice-loop.md under
"Notifications".
"""

import pathlib
import re
import sys

DEFAULT_SOURCES = ("meetings", "t3", "wrap", "weekly", "alerts")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def load_env_file(path, env):
    """Fill `env` from a KEY=VALUE file without overriding a key that is already set."""
    try:
        lines = pathlib.Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", key) and key not in env:
            env[key] = value.strip().strip("'\"")


# The owner target grammar of the outbox: matrix, matrix:<room>[:<thread>], push, <platform>
# or <platform>:<chat_id>, the platform being [a-z][a-z0-9_]{0,31}.
OWNER_TARGET = re.compile(r"[a-z][a-z0-9_]{0,31}(:[^\s\x00-\x1f\x7f]+)?")


def owner_target(env):
    """IRIS_OWNER_TARGET when it fits the grammar, else `matrix` (said once on stderr)."""
    value = (env.get("IRIS_OWNER_TARGET") or "").strip()
    if not value:
        return "matrix"
    if OWNER_TARGET.fullmatch(value):
        return value
    print(
        "iris-notify: IRIS_OWNER_TARGET is not a valid target, using matrix",
        file=sys.stderr,
    )
    return "matrix"


def flag(env, key, default):
    fallback = "1" if default else "0"
    return env.get(key, fallback).strip().lower() in ("1", "true", "yes", "on")


def number(env, key, default, low=0):
    """A whole number of at least `low` from the environment; the default otherwise."""
    try:
        value = int(env.get(key, ""))
    except ValueError:
        return default
    return value if value >= low else default


def parse_hhmm(text, default):
    """(hour, minute) from "HH:MM"; the default for anything else."""
    found = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text or "")
    if found and int(found.group(1)) < 24 and int(found.group(2)) < 60:
        return int(found.group(1)), int(found.group(2))
    return default


def parse_weekly(text, default):
    """(weekday 0=Monday, hour, minute) from "Sun 20:00"; the default for anything else."""
    found = re.fullmatch(r"\s*([A-Za-z]{3})[a-z]*\s+(\S+)\s*", text or "")
    if not found or found.group(1).lower() not in WEEKDAYS:
        return default
    hour, minute = parse_hhmm(found.group(2), (None, None))
    if hour is None:
        return default
    return WEEKDAYS.index(found.group(1).lower()), hour, minute


class Config:
    """Settings from an environment mapping (the tests pass their own, plus `home`)."""

    def __init__(self, env, home=None):
        home = pathlib.Path(home) if home else pathlib.Path.home()
        self.data = pathlib.Path(env.get("IRIS_DATA_DIR") or home / ".local/share/iris")
        self.enabled = flag(env, "IRIS_NOTIFY", True)
        self.speak = flag(env, "IRIS_NOTIFY_SPEAK", True)
        self.sources = {
            name: flag(env, f"IRIS_NOTIFY_{name.upper()}", True)
            for name in DEFAULT_SOURCES
        }
        self.meeting_lead_min = number(env, "IRIS_NOTIFY_MEETING_MINUTES", 15, 1)
        self.calendar_account = env.get("IRIS_NOTIFY_CALENDAR_ACCOUNT", "personal")
        self.calendar_refresh_s = number(env, "IRIS_NOTIFY_CALENDAR_REFRESH_S", 300, 30)
        self.wrap_at = parse_hhmm(env.get("IRIS_NOTIFY_WRAP_AT"), (21, 30))
        self.weekly_at = parse_weekly(env.get("IRIS_NOTIFY_WEEKLY_AT"), (6, 20, 0))
        self.quiet_from = parse_hhmm(env.get("IRIS_NOTIFY_QUIET_FROM"), (23, 30))
        self.quiet_to = parse_hhmm(env.get("IRIS_NOTIFY_QUIET_TO"), (8, 0))
        self.speak_gap_s = number(env, "IRIS_NOTIFY_SPEAK_GAP_S", 120, 0)
        self.unknown_voice_s = number(env, "IRIS_NOTIFY_UNKNOWN_VOICE_S", 7200, 0)
        self.hold_s = number(env, "IRIS_NOTIFY_HOLD_S", 600, 0)
        self.mail_bin = env.get("IRIS_NOTIFY_MAIL", str(home / ".local/bin/iris-mail"))
        self.matrix_bin = env.get(
            "IRIS_MATRIX_SEND", str(home / ".local/bin/iris-matrix-send")
        )
        # Where a notice for the owner goes: IRIS_OWNER_TARGET, `matrix` by default. `matrix`
        # is the voice notes room, else the home room; any other valid target is used as is.
        self.owner_target = owner_target(env)
        self.journalctl = env.get("IRIS_NOTIFY_JOURNALCTL", "journalctl")
        self.latency_dir = env.get("IRIS_NOTIFY_LATENCY_DIR", "")

    @property
    def spool(self):
        return self.data / "voice-spool"

    @property
    def state_file(self):
        return self.data / "notify-state.json"

    @property
    def lock_file(self):
        return self.data / "notify.lock"

    @property
    def alerts_file(self):
        return self.data / "alerts.jsonl"

    @property
    def presence_file(self):
        return self.data / "presence.json"

    @property
    def digest_file(self):
        return self.data / "context/t3-digest.json"

    @property
    def work_terms_file(self):
        return self.data / "context/work-terms.json"
