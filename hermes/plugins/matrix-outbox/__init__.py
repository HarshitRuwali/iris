# ruff: noqa: N999  (Hermes plugin directories are hyphenated by convention)
"""Matrix posts for Iris's scripts, sent by the running gateway.

**Why.** The gateway (``hermes gateway run``) holds one Matrix end-to-end encrypted
device. Every ``hermes send -t matrix`` is a separate process that builds its own
adapter on the *same* crypto store and device: it advances the olm ratchets the gateway
also holds in memory, and parallel sends race each other. The phone then shows "Waiting
for this message". Hermes says the same in ``_send_matrix_via_adapter`` (one-shot sends are
for cron only).

**What.** In the gateway process only, this plugin serves a Unix stream socket. A client
(``iris-matrix-send``, the Rust command built from ``services/iris-matrix-send``) writes one JSON
line and
reads one::

    -> {"target": "matrix" | "matrix:<room>[:<thread>]" | "push" | "<platform>[:<chat_id>]", "message": "text, may carry MEDIA:/abs/path lines"}
    <- {"ok": true, "result": {"success": true, "message_id": "$event"}}
    <- {"ok": true, "queued": true, "result": {"queued": true, "id": "..."}}
    <- {"ok": false, "error": "short reason"}

An optional ``"text_only": true`` skips media extraction: the message is posted verbatim
as one text, so a ``MEDIA:<path>`` in forwarded model or mail text uploads nothing. A
request ``{"type": "ping"}`` sends nothing and answers ``{"ok": true}`` only when a send
could go out right now (gateway runner present, its loop running, a connected Matrix
adapter), else ``{"ok": false, "error": "reason"}``. A request without ``type`` is a send.

``push`` sends the text (always verbatim, never media) through the gateway's ``push`` platform
adapter (the hermes-mobile-app-connector plugin) to the push home channel, within
``$HERMES_MATRIX_OUTBOX_CHANNEL_TIMEOUT`` seconds (default 20; the older name
``$HERMES_MATRIX_OUTBOX_PUSH_TIMEOUT`` still works). Any other gateway platform works the same
way: ``<platform>`` (``telegram``, ``discord``, ``ntfy``...; ``^[a-z][a-z0-9_]{0,31}$``, not
``matrix``) goes to that platform's home channel, ``<platform>:<chat_id>`` to that chat. When that adapter is missing, not
connected or fails, the text goes into the Matrix retry queue for the home room (a synchronous
Matrix send when there is no usable queue) and the reply carries ``"fallback": "matrix",
"reason": "..."`` in ``result``. A push still running at the budget is answered ok with
``"uncertain": true`` and no fallback, so it cannot post twice. A push is never queued itself. ``{"type": "ping", "target": "push"}`` answers ``{"ok": true}`` when push could send,
or ``{"ok": true, "fallback": "matrix", "reason": "..."}`` when only Matrix could.

The target must be ``matrix``, start with ``matrix:``, or name a channel (above); an empty message, bad
JSON and a request over 256 KiB are refused without sending. ``matrix`` is the gateway's
Matrix home room; ``matrix:<room>:$<event>`` posts in that thread. ``MEDIA:<path>`` lines
are taken out of the text and uploaded after it (audio as a voice message), with Hermes's
own media path filter.

The send runs on the gateway's event loop with the gateway's own, connected Matrix
adapter (``adapter.send``, ``send_voice``, ``send_image_file``, ``send_video``,
``send_document``), one at a time. It does not go through Hermes's ``send_message``
tool: from any thread but the loop's, that tool awaits the adapter on a loop of its own
(aiohttp refuses: "Timeout context manager should be used inside a task"), and when the
adapter is missing it falls back to the very one-shot connect this plugin exists to
avoid. With no connected adapter (a restart, a reconnect) the request is refused. Each
connection has its own thread so a slow send does not block the next client. Every failure is logged and
answered; nothing here can stop the gateway.

**Retry queue.** When the homeserver cannot be reached (HTTP 5xx or 429, a timeout, a refused
or reset connection, a DNS failure) the request is written to a queue on disk and answered
``{"ok": true, "queued": true, ...}``: it will be sent later, in order, by a thread in the gateway.
Permanent failures (403, 404, a bad room, refused by policy, a media filter) are still
refused at once. See ``Queue`` and ``Outbox.drain_once``; the limits, the location and the
settings are in ``docs/voice/matrix-sends.md``.

Any other process (``hermes send``, ``hermes chat``, a CLI) loads the plugin and does
nothing: the server starts only when ``sys.argv`` holds ``gateway`` and ``run``.

**Socket.** ``$HERMES_MATRIX_OUTBOX`` if set, else ``$XDG_RUNTIME_DIR/hermes-matrix-outbox.sock``,
else ``/run/user/<uid>/hermes-matrix-outbox.sock``. Mode 0600, owner only. A dead socket left
there is removed first; a regular file, or a socket another server still answers on, is
left alone and this server does not start.

Config (``~/.hermes/config.yaml``), or ``hermes plugins enable matrix-outbox``::

    plugins:
      enabled:
        - matrix-outbox

Then restart the gateway once. (Hermes also loads it into a running gateway; an unload
closes the socket, so a plugin reload binds a fresh one.)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import pathlib
import random
import re
import socket
import socketserver
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

_log = logging.getLogger("matrix_outbox")

MAX_REQUEST_BYTES = 256 * 1024
READ_TIMEOUT_S = 10.0
RUNNER_WAIT_S = 300.0
RUNNER_POLL_S = 1.0

BACKOFF_START_S = 15.0  # first wait after a failed attempt, doubled each time
BACKOFF_MAX_S = 300.0
BACKOFF_JITTER = 0.2  # up to 20 % is added to each wait
DEFAULT_MAX_AGE_S = 12 * 3600.0  # a queued request older than this is dropped
DELAY_NOTE_AFTER_S = 120.0  # a request delayed longer than this gets a note
MAX_QUEUED = 1000  # a full queue refuses new requests instead of growing the disk use
IDLE_POLL_S = 60.0  # the drain thread looks at the queue at least this often
DRAIN_LOCK_WAIT_S = 1.0  # the drain thread gives up a busy room's lock this fast
STOP_JOIN_S = 5.0  # an unload waits this long for the drain thread
TMP_MIN_AGE_S = (
    60.0  # a leftover temporary file is removed at start when older than this
)
# A text over this many bytes is not queued: the adapter splits a long text into chunks, and
# a retry after a later chunk failed would post the earlier ones again.
MAX_QUEUED_BYTES = 15000


def socket_path(env: dict[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    if env.get("HERMES_MATRIX_OUTBOX"):
        return env["HERMES_MATRIX_OUTBOX"]
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return str(pathlib.Path(runtime) / "hermes-matrix-outbox.sock")


def is_gateway_run(argv: list[str]) -> bool:
    return "gateway" in argv and "run" in argv


PUSH_TARGET = "push"
# <platform> or <platform>:<chat_id>: any other channel the gateway is connected to. A chat id
# is one non-empty run without white space or control characters.
_CHANNEL = re.compile(r"([a-z][a-z0-9_]{0,31})(?::([^\s\x00-\x1f\x7f]+))?")


def parse_channel(target: Any) -> tuple[str, str | None] | None:
    """(platform, chat_id or None) of a non-matrix target (``push``, ``telegram``,
    ``telegram:12345``), else None. ``matrix`` and ``matrix:...`` are the Matrix path."""
    if not isinstance(target, str):
        return None
    m = _CHANNEL.fullmatch(target)
    if m is None or m.group(1) == "matrix":
        return None
    return m.group(1), m.group(2)


def valid_target(target: Any) -> bool:
    return isinstance(target, str) and (
        target == "matrix"
        or target.startswith("matrix:")
        or parse_channel(target) is not None
    )


# --- the retry queue -------------------------------------------------------------------

_FAILED = re.compile(r"^Matrix [a-z_]+ failed:\s*(.*)$", re.DOTALL)
_STATUS = re.compile(r"^(?:HTTP\s*)?(\d{3})\b")
_TRANSIENT_WORDS = (
    "m_limit_exceeded",
    "too many requests",
    "bad gateway",
    "service unavailable",
    "gateway time-out",
    "gateway timeout",
    "timed out",
    "connection refused",
    "connection reset",
    "connection aborted",
    "connection closed",
    "cannot connect to host",
    "server disconnected",
    "broken pipe",
    "network is unreachable",
    "no route to host",
    "name or service not known",
    "temporary failure in name resolution",
    "nodename nor servname",
    "getaddrinfo",
    "clientconnectorerror",
    "clientoserror",
    # the homeserver's own 5xx texts, which reach us without their status
    "internal server error",
    "server is starting up",
)
_M_UNKNOWN = re.compile(r"\bm_unknown\b")  # M_UNKNOWN itself, not M_UNKNOWN_TOKEN
# "timeout" counts only when it is the whole detail ("Timeout", "asyncio.TimeoutError", "read
# timeout"), not a word inside a permanent error ("... (timeout policy)")
_TIMEOUT_ONLY = re.compile(
    r"(?:(?:read|connect|connection|socket|request|total) )?(?:[\w.]*\.)?\w*timeout\w*(?: error)?[:.]?"
)


def is_transient(error: Any) -> bool:
    """True when `error`, the text the adapter path gives for a failed send, says the
    homeserver could not be reached right now, so the same request may work later.

    Only a failure of the form ``Matrix <method> failed: <detail>`` can be transient: every
    other text (policy, bad target, a media filter) is permanent. (A send that timed out is
    not told by its text: ``gateway_send`` marks it ``timed_out``.) An HTTP status decides first: 5xx, 408 and 429 are transient, every
    other 4xx is not. Without a status the detail is matched against the usual network
    failures; an empty detail is a timeout (``str(asyncio.TimeoutError())`` is empty)."""
    match = _FAILED.match(error) if isinstance(error, str) else None
    if match is None:
        return False
    detail = match.group(1).strip()
    if not detail:
        return True
    status = _STATUS.match(detail)
    if status:
        code = int(status.group(1))
        return code >= 500 or code in (408, 429)
    low = detail.lower()
    return (
        any(word in low for word in _TRANSIENT_WORDS)
        or _M_UNKNOWN.search(low) is not None
        or _TIMEOUT_ONLY.fullmatch(low) is not None
    )


def backoff_base(failures: int) -> float:
    """The wait before the next attempt after `failures` failures in a row (1 or more):
    15 s, 30 s, 60 s, 120 s, 240 s, then 300 s."""
    return min(BACKOFF_MAX_S, BACKOFF_START_S * 2 ** max(0, failures - 1))


def backoff_delay(failures: int, rand: Callable[[], float] = random.random) -> float:
    """`backoff_base` plus up to BACKOFF_JITTER of it, so queues do not retry in step."""
    base = backoff_base(failures)
    return base + base * BACKOFF_JITTER * rand()


def queue_dir(env: dict[str, str] | None = None) -> pathlib.Path:
    """``$HERMES_MATRIX_OUTBOX_QUEUE``, else ``$XDG_STATE_HOME/iris/matrix-outbox-queue``,
    else ``~/.local/state/iris/matrix-outbox-queue``. State, not runtime: it must survive a
    reboot."""
    env = os.environ if env is None else env
    if env.get("HERMES_MATRIX_OUTBOX_QUEUE"):
        return pathlib.Path(env["HERMES_MATRIX_OUTBOX_QUEUE"])
    state = env.get("XDG_STATE_HOME") or os.path.join(
        env.get("HOME") or os.path.expanduser("~"), ".local", "state"
    )
    return pathlib.Path(state) / "iris" / "matrix-outbox-queue"


def max_age_s(env: dict[str, str] | None = None) -> float:
    """``$HERMES_MATRIX_OUTBOX_MAX_AGE`` seconds (above zero), else 12 hours."""
    env = os.environ if env is None else env
    try:
        value = float(env.get("HERMES_MATRIX_OUTBOX_MAX_AGE", ""))
    except ValueError:
        return DEFAULT_MAX_AGE_S
    return value if 0 < value < float("inf") else DEFAULT_MAX_AGE_S


def delay_note_enabled(env: dict[str, str] | None = None) -> bool:
    """On, unless ``$HERMES_MATRIX_OUTBOX_DELAY_NOTE`` is 0, off, false or no."""
    env = os.environ if env is None else env
    value = env.get("HERMES_MATRIX_OUTBOX_DELAY_NOTE", "").strip().lower()
    return value not in {"0", "off", "false", "no"}


def room_key(target: str) -> str:
    """What orders a queue: the room of a target (the home room is its own key)."""
    return parse_target(target)[0] or "matrix"


def _room_tag(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8"), usedforsecurity=False).hexdigest()[:10]


def delay_note(queued_at: float, now: float) -> str:
    """The italic line appended to a message that waited in the queue, e.g.
    ``_(queued at 15:07)_``; the date is added when it was another day."""
    then, today = time.localtime(queued_at), time.localtime(now)
    same_day = (then.tm_year, then.tm_yday) == (today.tm_year, today.tm_yday)
    stamp = time.strftime("%H:%M" if same_day else "%d %b %H:%M", then)
    return f"_(queued at {stamp})_"


_MEDIA_LINE = re.compile(r"^\s*MEDIA:", re.IGNORECASE)


def _classify_reply(out: Any) -> tuple[str, Any]:
    """The sender's reply as ("sent", result), ("transient", error) or ("failed", error)."""
    try:
        result = json.loads(out) if isinstance(out, (str, bytes)) else out
    except ValueError:
        return "failed", "the sender returned a reply that is not JSON"
    if not (isinstance(result, dict) and result.get("error")):
        return "sent", result
    error = str(result["error"])[:300]
    if result.get("timed_out"):
        return "transient", error  # cancelled, but it may have gone out: keep it
    # a failure after part of the request went out would post that part twice
    if (result.get("posted") or 0) == 0 and is_transient(error):
        return "transient", error
    return "failed", error


