"""Where validated action items go: the local queue, Apple Reminders over SSH, or nowhere.

`remindctl-ssh` runs `ssh <host> remindctl add ...`. The local argv is a list
(no local shell). ssh joins its remote arguments into one string for the remote
user's shell, so every remote argument is quoted with `shlex.quote`; a title
such as `x; rm -rf ~` reaches remindctl as one literal argument.
"""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
from dataclasses import dataclass
from typing import Any

from .common import IrisMailError, Settings
from .state import apply_drain_result, file_lock, read_queue

log = logging.getLogger("iris_mail")

SINKS = ("queue", "remindctl-ssh", "none")
SSH_TIMEOUT_SECONDS = 60
SSH_CONNECT_FAILURE = 255
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:-]{0,100}")
_DUE = re.compile(r"\d{4}-\d{2}-\d{2}")


class SinkError(IrisMailError):
    """A reminder could not be created. `fatal` means ssh itself failed (stop the run)."""

    def __init__(self, message: str, fatal: bool = False) -> None:
        super().__init__(message)
        self.fatal = fatal


@dataclass
class DrainResult:
    delivered: int
    failed: int
    remaining: int


def validate_host(host: str) -> str:
    """Hostnames only: a value starting with '-' could smuggle ssh options."""
    if not host:
        raise IrisMailError(
            "no reminders SSH host: pass --ssh-host or set IRIS_MAIL_REMINDERS_HOST"
        )
    if not _HOST.fullmatch(host):
        raise IrisMailError(f"unacceptable SSH host {host!r}")
    return host


def remindctl_args(item: dict[str, Any], settings: Settings) -> list[str]:
    """The remindctl argv (before remote quoting) for one queue entry."""
    title = " ".join(str(item.get("title", "")).split()).lstrip("-").strip()
    if not title:
        raise SinkError("queue entry has no title")
    args = [
        settings.reminders_cmd,
        "add",
        "--title",
        title,
        "--list",
        settings.reminders_list,
    ]
    due = str(item.get("due") or "")
    if _DUE.fullmatch(due):
        args += ["--due", due]
    return args


def ssh_argv(host: str, remote_args: list[str]) -> list[str]:
    """Local argv for ssh: options, `--`, the host, then ONE quoted remote command string."""
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "--",
        validate_host(host),
        shlex.join(remote_args),
    ]  # fmt: skip


def push_reminder(item: dict[str, Any], settings: Settings) -> None:
    """Create one reminder on the Mac. Raises SinkError on failure."""
    argv = ssh_argv(settings.reminders_host, remindctl_args(item, settings))
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=SSH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SinkError(f"ssh did not complete: {exc}", fatal=True) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:200]
        fatal = result.returncode == SSH_CONNECT_FAILURE
        raise SinkError(
            f"remindctl via ssh exited {result.returncode}: {detail}", fatal=fatal
        )


def _push_all(
    entries: list[dict[str, Any]], settings: Settings
) -> tuple[set[str], dict[str, str]]:
    """Try each entry once; stop early if ssh itself cannot connect."""
    delivered: set[str] = set()
    errors: dict[str, str] = {}
    for entry in entries:
        stop = False
        try:
            push_reminder(entry, settings)
            delivered.add(entry["id"])
        except SinkError as exc:
            errors[entry["id"]] = str(exc)
            stop = exc.fatal
            log.warning("reminder not added: %s", exc)
        if stop:
            log.error("stopping the drain: ssh itself failed")
            break
    return delivered, errors


def drain_queue(settings: Settings) -> DrainResult:
    """Try every queued entry once; delivered ones leave the queue, failures stay."""
    validate_host(settings.reminders_host)
    with file_lock("drain", blocking=False):
        delivered, errors = _push_all(read_queue(), settings)
        remaining = apply_drain_result(delivered, errors)
    return DrainResult(len(delivered), len(errors), remaining)


def settle(sink: str, settings: Settings) -> DrainResult:
    """After items were queued: drain to Reminders for `remindctl-ssh`, else just count."""
    if sink == "remindctl-ssh":
        return drain_queue(settings)
    waiting = len(read_queue()) if sink == "queue" else 0
    return DrainResult(0, 0, waiting)
