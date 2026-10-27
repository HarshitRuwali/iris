"""Run state for `todos gmail` and the reminders queue (both under ~/.local/state/iris-mail)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import (
    IrisMailError,
    ensure_private_dir,
    read_json,
    state_dir,
    write_private,
    write_private_json,
)

log = logging.getLogger("iris_mail")

MAX_PROCESSED_IDS = 5000
MAX_ITEM_KEYS = 2000
MAX_DELIVERED = 2000
PUBLIC_FIELDS = ("id", "title", "notes", "due", "priority")


def todo_state_path() -> Path:
    return state_dir() / "gmail-todos-state.json"


def queue_path() -> Path:
    return state_dir() / "reminders-queue.jsonl"


def delivered_path() -> Path:
    return state_dir() / "reminders-delivered.jsonl"


@dataclass
class TodoState:
    """What the last runs already handled."""

    processed_ids: list[str] = field(default_factory=list)
    last_internal_date_ms: int = 0
    item_keys: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "version": 1,
            "processed_ids": self.processed_ids[-MAX_PROCESSED_IDS:],
            "last_internal_date_ms": self.last_internal_date_ms,
            "item_keys": self.item_keys[-MAX_ITEM_KEYS:],
        }


def load_todo_state() -> TodoState:
    path = todo_state_path()
    if not path.exists():
        return TodoState()
    data = read_json(path, "todos state")
    return TodoState(
        processed_ids=[str(x) for x in data.get("processed_ids", [])],
        last_internal_date_ms=int(data.get("last_internal_date_ms", 0)),
        item_keys=[str(x) for x in data.get("item_keys", [])],
    )


def save_todo_state(state: TodoState) -> None:
    write_private_json(todo_state_path(), state.to_json())


def item_key(source_id: str, title: str) -> str:
    """Dedupe key: source id plus a hash of the folded title.

    State is for ids, categories and counts only, so the title text itself is not stored.
    """
    folded = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return f"{source_id}|{hashlib.sha256(folded.encode()).hexdigest()[:16]}"


@contextmanager
def file_lock(name: str, blocking: bool = True) -> Iterator[None]:
    """Advisory lock in the state dir. Non-blocking mode raises if someone holds it."""
    ensure_private_dir(state_dir())
    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    with (state_dir() / f"{name}.lock").open("a") as handle:
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError as exc:
            raise IrisMailError(
                f"another iris-mail process holds the {name} lock"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def queue_lock() -> AbstractContextManager[None]:
    """Exclusive lock so the todos job and `drain-queue` never interleave writes."""
    return file_lock("reminders-queue")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    items = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError as exc:
            log.warning(
                "skipping malformed line %d in %s: %s", number, path.name, exc.msg
            )
    return items


def _write_jsonl(path: Path, items: list[dict[str, Any]]) -> None:
    write_private(path, "".join(json.dumps(i, sort_keys=True) + "\n" for i in items))


def _read_queue_unlocked() -> list[dict[str, Any]]:
    return _read_jsonl(queue_path())


def _write_queue_unlocked(items: list[dict[str, Any]]) -> None:
    _write_jsonl(queue_path(), items)


def read_queue() -> list[dict[str, Any]]:
    with queue_lock():
        return _read_queue_unlocked()


def queue_entry(item: dict[str, Any]) -> dict[str, Any]:
    """Wrap a validated action item with queue bookkeeping."""
    return {
        **item,
        "id": uuid.uuid4().hex,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "attempts": 0,
        "last_error": None,
    }


def append_queue(items: list[dict[str, Any]]) -> int:
    """Append items to the queue; returns the queue length afterwards."""
    with queue_lock():
        queued = _read_queue_unlocked() + [queue_entry(i) for i in items]
        _write_queue_unlocked(queued)
        return len(queued)


def _append_delivered_unlocked(entries: list[dict[str, Any]], via: str) -> None:
    """Record delivered entries (once each) in the delivered file, newest last."""
    done = _read_jsonl(delivered_path())
    seen = {e.get("id") for e in done}
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for entry in entries:
        if entry.get("id") not in seen:
            done.append({**entry, "delivered_at": stamp, "delivered_via": via})
    _write_jsonl(delivered_path(), done[-MAX_DELIVERED:])


def _after_drain(
    entries: list[dict[str, Any]], delivered: set[str], errors: dict[str, str]
) -> list[dict[str, Any]]:
    """Queue entries minus the delivered ones, with attempts and errors recorded."""
    remaining = [e for e in entries if e.get("id") not in delivered]
    for entry in remaining:
        if entry.get("id") in errors:
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
            entry["last_error"] = errors[entry["id"]]
    return remaining


def apply_drain_result(delivered: set[str], errors: dict[str, str]) -> int:
    """Move delivered entries to the delivered file, record errors on the rest."""
    with queue_lock():
        entries = _read_queue_unlocked()
        done = [e for e in entries if e.get("id") in delivered]
        _append_delivered_unlocked(done, "remindctl-ssh")
        remaining = _after_drain(entries, delivered, errors)
        _write_queue_unlocked(remaining)
        return len(remaining)


@dataclass
class AckResult:
    """Outcome of acknowledging ids: moved now, delivered earlier, or never seen."""

    acked: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)


def pending_items(limit: int = 100) -> list[dict[str, Any]]:
    """Pending entries as the pull endpoint shows them: public fields only, oldest first."""
    return [
        {key: entry.get(key) for key in PUBLIC_FIELDS} for entry in read_queue()[:limit]
    ]


def _classify_ids(
    wanted: list[str], pending: set[Any], delivered: set[Any]
) -> AckResult:
    result = AckResult()
    for item_id in wanted:
        if item_id in pending:
            result.acked.append(item_id)
        elif item_id in delivered:
            result.already.append(item_id)
        else:
            result.unknown.append(item_id)
    return result


def ack_ids(ids: list[str], via: str = "shortcut") -> AckResult:
    """Mark pending entries delivered. Idempotent: repeats and unknown ids change nothing."""
    wanted = list(dict.fromkeys(ids))
    with queue_lock():
        pending = _read_queue_unlocked()
        delivered_ids = {e.get("id") for e in _read_jsonl(delivered_path())}
        result = _classify_ids(wanted, {e.get("id") for e in pending}, delivered_ids)
        moving = set(result.acked)
        if moving:
            _append_delivered_unlocked(
                [e for e in pending if e.get("id") in moving], via
            )
            _write_queue_unlocked([e for e in pending if e.get("id") not in moving])
    return result