def with_delay_note(
    message: str, queued_at: float, now: float, enabled: bool = True
) -> str:
    """`message` unchanged, or with `delay_note` on a paragraph of its own when it waited
    more than DELAY_NOTE_AFTER_S. A message that is only MEDIA: lines has no text to
    attach it to and is left alone."""
    if not enabled or now - queued_at <= DELAY_NOTE_AFTER_S:
        return message
    if all(
        _MEDIA_LINE.match(line) or not line.strip() for line in message.splitlines()
    ):
        return message
    return f"{message.rstrip()}\n\n{delay_note(queued_at, now)}"


_QUEUE_NAME = re.compile(r"\d+-\d+-[0-9a-f]+\.json")


class Queue:
    """Requests waiting for a retry: one JSON file each in one directory (0700), written to a
    temporary name and renamed into place (0600), so a crash leaves a whole file or none.

    The file name is ``<ns since epoch>-<sequence>-<room tag>.json``: sorting names sorts by
    time (the sequence keeps one process's order if the clock stalls or steps back), and the
    room is known without reading the file."""

    def __init__(
        self, path: pathlib.Path | str, clock: Callable[[], float] = time.time
    ):
        self.path = pathlib.Path(path)
        self.clock = clock
        self.lock = threading.Lock()  # nosafe: SAFE401
        self._last_ns = 0
        self._seq = 0

    def _ensure_dir(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path, 0o700)

    def names(self) -> list[str]:
        """Queued file names, oldest first. A ``*.json`` file whose name is not one this
        queue writes is renamed ``<name>.bad`` and left out. Temporary files (``.tmp-*``,
        an `add` in progress) are never touched here: see `clean_temps`."""
        try:
            listing = os.listdir(self.path)
        except FileNotFoundError:
            return []
        good = []
        for name in listing:
            if not name.endswith(".json") or name.startswith("."):
                continue
            if _QUEUE_NAME.fullmatch(name):
                good.append(name)
            else:
                _log.warning(
                    "matrix-outbox: stray file %s in the queue, set aside", name
                )
                with contextlib.suppress(OSError):
                    os.replace(self.path / name, self.path / f"{name}.bad")
        return sorted(good)

    def clean_temps(self, min_age: float = TMP_MIN_AGE_S) -> int:
        """Remove ``.tmp-*`` files older than `min_age` seconds: what a crash left between
        the write and the rename. Called once at start, never while sends are served, so
        it cannot take the file of an `add` in progress. Returns how many were removed."""
        removed = 0
        try:
            listing = os.listdir(self.path)
        except FileNotFoundError:
            return 0
        for name in listing:
            if not name.startswith(".tmp-"):
                continue
            try:
                if time.time() - os.stat(self.path / name).st_mtime > min_age:
                    os.unlink(self.path / name)
                    removed += 1
            except OSError as e:
                _log.debug("matrix-outbox: could not remove stale %s: %s", name, e)
        return removed

    def count(self) -> int:
        return len(self.names())

    @staticmethod
    def queued_at(name: str) -> float:
        return int(name.split("-", 1)[0]) / 1e9

    @staticmethod
    def room_tag_of(name: str) -> str:
        return name.rsplit("-", 1)[-1].removesuffix(".json")

    def has_pending(self, key: str) -> bool:
        tag = _room_tag(key)
        return any(self.room_tag_of(n) == tag for n in self.names())

    def add(self, target: str, message: str, text_only: bool) -> str:
        """Write one request; returns its file name (its id). Raises OSError on a disk
        failure and ``QueueFull`` when MAX_QUEUED requests already wait."""
        with self.lock:
            self._ensure_dir()
            if len(self.names()) >= MAX_QUEUED:
                raise QueueFull(f"the retry queue is full ({MAX_QUEUED} requests)")
            ns = max(int(self.clock() * 1e9), self._last_ns)
            self._seq += 1
            self._last_ns = ns
            name = f"{ns:020d}-{self._seq:06d}-{_room_tag(room_key(target))}.json"
            body = {
                "v": 1,
                "target": target,
                "message": message,
                "text_only": bool(text_only),
            }
            tmp = self.path / f".tmp-{uuid.uuid4().hex}"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(tmp, flags, 0o600)  # nosafe: SAFE401
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(body, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path / name)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
            dir_fd = os.open(self.path, os.O_RDONLY)  # nosafe: SAFE401
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return name

    def load(self, name: str) -> dict | None:
        """The request in `name`, or None when it is gone or not a valid request (a bad
        file is renamed to ``<name>.bad`` so it is kept for a look but never retried)."""
        path = self.path / name
        reason = "not a request"
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(body, dict)
                and valid_target(body.get("target"))
                and isinstance(body.get("message"), str)
            ):
                return body
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            reason = type(e).__name__
        _log.warning("matrix-outbox: queue file %s is %s, set aside", name, reason)
        with contextlib.suppress(OSError):
            os.replace(path, self.path / f"{name}.bad")
        return None

    def remove(self, name: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path / name)


