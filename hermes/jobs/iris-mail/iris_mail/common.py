"""Paths, settings and small file helpers shared by every iris-mail module."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import urllib.parse
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger("iris_mail")

DEFAULT_LLM_BASE_URL = "http://127.0.0.1:8099/v1"
DEFAULT_LLM_MODEL = "qwen3.8-27b"
DEFAULT_LLM_EXTRA_BODY: dict[str, Any] = {"reasoning_effort": "none"}
DEFAULT_LLM_TIMEOUT = 600
DEFAULT_MATRIX_TARGET = "matrix"
DEFAULT_OWNER_TARGET = "matrix"
# The outbox's target grammar: matrix, matrix:<room>[:<thread>], push, <platform> or
# <platform>:<chat_id>, the platform being [a-z][a-z0-9_]{0,31}.
OWNER_TARGET_RE = re.compile(r"[a-z][a-z0-9_]{0,31}(:[^\s\x00-\x1f\x7f]+)?")
DEFAULT_REMINDERS_LIST = "Iris"
DEFAULT_REMINDCTL = "remindctl"
DEFAULT_NEWSLETTER_LABEL = "Newsletters"
DEFAULT_QUEUE_PORT = 8787
_LOCAL_SUFFIXES = (".ts.net", ".local", ".lan", ".internal", ".home.arpa")
DEFAULT_GMAIL_TODO_QUERY = (
    "in:inbox newer_than:2d -category:promotions -category:social -category:forums"
)


class IrisMailError(Exception):
    """An expected failure: the message is safe to show to the user."""


def config_dir() -> Path:
    """Directory holding credentials (mode 0700). `IRIS_MAIL_CONFIG_DIR` overrides it."""
    override = os.environ.get("IRIS_MAIL_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".config" / "iris-mail"


def state_dir() -> Path:
    """Directory holding run state and the reminders queue (mode 0700)."""
    override = os.environ.get("IRIS_MAIL_STATE_DIR")
    return (
        Path(override) if override else Path.home() / ".local" / "state" / "iris-mail"
    )


def ensure_private_dir(path: Path) -> Path:
    """Create `path` with mode 0700, tightening it if it already exists looser."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777
    if mode != 0o700:
        log.warning("tightening %s from %o to 700", path, mode)
        path.chmod(0o700)
    return path


def write_private(path: Path, text: str) -> None:
    """Atomically write `text` to `path` with mode 0600 inside a 0700 directory."""
    ensure_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    previous = os.umask(0o077)
    try:
        tmp.write_text(text, encoding="utf-8")
    finally:
        os.umask(previous)
    tmp.chmod(0o600)
    tmp.replace(path)


