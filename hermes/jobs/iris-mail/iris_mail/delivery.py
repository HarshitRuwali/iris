"""Deliver a finished message: print it, or hand it to `iris-matrix-send` for Matrix.

Never `hermes send`: a one-shot process shares the gateway's Matrix encryption device and
corrupts it. `iris-matrix-send` posts through the running gateway's own session.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path

from .common import IrisMailError, Settings
from .glance import strip_media_tags

log = logging.getLogger("iris_mail")

MAX_MESSAGE_CHARS = 30000
SEND_TIMEOUT_SECONDS = 90


def resolve_command(name: str) -> str:
    """Find the executable on PATH, or in ~/.local/bin (units have a thin PATH)."""
    found = shutil.which(name)
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / name
    if fallback.is_file():
        return str(fallback)
    raise IrisMailError(f"cannot find the {name!r} command; set IRIS_MAIL_MATRIX_SEND")


def matrix_argv(settings: Settings) -> list[str]:
    """Argv for `iris-matrix-send`; the message itself goes on stdin, never in argv.

    `--text-only`: the digest is built from mail and model text, so a `MEDIA:<path>` line in it
    must be posted as text and never upload a local file."""
    return [
        resolve_command(settings.matrix_send_bin),
        "-t",
        settings.matrix_target,
        "--text-only",
        "-q",
    ]


def send_matrix(text: str, settings: Settings) -> None:
    """Send `text` to Matrix through `iris-matrix-send` (the gateway posts it)."""
    text = strip_media_tags(text)
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[:MAX_MESSAGE_CHARS].rstrip() + "\n\n[message truncated]"
    try:
        result = subprocess.run(
            matrix_argv(settings),
            input=text,
            text=True,
            capture_output=True,
            timeout=SEND_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IrisMailError(f"iris-matrix-send failed to run: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:300]
        raise IrisMailError(f"iris-matrix-send exited {result.returncode}: {detail}")


def deliver(text: str, mode: str, settings: Settings) -> None:
    """Deliver `text` to stdout or Matrix. The text starts with its headline; nothing precedes it.

    Every message passes through here last, so this is where `MEDIA:<path>` tags are removed:
    the Matrix gateway would upload the named local file.
    """
    text = strip_media_tags(text)
    if mode == "matrix":
        send_matrix(text, settings)
        return
    sys.stdout.write(text.rstrip() + "\n")
    sys.stdout.flush()