class QueueFull(Exception):
    pass


class Outbox:
    """Turns one request line into one reply; `send` is gateway_send (a fake in tests)."""

    def __init__(
        self,
        send: Callable[[str, dict], Any],
        live: Callable[[], bool] | None = None,
        ping: Callable[[], str] | None = None,
        queue: Queue | None = None,
        clock: Callable[[], float] = time.time,
        max_age: float = DEFAULT_MAX_AGE_S,
        note: bool = True,
    ):
        self.send = send
        # channel_send(target, message) -> {"success": True} or {"error": reason};
        # channel_ping(target) -> "" or a reason (a test replaces both)
        self.channel_send: Callable[[str, str], Any] = gateway_channel_send
        self.channel_ping: Callable[[str], str] = gateway_channel_reason
        self.live = live or _matrix_live
        if ping is not None:
            self.ping = ping
        elif live is None:
            self.ping = gateway_ping_reason
        else:  # a custom liveness check (tests): ready exactly when it says live
            self.ping = lambda: "" if _safe_live(live) else _NOT_CONNECTED
        self.lock = threading.Lock()  # nosafe: SAFE401
        self.queue = (
            queue  # None: no retry queue, a transient failure is a plain failure
        )
        self.clock, self.max_age, self.note = clock, max_age, note
        self.rand: Callable[[], float] = (
            random.random
        )  # the backoff jitter; a test pins it
        self.rooms: dict[str, dict] = {}  # room tag -> {"failures": n, "due": epoch}
        # state_lock guards `rooms` and `room_locks`.
        self.state_lock = threading.Lock()  # nosafe: SAFE401
        # One lock per room, held across "has it pending", the attempt and the enqueue (a
        # client) or across one queued item (the drain), so the order of a room cannot invert.
        self.room_locks: dict[str, threading.Lock] = {}
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.thread: threading.Thread | None = None

    def handle(self, raw: bytes) -> dict:
        """The reply for one request. Never raises."""
        try:
            if len(raw) > MAX_REQUEST_BYTES:
                return _fail("request too large")
            try:
                req = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return _fail("bad JSON")
            if not isinstance(req, dict):
                return _fail("request must be a JSON object")
            if req.get("type") == "ping":
                return self._ping(req.get("target"))
            target, message = req.get("target"), req.get("message")
            if not valid_target(target):
                return _fail(
                    "target must be 'matrix', 'matrix:<room>', 'push', '<platform>' "
                    "or '<platform>:<chat_id>'"
                )
            if not isinstance(message, str) or not message.strip():
                return _fail("message is empty")
            if parse_channel(target) is not None:
                return self._send_channel(target, message)
            return self._send(target, message, req.get("text_only") is True)
        except Exception as e:  # noqa: BLE001  # a request must never kill the server
            _log.warning("matrix-outbox: request failed: %s", e)
            return _fail(f"internal error: {type(e).__name__}")

    def _ping_matrix(self) -> dict:
        try:
            reason = self.ping()
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"[:300]
        return {"ok": True} if not reason else _fail(reason)

    def _ping(self, target: Any = None) -> dict:
        if parse_channel(target) is not None:
            try:
                push_reason = self.channel_ping(target)
            except Exception as e:  # noqa: BLE001
                push_reason = f"{type(e).__name__}: {e}"[:300]
            if not push_reason:
                return {"ok": True}
            reply = self._ping_matrix()
            if reply.get("ok"):
                return {"ok": True, "fallback": "matrix", "reason": push_reason}
            return reply
        return self._ping_matrix()

    def _send_channel(self, target: str, message: str) -> dict:
        """Text only, through the gateway's adapter for another platform (``push``,
        ``telegram``, ``telegram:<chat>``...), within the channel budget.
        - sent: answered ok.
        - still running at the budget (it may arrive): answered ok with `uncertain`, never
          followed by a Matrix post, so the text cannot arrive twice.
        - failed for certain (no such platform, not connected, no chat id, the adapter says no
          or raises): the text goes into the Matrix retry queue for the home room (the caller
          is answered at once); with no usable queue it is sent to Matrix synchronously.
        Such a request is itself never queued."""
        platform = parse_channel(target)[0]
        try:
            reason = self.channel_ping(target)
            if not reason:
                out = self.channel_send(target, message)
                if isinstance(out, dict) and out.get("success"):
                    _log.info(
                        "matrix-outbox: sent to %s (%d chars)", platform, len(message)
                    )
                    return {"ok": True, "result": out}
                if isinstance(out, dict) and out.get("timed_out"):
                    why = " ".join(
                        str(out.get("error") or f"{platform} timed out").split()
                    )[:200]
                    _log.warning(
                        "matrix-outbox: %s unconfirmed, not falling back: %s",
                        platform,
                        why,
                    )
                    result = {
                        "success": True,
                        "platform": platform,
                        "uncertain": True,
                        "reason": why,
                    }
                    return {"ok": True, "result": result}
                reason = (
                    str(out.get("error") or f"{platform} send failed")
                    if isinstance(out, dict)
                    else f"{platform} send failed"
                )
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"
        reason = " ".join(reason.split())[:200]
        _log.warning(
            "matrix-outbox: %s not sent, falling back to Matrix: %s", platform, reason
        )
        reply = _fail("no usable queue")
        if self.queue is not None:
            reply = self._enqueue("matrix", message, True, f"{platform}: {reason}")
        if not reply.get("ok"):
            reply = self._send("matrix", message, True)
        if not reply.get("ok"):
            return reply
        result = reply.get("result")
        result = dict(result) if isinstance(result, dict) else {"result": result}
        result.update({"fallback": "matrix", "reason": reason})
        return {**reply, "result": result}

    def _room_lock(self, tag: str) -> threading.Lock:
        with self.state_lock:
            return self.room_locks.setdefault(tag, threading.Lock())  # nosafe: SAFE401

    def _send(self, target: str, message: str, text_only: bool = False) -> dict:
        if self.queue is None:
            return self._send_locked(target, message, text_only)
        room_lock = self._room_lock(_room_tag(room_key(target)))
        started = time.monotonic()
        if not room_lock.acquire(timeout=LOCK_WAIT_S):
            # another send to this room is still running; this one waits its turn in the queue
            return self._enqueue(
                target, message, text_only, "another send to the room is running"
            )
        try:
            # the two waits share one LOCK_WAIT_S, so a caller's total stays under its timeout
            left = max(0.0, LOCK_WAIT_S - (time.monotonic() - started))
            return self._send_locked(target, message, text_only, left)
        finally:
            room_lock.release()

    def _send_locked(
        self, target: str, message: str, text_only: bool, lock_wait: float | None = None
    ) -> dict:
        """The pending check, the attempt and the enqueue, under the room's lock (with no
        queue there is nothing to order)."""
        if self.queue is not None and self.queue.has_pending(room_key(target)):
            # earlier requests to this room are still waiting: go behind them, keep the order
            return self._enqueue(target, message, text_only, "earlier requests wait")
        state, detail = self._attempt(target, message, text_only, lock_wait=lock_wait)
        if state == "sent":
            _log.info("matrix-outbox: sent to %s (%d chars)", target, len(message))
            return {"ok": True, "result": detail}
        if state == "transient" and self.queue is not None:
            reply = self._enqueue(target, message, text_only, str(detail))
            if reply.get("queued"):
                self._backoff(_room_tag(room_key(target)), only_new=True)
            return reply
        if state in ("transient", "failed") and not str(detail).startswith(
            "send failed:"
        ):
            _log.warning("matrix-outbox: send to %s refused: %s", target, detail)
        return _fail(str(detail)[:300])

    def _attempt(
        self,
        target: str,
        message: str,
        text_only: bool,
        queued_at: float | None = None,
        lock_wait: float | None = None,
    ) -> tuple[str, Any]:
        """One try. ("sent", result), ("transient", error: retry later; also the adapter lock
        held too long, nothing was tried, and a send that timed out, which may have been
        delivered, so a retry can post it twice), ("unavailable", reason: no live adapter,
        nothing was tried) or ("failed", error: permanent). `queued_at` marks a retry: a
        long wait adds the delay note."""
        wait = LOCK_WAIT_S if lock_wait is None else lock_wait
        if not self.lock.acquire(timeout=wait):
            return "transient", (
                f"busy: another send is still running after {wait:.0f}s"
            )
        try:
            if not _safe_live(self.live):
                _log.warning(
                    "matrix-outbox: no live Matrix adapter, refused a send to %s",
                    target,
                )
                return "unavailable", _NOT_CONNECTED
            if queued_at is not None:
                message = with_delay_note(message, queued_at, self.clock(), self.note)
            args = {"action": "send", "target": target, "message": message}
            if text_only:
                args["text_only"] = True
            try:
                out = self.send("send_message", args)
            except Exception as e:  # noqa: BLE001
                _log.warning("matrix-outbox: send to %s failed: %s", target, e)
                text = f"send failed: {type(e).__name__}: {e}"[:300]
                if isinstance(e, (ConnectionError, TimeoutError, socket.gaierror)):
                    return "transient", text
                return "failed", text
        finally:
            self.lock.release()
        return _classify_reply(out)

    def _enqueue(self, target: str, message: str, text_only: bool, why: str) -> dict:
        size = len(message.encode("utf-8"))
        if size > MAX_QUEUED_BYTES:
            _log.warning(
                "matrix-outbox: send to %s not queued: %d bytes is over the %d byte limit",
                target,
                size,
                MAX_QUEUED_BYTES,
            )
            return _fail(
                f"not sent and too long to queue ({size} bytes, limit {MAX_QUEUED_BYTES})"
            )
        try:
            name = self.queue.add(target, message, text_only)
        except (QueueFull, OSError) as e:
            _log.warning("matrix-outbox: could not queue a send to %s: %s", target, e)
            return _fail(f"not sent and could not be queued: {e}"[:300])
        _log.warning(
            "matrix-outbox: queued a send to %s (%d chars): %s",
            target,
            len(message),
            " ".join(why.split())[:100],
        )
        self.wake.set()
        return {"ok": True, "queued": True, "result": {"queued": True, "id": name}}

    # --- the drain thread ---------------------------------------------------------------

    def _backoff(self, tag: str, only_new: bool = False) -> float:
        """Record a failed attempt for a room: its next one is due after the backoff.
        With `only_new` a room the drain already tracks is left alone. Returns the seconds
        until the room is due."""
        with self.state_lock:
            state = self.rooms.get(tag)
            if state is not None and only_new:
                return state["due"] - self.clock()
            if state is None:
                state = self.rooms[tag] = {"failures": 0, "due": 0.0}
            state["failures"] += 1
            state["due"] = self.clock() + backoff_delay(state["failures"], self.rand)
            return state["due"] - self.clock()

    def drain_once(self) -> float | None:
        """One pass over the queue, oldest first, per room. A room whose attempt fails with
        a transient error or an unavailable gateway stops there until its backoff is over
        (so later requests stay behind it); a permanent failure or an expired request is
        dropped with a log line that names the room and never the text. Returns the seconds
        until the next room is due, or None when nothing waits."""
        if self.queue is None:
            return None
        rooms: dict[str, list[str]] = {}
        for name in self.queue.names():
            rooms.setdefault(Queue.room_tag_of(name), []).append(name)
        with self.state_lock:
            for tag in [t for t in self.rooms if t not in rooms]:
                del self.rooms[tag]  # emptied: forget its backoff
        soonest: float | None = None
        for tag, names in rooms.items():
            if self.stopping.is_set():
                break
            wait = self._drain_room(tag, names)
            if wait is not None:
                soonest = wait if soonest is None else min(soonest, wait)
        return soonest

    def _drain_room(self, tag: str, names: list[str]) -> float | None:
        room_lock = self._room_lock(tag)
        for name in names:
            if self.stopping.is_set():
                return None
            if not room_lock.acquire(timeout=DRAIN_LOCK_WAIT_S):
                return DRAIN_LOCK_WAIT_S  # a client send to the room is running: look again soon
            try:
                stop, wait = self._drain_item(tag, name)
            finally:
                room_lock.release()
            if stop:
                return wait
        return None

    def _drain_item(self, tag: str, name: str) -> tuple[bool, float | None]:
        """One queued request, under its room's lock. (True, seconds) ends the room's turn."""
        now = self.clock()
        age = now - Queue.queued_at(name)
        if age > self.max_age:
            body = self.queue.load(name)
            where = body["target"] if body else f"room tag {tag}"
            _log.warning(
                "matrix-outbox: dropped a queued send to %s: %.0f s old, over the %.0f s limit",
                where,
                age,
                self.max_age,
            )
            self.queue.remove(name)
            return False, None
        with self.state_lock:
            state = self.rooms.get(tag)
            due = state["due"] if state else 0.0
        if due > now:
            return True, due - now
        body = self.queue.load(name)
        if body is None:
            return False, None
        outcome, detail = self._attempt(
            body["target"],
            body["message"],
            body.get("text_only") is True,
            queued_at=Queue.queued_at(name),
        )
        if outcome == "sent":
            _log.info(
                "matrix-outbox: sent a queued request to %s (%d chars, waited %.0f s)",
                body["target"],
                len(body["message"]),
                self.clock() - Queue.queued_at(name),
            )
            self.queue.remove(name)
            with self.state_lock:
                self.rooms.pop(tag, None)
            return False, None
        if outcome == "failed":
            _log.warning(
                "matrix-outbox: dropped a queued send to %s: refused: %s",
                body["target"],
                " ".join(str(detail).split())[:100],
            )
            self.queue.remove(name)
            return False, None
        # transient or unavailable: this room waits, the order is kept
        return True, self._backoff(tag)

    def _drain_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                wait = self.drain_once()
            except Exception as e:  # noqa: BLE001  # nothing here may take the gateway down
                _log.warning(
                    "matrix-outbox: drain pass failed: %s: %s", type(e).__name__, e
                )
                wait = None
            self.wake.wait(
                IDLE_POLL_S if wait is None else max(0.5, min(wait, IDLE_POLL_S))
            )
            self.wake.clear()

    def start_drain(self) -> None:
        """Start the thread that retries the queue (it resumes what an earlier run left)."""
        if self.queue is None or self.thread is not None:
            return
        self.queue.clean_temps()  # only here: a temp file may be an `add` in progress later
        self.thread = threading.Thread(
            target=self._drain_loop, name="matrix-outbox-drain", daemon=True
        )
        self.thread.start()

    def stop_drain(self, timeout: float = STOP_JOIN_S) -> None:
        """Stop the drain thread after the item it is on, and wait up to `timeout` for it."""
        self.stopping.set()
        self.wake.set()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)