def write_private_json(path: Path, payload: Any) -> None:
    """Atomically write `payload` as indented JSON with mode 0600."""
    write_private(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def read_json(path: Path, what: str) -> Any:
    """Read a JSON file, turning absence and corruption into an IrisMailError."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise IrisMailError(f"{what} not found at {path}") from exc
    except OSError as exc:
        raise IrisMailError(f"cannot read {what} at {path}: {exc.strerror}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise IrisMailError(f"{what} at {path} is not valid JSON: {exc.msg}") from exc


def read_secret_json(path: Path, what: str) -> Any:
    """Read a credential file, fixing loose permissions (not the content) on the way."""
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError as exc:
        raise IrisMailError(f"{what} not found at {path}") from exc
    if mode & 0o077:
        log.warning("%s is mode %o, tightening to 600", path, mode)
        path.chmod(0o600)
    return read_json(path, what)


@dataclass
class Settings:
    """Resolved settings. Precedence: CLI flag, environment, config.json, default."""

    llm_base_url: str = DEFAULT_LLM_BASE_URL
    llm_model: str = DEFAULT_LLM_MODEL
    llm_api_key: str = field(default="", repr=False)
    llm_extra_body: dict[str, Any] = field(
        default_factory=lambda: dict(DEFAULT_LLM_EXTRA_BODY)
    )
    llm_timeout: int = DEFAULT_LLM_TIMEOUT
    # This job's own target. Empty means unset: `--deliver owner` then goes to `owner_target`
    # and `--deliver matrix` to the Matrix home room (DEFAULT_MATRIX_TARGET).
    matrix_target: str = ""
    # IRIS_OWNER_TARGET: where a notice for the owner goes (`matrix`, the home room, by default).
    owner_target: str = DEFAULT_OWNER_TARGET
    matrix_send_bin: str = "iris-matrix-send"
    reminders_host: str = ""
    reminders_list: str = DEFAULT_REMINDERS_LIST
    reminders_cmd: str = DEFAULT_REMINDCTL
    newsletter_label: str = DEFAULT_NEWSLETTER_LABEL
    allow_remote_llm: bool = False


_ENV_KEYS = {
    "llm_base_url": "IRIS_MAIL_LLM_BASE_URL",
    "llm_model": "IRIS_MAIL_LLM_MODEL",
    "llm_api_key": "IRIS_MAIL_LLM_API_KEY",
    "matrix_target": "IRIS_MAIL_MATRIX_TARGET",
    "owner_target": "IRIS_OWNER_TARGET",
    "matrix_send_bin": "IRIS_MAIL_MATRIX_SEND",
    "reminders_host": "IRIS_MAIL_REMINDERS_HOST",
    "reminders_list": "IRIS_MAIL_REMINDERS_LIST",
    "reminders_cmd": "IRIS_MAIL_REMINDCTL",
    "newsletter_label": "IRIS_MAIL_NEWSLETTER_LABEL",
    "allow_remote_llm": "IRIS_MAIL_ALLOW_REMOTE_LLM",
}

# config.json section and key for each setting.
_FILE_KEYS = {
    "llm_base_url": ("llm", "base_url"),
    "llm_model": ("llm", "model"),
    "llm_api_key": ("llm", "api_key"),
    "llm_extra_body": ("llm", "extra_body"),
    "llm_timeout": ("llm", "timeout"),
    "matrix_target": ("matrix", "target"),
    "matrix_send_bin": ("matrix", "send_bin"),
    "reminders_host": ("reminders", "ssh_host"),
    "reminders_list": ("reminders", "list"),
    "reminders_cmd": ("reminders", "command"),
    "newsletter_label": ("gmail", "newsletter_label"),
    "allow_remote_llm": ("llm", "allow_remote"),
}


def _file_value(data: dict[str, Any], section: str, key: str) -> Any:
    block = data.get(section)
    return block.get(key) if isinstance(block, dict) else None


def load_settings(overrides: dict[str, Any] | None = None) -> Settings:
    """Merge defaults, `config.json`, the environment and CLI overrides."""
    settings = Settings()
    path = config_dir() / "config.json"
    data = read_secret_json(path, "config.json") if path.exists() else {}
    if not isinstance(data, dict):
        raise IrisMailError(f"{path} must contain a JSON object")
    for name, (section, key) in _FILE_KEYS.items():
        value = _file_value(data, section, key)
        if value is not None:
            setattr(settings, name, value)
    for name, env in _ENV_KEYS.items():
        if os.environ.get(env):
            setattr(settings, name, os.environ[env])
    for name, value in (overrides or {}).items():
        if value is not None:
            setattr(settings, name, value)
    return _validated(settings)


def host_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address a host string denotes without DNS, including legacy forms like 134744072."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        log.debug("host is not a literal IP address")
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def llm_host_is_local(url: str) -> bool:
    """True for loopback, private, tailnet (CGNAT, `.ts.net`) and LAN-style hosts."""
    host = urllib.parse.urlparse(url).hostname or ""
    address = host_address(host)
    if address is not None:
        return not address.is_global
    return host == "localhost" or "." not in host or host.endswith(_LOCAL_SUFFIXES)


def _as_bool(value: Any) -> bool:
    return value is True or str(value).strip().lower() in {"1", "true", "yes", "on"}


def _validated(settings: Settings) -> Settings:
    if not settings.llm_base_url.startswith(("http://", "https://")):
        raise IrisMailError("llm base URL must start with http:// or https://")
    if not isinstance(settings.llm_extra_body, dict):
        raise IrisMailError("llm extra_body must be a JSON object")
    settings.allow_remote_llm = _as_bool(settings.allow_remote_llm)
    if not settings.allow_remote_llm and not llm_host_is_local(settings.llm_base_url):
        host = urllib.parse.urlparse(settings.llm_base_url).hostname
        raise IrisMailError(
            f"refusing to send mail content to the non-local model endpoint {host!r}. "
            "Set IRIS_MAIL_ALLOW_REMOTE_LLM=1 (or llm.allow_remote in config.json) "
            "only if you mean it."
        )
    settings.llm_timeout = int(settings.llm_timeout)
    owner = str(settings.owner_target).strip()
    if not OWNER_TARGET_RE.fullmatch(owner):
        if owner:
            log.warning("IRIS_OWNER_TARGET is not a valid target, using matrix")
        owner = DEFAULT_OWNER_TARGET
    settings.owner_target = owner
    return settings


_SINCE = re.compile(r"(\d+)([hdw])")
_SINCE_UNITS = {"h": "hours", "d": "days", "w": "weeks"}


def parse_since(text: str) -> timedelta | None:
    """Parse `6h`, `1d` or `2w` into a timedelta; `all` means no cutoff (None)."""
    text = text.strip().lower()
    if text == "all":
        return None
    match = _SINCE.fullmatch(text)
    if not match or int(match.group(1)) == 0:
        raise IrisMailError(f"bad --since value {text!r}: use 6h, 1d, 2w or all")
    return timedelta(**{_SINCE_UNITS[match.group(2)]: int(match.group(1))})
