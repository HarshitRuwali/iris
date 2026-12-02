"""Shared pieces of the Iris dashboard: configuration, who may call, redaction, running commands.

Standard library only. The boundary is the 127.0.0.1 bind plus `tailscale serve`, which adds
the Tailscale-User-Login header; this module decides what that header must say.
"""

import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

CONFIG_DEFAULT = "~/.config/iris/dashboard.json"
DEFAULT_PORT = 8660
BIND_HOST = "127.0.0.1"
LOGIN_HEADER = "Tailscale-User-Login"
PLACEHOLDER = "[redacted]"
HIDDEN = "▒▒▒"  # shown in place of a transcript


def local_naive(epoch_s):
    """A unix time as a naive datetime in the machine's local time zone."""
    return datetime.fromtimestamp(epoch_s, tz=UTC).astimezone().replace(tzinfo=None)


def now_local():
    return local_naive(time.time())


def log(text):
    """One line to stdout, which is the journal under systemd."""
    print(text, flush=True)


class ConfigError(Exception):
    """The configuration file is missing, readable by others or malformed."""


class Config:
    """What the dashboard needs to know: the one login allowed in and the serve URL."""

    def __init__(self, owner_login, origin, port=DEFAULT_PORT):
        self.owner_login = owner_login
        self.origin = origin
        self.port = port


def _read_config(p):
    """The parsed JSON object of the config file at `p`, which must be private to the user."""
    try:
        st = p.stat()
    except OSError as e:
        raise ConfigError(f"{p}: {e.strerror}") from e
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(
            f"{p} must be mode 0600 (it is {stat.S_IMODE(st.st_mode):04o})"
        )
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise ConfigError(f"{p}: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{p}: expected a JSON object")
    return data


def _check_port(port):
    return (
        isinstance(port, int) and not isinstance(port, bool) and 1024 <= port <= 65535
    )


def load_config(path=None):
    """Read the 0600 JSON config: {"owner_login": ..., "origin": "https://host", "port": 8660}.
    A file readable by group or others is refused, like an ssh key."""
    p = Path(
        os.path.expanduser(path or os.environ.get("IRIS_DASH_CONFIG") or CONFIG_DEFAULT)
    )
    data = _read_config(p)
    login = data.get("owner_login")
    origin = data.get("origin")
    port = data.get("port", DEFAULT_PORT)
    if not isinstance(login, str) or not login.strip():
        raise ConfigError(f"{p}: owner_login must be a non-empty string")
    if not isinstance(origin, str) or not re.fullmatch(
        r"https://[A-Za-z0-9.-]+(:\d+)?", origin
    ):
        raise ConfigError(f"{p}: origin must look like https://host.tailnet.ts.net")
    if not _check_port(port):
        raise ConfigError(f"{p}: port must be an integer from 1024 to 65535")
    return Config(login.strip(), origin, port)


def is_owner(headers, cfg):
    """True only when the Tailscale-User-Login header names the configured owner."""
    login = headers.get(LOGIN_HEADER)
    if not login:
        return False
    return hmac.compare_digest(
        login.strip().lower().encode(), cfg.owner_login.lower().encode()
    )


def same_origin(headers, cfg):
    """CSRF check for POST: Origin must be the serve URL; with no Origin, Referer must be a
    page under it. Both missing, "null" or a look-alike host all fail."""
    origin = headers.get("Origin")
    if origin:
        return origin == cfg.origin
    referer = headers.get("Referer")
    if referer:
        return referer == cfg.origin or referer.startswith(cfg.origin + "/")
    return False


# ---- redaction ---------------------------------------------------------------------------