AUDIO_EXTS = {".ogg", ".opus", ".mp3", ".m2a", ".wav", ".m4a", ".flac"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}
SEND_TIMEOUT_S = (
    60.0  # with LOCK_WAIT_S, under the shortest caller timeout (iris-mail, 90 s)
)
# A push (or any other channel) gets its own short budget so the caller always has an answer
# well inside its own timeout (the push adapter's relay request times out at 15 s).
# $HERMES_MATRIX_OUTBOX_CHANNEL_TIMEOUT, or its older name $HERMES_MATRIX_OUTBOX_PUSH_TIMEOUT.
CHANNEL_SEND_TIMEOUT_S = 20.0
LOCK_WAIT_S = 20.0  # a request queued behind a slow upload is refused rather than left to time out


_NOT_CONNECTED = "the gateway's Matrix adapter is not connected"


def parse_target(target: str) -> tuple[str | None, str | None]:
    """(room, thread) from ``matrix`` / ``matrix:<room>[:$<event>]``; room None = home room."""
    rest = target[len("matrix:") :] if target.startswith("matrix:") else ""
    room, sep, thread = rest.partition(":$")
    return room or None, f"${thread}" if sep and thread else None


def media_method(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXTS:
        return "send_image_file"
    if ext in VIDEO_EXTS:
        return "send_video"
    return "send_voice" if ext in AUDIO_EXTS else "send_document"


def _runner() -> Any:
    import gateway.run as gateway_run

    return gateway_run._gateway_runner_ref()


def live_matrix(runner: Any) -> Any:
    """The gateway's own Matrix adapter when it is connected, else None."""
    from gateway.config import Platform

    adapter = runner.adapters.get(Platform.MATRIX) if runner is not None else None
    return adapter if adapter is not None and adapter.is_connected else None


def gateway_ping_reason() -> str:
    """ "" when a send could go out now, else why not. Never raises."""
    try:
        runner = _runner()
        if runner is None:
            return "the gateway runner is not up yet"
        loop = getattr(runner, "_gateway_loop", None)
        if loop is None or not loop.is_running():
            return "the gateway event loop is not running"
        if live_matrix(runner) is None:
            return _NOT_CONNECTED
        return ""
    except Exception as e:  # noqa: BLE001  # e.g. a Hermes update renamed a private name
        return f"cannot check the gateway: {type(e).__name__}: {e}"[:300]


def _platform(name: str) -> Any:
    """Hermes's ``Platform(name)``, or None when it cannot be made (an unknown name)."""
    try:
        from gateway.config import Platform

        return Platform(name)
    except Exception as e:  # noqa: BLE001  # ValueError for an unknown platform, or a rename
        _log.info("matrix-outbox: no platform %r: %s", name, e)
        return None


def live_channel(runner: Any, name: str) -> Any:
    """The gateway's adapter for platform `name` when it is connected, else None."""
    platform = _platform(name)
    if runner is None or platform is None:
        return None
    adapter = runner.adapters.get(platform)
    return adapter if adapter is not None and adapter.is_connected else None


def channel_chat_id(runner: Any, name: str, explicit: str | None) -> str | None:
    """The chat to send to: the explicit one, else the platform's home channel from the
    gateway's config, else (``push`` only) $HERMES_MOBILE_PUSH_HOME_CHANNEL, else "device".
    None when a platform has no chat id at all."""
    if explicit:
        return explicit
    try:
        home = runner.config.get_home_channel(_platform(name))
        if home and home.chat_id:
            return str(home.chat_id)
    except Exception as e:  # noqa: BLE001
        _log.info("matrix-outbox: no configured %s home channel: %s", name, e)
    if name == PUSH_TARGET:
        return os.environ.get("HERMES_MOBILE_PUSH_HOME_CHANNEL", "").strip() or "device"
    return None


def _no_chat(name: str) -> str:
    return f"no chat id for {name}: give {name}:<chat_id> or set a {name} home channel"


def gateway_channel_reason(target: str) -> str:
    """ "" when a send to `target` could go out now, else why not. Never raises."""
    try:
        platform, chat = parse_channel(target) or (None, None)
        if platform is None:
            return "not a channel target"
        runner = _runner()
        if runner is None:
            return "the gateway runner is not up yet"
        loop = getattr(runner, "_gateway_loop", None)
        if loop is None or not loop.is_running():
            return "the gateway event loop is not running"
        if live_channel(runner, platform) is None:
            return f"the gateway's {platform} adapter is missing or not connected"
        if channel_chat_id(runner, platform, chat) is None:
            return _no_chat(platform)
        return ""
    except Exception as e:  # noqa: BLE001
        return f"cannot check the gateway: {type(e).__name__}: {e}"[:300]


def _positive_seconds(raw: str) -> float | None:
    """`raw` as seconds above zero and finite, else None."""
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 0 < value < float("inf") else None


def channel_timeout_s(env: dict[str, str] | None = None) -> float:
    """``$HERMES_MATRIX_OUTBOX_CHANNEL_TIMEOUT`` (else the older
    ``$HERMES_MATRIX_OUTBOX_PUSH_TIMEOUT``) seconds, above zero, else CHANNEL_SEND_TIMEOUT_S."""
    env = os.environ if env is None else env
    for name in (
        "HERMES_MATRIX_OUTBOX_CHANNEL_TIMEOUT",
        "HERMES_MATRIX_OUTBOX_PUSH_TIMEOUT",
    ):
        value = _positive_seconds(env.get(name, ""))
        if value is not None:
            return value
    return CHANNEL_SEND_TIMEOUT_S


def gateway_channel_send(
    target: str, message: str, timeout: float | None = None
) -> dict:
    """Send `message` (verbatim, no MEDIA: handling) through the gateway's adapter for
    `target`'s platform, on the gateway loop. {"success": True, "platform": name},
    {"error": reason}, or, when it is still running after `timeout` (it may yet be
    delivered), {"error": reason, "timed_out": True}."""
    import asyncio
    import concurrent.futures

    timeout = channel_timeout_s() if timeout is None else timeout
    platform, explicit = parse_channel(target) or (None, None)
    if platform is None:
        return {"error": "not a channel target"}
    runner = _runner()
    loop = getattr(runner, "_gateway_loop", None)
    adapter = live_channel(runner, platform)
    if loop is None or not loop.is_running() or adapter is None:
        return {
            "error": f"the gateway's {platform} adapter is missing or not connected"
        }
    chat = channel_chat_id(runner, platform, explicit)
    if chat is None:
        return {"error": _no_chat(platform)}
    future = asyncio.run_coroutine_threadsafe(adapter.send(chat, message), loop)
    try:
        result = future.result(timeout)
    except concurrent.futures.TimeoutError:
        future.cancel()  # the adapter's worker thread may still finish the request
        return {
            "error": f"{platform} send still running after {timeout:.0f}s",
            "timed_out": True,
        }
    if getattr(result, "success", False):
        return {"success": True, "platform": platform}
    return {
        "error": f"{platform} failed: {getattr(result, 'error', None) or 'unknown'}"
    }


def _matrix_live() -> bool:
    return live_matrix(_runner()) is not None


def split_media(message: str) -> tuple[list[str], str, list]:
    """(media paths, text without MEDIA: tags, paths Hermes's delivery filter dropped)."""
    from gateway.platforms.base import BasePlatformAdapter

    media, text = BasePlatformAdapter.extract_media(message)
    dropped: list = []
    media = BasePlatformAdapter.filter_media_delivery_paths(media, dropped=dropped)
    return [path for path, _voice in media], text, dropped


async def deliver(
    adapter: Any,
    room: str,
    thread: str | None,
    message: str,
    text_only: bool = False,
) -> dict:
    """Post the text, then each MEDIA: file, with the live adapter (on the gateway loop).
    With `text_only` the message is posted verbatim and no MEDIA: tag is read."""
    paths, text, dropped = ([], message, []) if text_only else split_media(message)
    if dropped:
        return {"error": f"media refused by Hermes's delivery filter: {dropped}"}
    metadata = {"thread_id": thread} if thread else None
    sends = ([("send", text)] if text.strip() else []) + [
        (media_method(p), p) for p in paths
    ]
    if not sends:
        return {"error": "nothing to send"}
    last = None
    for done, (method, value) in enumerate(sends):
        if method != "send" and not os.path.isfile(value):
            return {"error": f"media file not found: {value}", "posted": done}
        last = await getattr(adapter, method)(room, value, metadata=metadata)
        if not last.success:
            # `posted`: how many parts already went out, so a retry is not made after the
            # first one (it would post that part twice)
            return {"error": f"Matrix {method} failed: {last.error}", "posted": done}
    return {"success": True, "message_id": last.message_id}


def gateway_send(_tool: str, args: dict, timeout: float = SEND_TIMEOUT_S) -> dict:
    """Run `deliver` on the gateway's loop and wait for it (called from a socket thread)."""
    import asyncio
    import concurrent.futures

    from gateway.config import Platform

    runner = _runner()
    loop = getattr(runner, "_gateway_loop", None)
    adapter = live_matrix(runner)
    if loop is None or not loop.is_running() or adapter is None:
        return {"error": "the gateway's Matrix adapter is not connected"}
    room, thread = parse_target(args["target"])
    if room is None:
        home = runner.config.get_home_channel(Platform.MATRIX)
        if not home:
            return {"error": "no Matrix home room is configured"}
        room = home.chat_id
    future = asyncio.run_coroutine_threadsafe(
        deliver(adapter, room, thread, args["message"], bool(args.get("text_only"))),
        loop,
    )
    try:
        result = future.result(timeout)
    except concurrent.futures.TimeoutError:
        # Cancel it so nothing posts after the caller was told. Part of it, or all of it,
        # may already be out: the outbox keeps the request and retries it (at least once).
        future.cancel()
        return {"error": f"send still running after {timeout:.0f}s", "timed_out": True}
    if result.get("success"):
        mirror(room, thread, args["message"], bool(args.get("text_only")))
    return result


def mirror(
    room: str, thread: str | None, message: str, text_only: bool = False
) -> None:
    """Copy the posted text into the room's (or thread's) gateway session, as Hermes's
    send_message does, so a reply there can see what was posted. Best effort."""
    try:
        from gateway.mirror import mirror_to_session

        text = message if text_only else split_media(message)[1]
        if text.strip():
            mirror_to_session(
                "matrix", room, text, thread_id=thread, source_label="iris-matrix-send"
            )
    except Exception as e:  # noqa: BLE001  # a delivered post is not failed by its mirror
        _log.info("matrix-outbox: session mirror skipped: %s", e)


def _safe_live(live: Callable[[], bool]) -> bool:
    """`live()`, False when it cannot be told (fail closed: never risk the one-shot path)."""
    try:
        return bool(live())
    except Exception as e:  # noqa: BLE001
        _log.warning("matrix-outbox: cannot check the Matrix adapter: %s", e)
        return False


def _fail(reason: str) -> dict:
    return {"ok": False, "error": reason}


def read_request(conn: socket.socket) -> bytes:
    """One newline-terminated request, at most MAX_REQUEST_BYTES (+1 so oversize shows)."""
    conn.settimeout(READ_TIMEOUT_S)
    buf = b""
    while b"\n" not in buf and len(buf) <= MAX_REQUEST_BYTES:
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf += chunk
    return buf.split(b"\n", 1)[0]  # over the cap without a newline: handle() refuses it


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        outbox: Outbox = self.server.outbox  # type: ignore[attr-defined]
        try:
            try:
                raw = read_request(self.request)
            except (OSError, TimeoutError):
                reply = _fail("no complete request line within the read timeout")
            else:
                reply = outbox.handle(raw)
            self.request.sendall(json.dumps(reply).encode() + b"\n")
        except Exception as e:  # noqa: BLE001  # a dropped client is not an error
            _log.info("matrix-outbox: connection ended: %s", e)


class OutboxServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, outbox: Outbox):
        self.outbox = outbox
        clear_stale_socket(path)
        super().__init__(path, _Handler)
        os.chmod(
            path, 0o600
        )  # the runtime dir is 0700 already; no process-wide umask change


