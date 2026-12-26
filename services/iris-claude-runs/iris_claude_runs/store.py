"""Run records, their event logs and the session map.

A `Run` is the state of one run: its pollable status document, its numbered event log (what
GET /v1/runs/<id>/events replays and follows) and the approval it is waiting on. The HTTP
threads and the engine's loop thread both touch it, so every change goes through the
`Run.cond` condition.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from . import wire

_log = logging.getLogger("iris_claude_runs.store")


def _tell(call: Callable[[], None]) -> None:
    """Run a callback; its failure must not keep a run from ending."""
    try:
        call()
    except Exception as exc:  # noqa: BLE001
        _log.warning("after a run: %s", type(exc).__name__)


class Run:
    """One run. `events` holds (seq, event) pairs; the last pair of a finished run is
    (seq, None), the end-of-stream marker."""

    def __init__(self, session_id: str, model: str) -> None:
        now = time.time()
        self.run_id = f"run_{uuid.uuid4().hex}"
        self.cond = threading.Condition()
        self.events: list[tuple[int, dict[str, Any] | None]] = []
        self.doc: dict[str, Any] = {
            "run_id": self.run_id,
            "status": "queued",
            "created_at": now,
            "updated_at": now,
            "session_id": session_id,
            "model": model,
        }
        self.pending: dict[str, Any] | None = None  # the approval being waited on
        self.stop_requested = False
        self.refused: set[str] = set()  # the questions the owner said no to
        self.at_end: list[Callable[[], None]] = []
        self.changed: Callable[[], None] = lambda: None  # told of every new status
        self.work_marked = False

    @property
    def status(self) -> str:
        return self.doc["status"]

    def set_status(self, status: str, **fields: Any) -> None:
        """Update the status document (the approval field is dropped unless given)."""
        with self.cond:
            if self.doc["status"] in wire.TERMINAL and status not in wire.TERMINAL:
                return  # it has ended; a late stop does not bring it back
            self.doc.update(status=status, updated_at=time.time(), **fields)
            if status != "waiting_for_approval":
                self.doc.pop("approval", None)
        self.changed()

    def emit(self, name: str, **fields: Any) -> dict[str, Any]:
        """Append an event and wake the streams; returns it with its seq."""
        with self.cond:
            seq = len(self.events)
            payload = wire.event(self.run_id, name, **fields)
            self.doc["last_event"] = name
            self.events.append((seq, payload))
            self.cond.notify_all()
            return {**payload, "seq": seq}

    def close(self) -> None:
        """End the stream: append the marker once."""
        with self.cond:
            if not self.events or self.events[-1][1] is not None:
                self.events.append((len(self.events), None))
            self.cond.notify_all()
            waiting, self.at_end = self.at_end, []
        for call in waiting:
            _tell(call)

    def when_ended(self, call: Callable[[], None]) -> None:
        """Call `call` once the run has ended (now, if it has)."""
        with self.cond:
            ended = bool(self.events) and self.events[-1][1] is None
            if not ended:
                self.at_end.append(call)
        if ended:
            _tell(call)

    def snapshot(self) -> dict[str, Any]:
        with self.cond:
            return dict(self.doc)

    def wait_events(
        self, after: int, timeout: float
    ) -> list[tuple[int, dict[str, Any] | None]]:
        """The events with seq > `after`; waits up to `timeout` seconds for one."""
        with self.cond:
            if len(self.events) <= after + 1:
                self.cond.wait(timeout)
            return list(self.events[after + 1 :])


class RunStore:
    """All runs by id, and the one-per-session guard."""

    def __init__(self, ttl_s: int) -> None:
        self.ttl_s = ttl_s
        self.lock = threading.Lock()  # nosafe: SAFE401
        self.runs: dict[str, Run] = {}
        self.news = threading.Condition()
        # Goes up with every change. It starts at the time, so one from before a restart is
        # never the current one.
        self.version = int(time.time() * 1000)

    def add(self, run: Run) -> None:
        with self.lock:
            self.runs[run.run_id] = run
        run.changed = self._changed
        self._changed()

    def _changed(self) -> None:
        with self.news:
            self.version += 1
            self.news.notify_all()

    def wait_change(self, seen: int, seconds: float) -> int:
        """The version, once it is another than `seen` or `seconds` have passed."""
        with self.news:
            self.news.wait_for(lambda: self.version != seen, seconds)
            return self.version

    def get(self, run_id: str) -> Run | None:
        with self.lock:
            return self.runs.get(run_id)

    def list(self, status: str = "") -> list[Run]:
        """The runs in `status` (all of them when empty), newest first."""
        with self.lock:
            found = [r for r in self.runs.values() if status in ("", r.status)]
        return sorted(found, key=lambda r: r.doc["created_at"], reverse=True)

    def busy_count(self) -> int:
        """The owner's runs in flight (other agents have limits of their own)."""
        with self.lock:
            return sum(
                1
                for r in self.runs.values()
                if r.status in wire.BUSY and not r.doc["session_id"].startswith("a2a:")
            )

    def purge(self) -> int:
        """Forget runs that ended more than the TTL ago; returns how many."""
        cutoff = time.time() - self.ttl_s
        with self.lock:
            stale = [
                rid
                for rid, r in self.runs.items()
                if r.status in wire.TERMINAL and r.doc["updated_at"] < cutoff
            ]
            for rid in stale:
                del self.runs[rid]
        return len(stale)


class SessionMap:
    """Relay session id -> Claude session id, kept in a small JSON file so a restart keeps
    the conversations. Entries unused for `keep_s` are dropped."""

    def __init__(self, path: pathlib.Path, keep_s: int = 7 * 86400) -> None:
        self.path = path
        self.keep_s = keep_s
        self.lock = threading.Lock()  # nosafe: SAFE401
        self.data: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def lookup(self, relay_session: str) -> str | None:
        """The Claude session id of a relay session, or None for a new one."""
        with self.lock:
            entry = self.data.get(relay_session)
        claude = entry.get("claude") if isinstance(entry, dict) else None
        return claude if isinstance(claude, str) and claude else None

    def remember(self, relay_session: str, claude_session: str) -> None:
        """Record (or refresh) a mapping and write the file atomically (mode 0600)."""
        now = time.time()
        with self.lock:
            self.data[relay_session] = {"claude": claude_session, "at": now}
            for key in [
                k
                for k, v in self.data.items()
                if not isinstance(v, dict) or v.get("at", 0) < now - self.keep_s
            ]:
                del self.data[key]
            self._write(json.dumps(self.data))

    def _write(self, payload: str) -> None:
        """Replace the file with `payload` (the caller holds the lock)."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(tmp, flags, 0o600)  # nosafe: SAFE401
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        tmp.replace(self.path)
