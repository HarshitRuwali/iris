# ruff: noqa: N999  (Hermes plugin directories are hyphenated by convention)
"""Write each new message of the "Homelab Alerts" Matrix room to alerts.jsonl.

iris-notify (services/iris-notify) reads that file to say a new firing alert aloud when
the owner is home and to post it to Matrix when he is away. This plugin is the only part
that sees the room's messages, so it is deliberately tiny: it records, it never answers,
never drops a message and never changes one.

**What is written.** One JSON line per message that looks like an alert, appended to
``$IRIS_DATA_DIR/alerts.jsonl`` (default ``~/.local/share/iris/alerts.jsonl``, mode 0600)::

    {"ts": 1795771907.7, "room": "Homelab Alerts", "title": "DiskFull (instance=pve1)", "status": "firing"}

``title`` is the first line of the message with the tag (``[FIRING:1]``, ``[RESOLVED]``),
emoji and markdown removed, so a firing line and its resolved line carry the same title.
``status`` is ``firing`` or ``resolved``. The message body is never stored, only the title
(at most 120 characters). A message that says neither is ignored, so people talking in the
room add nothing. Nothing secret is read: no token, no sender, no event id. The file is
rotated to ``alerts.jsonl.1`` at 1 MiB.

**Which room.** A message whose Matrix room id is in ``IRIS_ALERTS_ROOMS`` (comma separated)
or whose room name is ``IRIS_ALERTS_ROOM_NAME`` (default ``Homelab Alerts``). Only Matrix.

**How.** A ``pre_gateway_dispatch`` hook: the gateway calls it once per incoming message
before authorisation, and the hook returns ``None`` (normal dispatch) in every case. Any
failure is logged without the message text and swallowed. It registers only in the
gateway process (``sys.argv`` holds ``gateway`` and ``run``).

**Install (by hand, needs a gateway restart, which is the owner's call).**
Copy this folder to ``~/.hermes/plugins/alerts-log/``, run ``hermes plugins enable alerts-log``,
then restart ``hermes-gateway``. Not done by deploy/voice/install.sh. Hermes only sees a
room message if its Matrix adapter admits that room (``MATRIX_ALLOWED_ROOMS``); a room it
drops earlier never reaches this hook, and ``iris-notify status`` then shows no alerts file.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import sys
import time
from typing import Any

_log = logging.getLogger("alerts_log")

TITLE_MAX = 120
ROTATE_BYTES = 1024 * 1024
RESOLVED = re.compile(r"\bresolved\b|✅|🟢", re.IGNORECASE)
FIRING = re.compile(
    r"\bfiring\b|\balerting\b|\bcritical\b|\bwarning\b|🔥|🔴|🚨|⚠", re.IGNORECASE
)
TAG = re.compile(
    r"^\s*(\[[^\]]*\]|(firing|resolved|alerting|alert)\b\s*[:\-]?)\s*", re.IGNORECASE
)
LEAD = re.compile(r"^[^\w\[]+")


def data_dir(env: dict[str, str] | None = None) -> pathlib.Path:
    env = os.environ if env is None else env
    return pathlib.Path(
        env.get("IRIS_DATA_DIR") or pathlib.Path.home() / ".local/share/iris"
    )


def parse_alert(text: str) -> tuple[str, str] | None:
    """(title, "firing" or "resolved") for an alert message, None for anything else."""
    head = text[:300]
    if RESOLVED.search(head):
        status = "resolved"
    elif FIRING.search(head):
        status = "firing"
    else:
        return None
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    line = re.sub(r"[*_`#>~]+", "", lines[0])
    for _ in range(3):  # a leading emoji, then a tag, then a second tag or emoji
        line = TAG.sub("", LEAD.sub("", line), count=1)
    title = " ".join(line.split())[:TITLE_MAX].strip()
    return (title, status) if title else None


def room_matches(source: Any, rooms: list[str], name: str) -> bool:
    platform = getattr(getattr(source, "platform", None), "value", None)
    if str(platform or getattr(source, "platform", "")).lower() != "matrix":
        return False
    if getattr(source, "chat_id", None) in rooms:
        return True
    return (getattr(source, "chat_name", None) or "").strip().lower() == name.lower()


def _private(path: str, flags: int) -> int:
    """open() opener: the file is created readable by its owner only."""
    return os.open(path, flags, 0o600)  # nosafe: SAFE401


class AlertsLog:
    """The hook. `path` is the jsonl file; the room settings are read per call so a
    changed environment needs no restart."""

    def __init__(
        self, path: pathlib.Path | None = None, env: dict[str, str] | None = None
    ):
        self.env = os.environ if env is None else env
        self.path = path or data_dir(self.env) / "alerts.jsonl"

    def rooms(self) -> list[str]:
        return [
            r.strip()
            for r in self.env.get("IRIS_ALERTS_ROOMS", "").split(",")
            if r.strip()
        ]

    def room_name(self) -> str:
        return self.env.get("IRIS_ALERTS_ROOM_NAME", "Homelab Alerts")

    def append(self, title: str, status: str, room: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            if self.path.stat().st_size > ROTATE_BYTES:
                os.replace(self.path, self.path.with_name(self.path.name + ".1"))
        except OSError as err:  # no file yet, or it cannot be rotated: append anyway
            _log.debug("alerts-log: no rotation: %s", type(err).__name__)
        line = json.dumps(
            {
                "ts": round(time.time(), 1),
                "room": room,
                "title": title,
                "status": status,
            }
        )
        with open(self.path, "a", encoding="utf-8", opener=_private) as handle:
            handle.write(line + "\n")

    def pre_gateway_dispatch(self, event: Any = None, **_: Any) -> None:
        """Record the message if it is an alert in the alerts room. Always returns None."""
        try:
            source = getattr(event, "source", None)
            if not room_matches(source, self.rooms(), self.room_name()):
                return
            parsed = parse_alert(str(getattr(event, "text", "") or ""))
            if parsed:
                self.append(
                    *parsed, getattr(source, "chat_name", None) or self.room_name()
                )
        except Exception as err:  # noqa: BLE001  # a hook must never stop a message
            _log.warning(
                "alerts-log: could not record a message: %s", type(err).__name__
            )
        return


def register(ctx) -> None:
    if not ("gateway" in sys.argv and "run" in sys.argv):
        return
    ctx.register_hook("pre_gateway_dispatch", AlertsLog().pre_gateway_dispatch)