_KEY_NAMES = (
    r"token|secret|passw(?:or)?d|passwd|api[_-]?key|apikey|auth(?:orization)?|credential"
    r"|cookie|private[_-]?key|session[_-]?id|access[_-]?key"
)
_PATTERNS = [
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.?[A-Za-z0-9_-]*"),
    re.compile(
        r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|github_pat|xox[abprs]|syt|glpat|tskey|nodekey|AKIA|AIza)"
        r"[-_]?[A-Za-z0-9_-]{8,}"
    ),
]
_KEY_VALUE = re.compile(
    rf"(?i)\b([A-Za-z0-9_.-]*(?:{_KEY_NAMES})[A-Za-z0-9_.-]*)(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_LONG_RUN = re.compile(r"[A-Za-z0-9_+/=-]{32,}")
_HEX = re.compile(r"[A-Fa-f0-9]{32,}")


def _long_run(m):
    s = m.group(0)
    if s.count("/") > 2:  # a path, not a token
        return s
    digits = sum(c.isdigit() for c in s)
    if _HEX.fullmatch(s) or (
        digits >= 3 and any(c.isupper() for c in s) and any(c.islower() for c in s)
    ):
        return PLACEHOLDER
    return s


def redact(text):
    """Replace anything token-shaped: bearer headers, JWTs, vendor key prefixes, key=value
    pairs whose key names a secret, hex digests and long mixed-case runs."""
    if not text:
        return text
    for pat in _PATTERNS:
        text = pat.sub(PLACEHOLDER, text)
    text = _KEY_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{PLACEHOLDER}", text)
    return _LONG_RUN.sub(_long_run, text)


_SPEECH_KEYS = (
    r"text|command|msg|message|transcript|content|prompt|query|input|reply|preview|said"
    r"|heard|utterance|words|caption"
)
_SPEECH = re.compile(
    rf"(?i)(\b(?:{_SPEECH_KEYS})\s*=\s*)(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|.*$)"
)
_GATEWAY_SPEECH = re.compile(
    r"(?i)((?:inbound message|message from|user said|response|reply)[^:\n]{0,60}:\s*)(.+)$"
)


def mask_speech(line):
    """Hide what a person said. Returns (masked line, True when something was hidden)."""
    hidden = False

    def sub(m):
        nonlocal hidden
        hidden = True
        return m.group(1) + HIDDEN

    out = _SPEECH.sub(sub, line)
    out = _GATEWAY_SPEECH.sub(sub, out)
    return out, hidden


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_line(text):
    """One log line made safe to show: no escape or control characters, no secrets."""
    return redact(_CONTROL.sub("", _ANSI.sub("", text))).rstrip()


# ---- running commands ----------------------------------------------------------------------


class Result:
    """A finished command: return code (124 timeout, 127 not installed), stdout, stderr."""

    def __init__(self, code, out="", err=""):
        self.code = code
        self.out = out
        self.err = err

    @property
    def ok(self):
        return self.code == 0


def search_dirs():
    """Directories searched for the tools. IRIS_DASH_BIN_DIR (tests) replaces the search."""
    fixed = os.environ.get("IRIS_DASH_BIN_DIR")
    if fixed:
        return [fixed]
    return [
        os.path.expanduser("~/.local/bin"),
        *os.environ.get("PATH", "/usr/bin:/bin").split(":"),
    ]


def which(name):
    """Path of an executable, or None."""
    return shutil.which(name, path=":".join(search_dirs()))


def tool_env():
    """A small environment for children: no inherited secrets, only what the tools need."""
    keep = (
        "HOME",
        "USER",
        "LANG",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "IRIS_LAMP_SOCKET",
    )
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PATH"] = ":".join(search_dirs())
    return env


def run(argv, timeout=8.0):
    """Run an argument list (never a shell string) with a timeout and no stdin."""
    exe = which(argv[0])
    if exe is None:
        return Result(127, "", f"{argv[0]} is not installed")
    try:
        p = subprocess.run(
            [exe, *argv[1:]],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=tool_env(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Result(124, "", f"{argv[0]} timed out after {timeout:g} s")
    except OSError as e:
        return Result(126, "", f"{argv[0]}: {e.strerror}")
    return Result(p.returncode, p.stdout, p.stderr)


# ---- cache and action log ------------------------------------------------------------------


class Cache:
    """Keeps each value for `ttl` seconds; one fetch at a time per key, so a burst of
    requests costs one command."""

    def __init__(self, ttl):
        self.ttl = ttl
        self._lock = threading.Lock()  # nosafe: SAFE401
        self._items = {}
        self._key_locks = {}

    def _fresh(self, key):
        """(True, value) when `key` is cached and young enough, else (False, None)."""
        with self._lock:
            hit = self._items.get(key)
        if hit and time.monotonic() - hit[0] < self.ttl:
            return True, hit[1]
        return False, None

    def get(self, key, fetch):
        ok, value = self._fresh(key)
        if ok:
            return value
        with self._lock:
            klock = self._key_locks.setdefault(key, threading.Lock())  # nosafe: SAFE401
        with klock:
            ok, value = self._fresh(key)
            if ok:
                return value
            value = fetch()
            with self._lock:
                self._items[key] = (time.monotonic(), value)
            return value

    def clear(self):
        with self._lock:
            self._items.clear()


class ActionLog:
    """The last controls run from the dashboard, newest first; each is also a journal line."""

    def __init__(self, size=50):
        self._lock = threading.Lock()  # nosafe: SAFE401
        self._items = deque(maxlen=size)

    def add(self, action, detail, ok):
        entry = {"ts": time.time(), "action": action, "detail": detail, "ok": ok}
        with self._lock:
            self._items.appendleft(entry)
        log(f"action {action} {'ok' if ok else 'failed'}: {detail}")
        return entry

    def items(self):
        with self._lock:
            return list(self._items)