def clear_stale_socket(path: str) -> None:
    """Remove a dead socket left at `path`. Raises when something else is there: a regular
    file, or a socket another live server still answers on."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(mode):
        raise FileExistsError(f"{path} exists and is not a socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        try:
            probe.connect(path)  # nosafe: SAFE401
        except OSError:
            _log.info("matrix-outbox: removing the dead socket at %s", path)
            os.unlink(path)
            return
    raise FileExistsError(f"another server already listens on {path}")


def serve(
    path: str,
    send: Callable[[str, dict], Any],
    live: Callable[[], bool] | None = None,
    queue: Queue | None = None,
) -> OutboxServer:
    """Bind the socket and return the server (call serve_forever on it). With a `queue`,
    transient failures are queued; start the retry thread with ``server.outbox.start_drain()``."""
    return OutboxServer(path, Outbox(send, live, queue=queue))


def _runner_ready() -> bool:
    import gateway.run as gateway_run  # the module global is replaced when the runner starts

    return gateway_run._gateway_runner_ref() is not None


def _check_ready(ready: Callable[[], bool], seen: set | None = None) -> bool:
    """True when the runner exists, False when not yet or when the check itself fails.

    A failure (a Hermes update renaming a private name raises AttributeError, a half
    started gateway raises ImportError) is logged with its type, message and traceback
    once per distinct error, recorded in `seen`, and the caller keeps polling."""
    seen = set() if seen is None else seen
    try:
        return bool(ready())
    except Exception as e:  # noqa: BLE001  # nothing here may take the gateway down
        key = (type(e).__name__, str(e))
        if key not in seen:
            seen.add(key)
            _log.warning(
                "matrix-outbox: readiness check failed, will keep trying: %s: %s",
                type(e).__name__,
                e,
                exc_info=e,
            )
        return False


def _wait_for_runner(ready: Callable[[], bool], wait_s: float, poll_s: float) -> bool:
    deadline = time.monotonic() + wait_s
    seen: set = set()
    while True:
        if _check_ready(ready, seen):
            return True
        if time.monotonic() >= deadline:
            _log.warning(
                "matrix-outbox: the gateway never became ready, not serving%s",
                " (readiness errors above)" if seen else "",
            )
            return False
        time.sleep(poll_s)


def _serve_when_ready(
    send: Callable[[str, dict], Any],
    path: str,
    ready: Callable[[], bool] = _runner_ready,
    wait_s: float = RUNNER_WAIT_S,
    poll_s: float = RUNNER_POLL_S,
    live: Callable[[], bool] | None = None,
    holder: dict | None = None,
) -> None:
    """Wait for the gateway, then serve. A ``holder["queue"]`` (a `Queue`) turns on the retry
    queue and its drain thread."""
    holder = {} if holder is None else holder
    queue = holder.get("queue")
    try:
        if not _wait_for_runner(ready, wait_s, poll_s) or holder.get("stopped"):
            return
        server = holder["server"] = serve(path, send, live, queue=queue)
        server.outbox.max_age = max_age_s()
        server.outbox.note = delay_note_enabled()
        server.outbox.start_drain()
        _log.info(
            "matrix-outbox: listening on %s%s",
            path,
            f", retry queue {queue.path} ({queue.count()} waiting)"
            if queue is not None
            else "",
        )
        server.serve_forever()
    except Exception as e:  # noqa: BLE001  # never take the gateway down
        _log.warning(
            "matrix-outbox: server stopped: %s: %s", type(e).__name__, e, exc_info=e
        )


def stop(holder: dict, path: str) -> None:
    """Unload: close the server and its socket, so a reload binds a fresh one."""
    holder["stopped"] = True
    server = holder.get("server")
    if server is None:
        return
    server.outbox.stop_drain()
    server.shutdown()
    server.server_close()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    _log.info("matrix-outbox: stopped")


def register(ctx) -> None:
    if not is_gateway_run(sys.argv):
        return
    path, holder = socket_path(), {"queue": Queue(queue_dir())}
    ctx.on_unload(lambda: stop(holder, path))
    threading.Thread(
        target=_serve_when_ready,
        args=(gateway_send, path),
        kwargs={"holder": holder},
        name="matrix-outbox",
        daemon=True,
    ).start()
