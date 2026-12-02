# ruff: noqa: N999  (Hermes plugin directories are hyphenated by convention)
"""Matrix posts for Iris's scripts, sent by the running gateway.

**Why.** The gateway (``hermes gateway run``) holds one Matrix end-to-end encrypted
device. Every ``hermes send -t matrix`` is a separate process that builds its own
adapter on the *same* crypto store and device: it advances the olm ratchets the gateway
also holds in memory, and parallel sends race each other. The phone then shows "Waiting
for this message". Hermes says the same in ``_send_matrix_via_adapter`` (one-shot sends are
for cron only).

**What.** In the gateway process only, this plugin serves a Unix stream socket. A client
(``iris-matrix-send``, the Rust command built from ``services/iris-matrix-send``; the Python file
``iris_matrix_send.py`` beside this one is its reference, not installed) writes one JSON line and
reads one::

    -> {"target": "matrix" | "matrix:<room>[:<thread>]", "message": "text, may carry MEDIA:/abs/path lines"}
    <- {"ok": true, "result": {"success": true, "message_id": "$event"}}
    <- {"ok": false, "error": "short reason"}

An optional ``"text_only": true`` skips media extraction: the message is posted verbatim
as one text, so a ``MEDIA:<path>`` in forwarded model or mail text uploads nothing. A
request ``{"type": "ping"}`` sends nothing and answers ``{"ok": true}`` only when a send
could go out right now (gateway runner present, its loop running, a connected Matrix
adapter), else ``{"ok": false, "error": "reason"}``. A request without ``type`` is a send.

The target must be exactly ``matrix`` or start with ``matrix:``; an empty message, bad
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
import json
import logging
import os
import pathlib
import socket
import socketserver
import stat
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

_log = logging.getLogger("matrix_outbox")

MAX_REQUEST_BYTES = 256 * 1024
READ_TIMEOUT_S = 10.0
RUNNER_WAIT_S = 300.0
RUNNER_POLL_S = 1.0


def socket_path(env: dict[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    if env.get("HERMES_MATRIX_OUTBOX"):
        return env["HERMES_MATRIX_OUTBOX"]
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return str(pathlib.Path(runtime) / "hermes-matrix-outbox.sock")


def is_gateway_run(argv: list[str]) -> bool:
    return "gateway" in argv and "run" in argv


def valid_target(target: Any) -> bool:
    return isinstance(target, str) and (
        target == "matrix" or target.startswith("matrix:")
    )


class Outbox:
    """Turns one request line into one reply; `send` is gateway_send (a fake in tests)."""

    def __init__(
        self,
        send: Callable[[str, dict], Any],
        live: Callable[[], bool] | None = None,
        ping: Callable[[], str] | None = None,
    ):
        self.send = send
        self.live = live or _matrix_live
        if ping is not None:
            self.ping = ping
        elif live is None:
            self.ping = gateway_ping_reason
        else:  # a custom liveness check (tests): ready exactly when it says live
            self.ping = lambda: "" if _safe_live(live) else _NOT_CONNECTED
        self.lock = threading.Lock()  # nosafe: SAFE401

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
                return self._ping()
            target, message = req.get("target"), req.get("message")
            if not valid_target(target):
                return _fail("target must be 'matrix' or start with 'matrix:'")
            if not isinstance(message, str) or not message.strip():
                return _fail("message is empty")
            return self._send(target, message, req.get("text_only") is True)
        except Exception as e:  # noqa: BLE001  # a request must never kill the server
            _log.warning("matrix-outbox: request failed: %s", e)
            return _fail(f"internal error: {type(e).__name__}")

    def _ping(self) -> dict:
        try:
            reason = self.ping()
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"[:300]
        return {"ok": True} if not reason else _fail(reason)

    def _send(self, target: str, message: str, text_only: bool = False) -> dict:
        if not self.lock.acquire(timeout=LOCK_WAIT_S):
            return _fail(
                f"busy: another send is still running after {LOCK_WAIT_S:.0f}s"
            )
        try:
            if not _safe_live(self.live):
                _log.warning(
                    "matrix-outbox: no live Matrix adapter, refused a send to %s",
                    target,
                )
                return _fail(_NOT_CONNECTED)
            args = {"action": "send", "target": target, "message": message}
            if text_only:
                args["text_only"] = True
            try:
                out = self.send("send_message", args)
            except Exception as e:  # noqa: BLE001
                _log.warning("matrix-outbox: send to %s failed: %s", target, e)
                return _fail(f"send failed: {type(e).__name__}: {e}"[:300])
        finally:
            self.lock.release()
        try:
            result = json.loads(out) if isinstance(out, (str, bytes)) else out
        except ValueError:
            return _fail("the sender returned a reply that is not JSON")
        if isinstance(result, dict) and result.get("error"):
            _log.warning(
                "matrix-outbox: send to %s refused: %s", target, result["error"]
            )
            return _fail(str(result["error"])[:300])
        _log.info("matrix-outbox: sent to %s (%d chars)", target, len(message))
        return {"ok": True, "result": result}


AUDIO_EXTS = {".ogg", ".opus", ".mp3", ".m2a", ".wav", ".m4a", ".flac"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}
SEND_TIMEOUT_S = (
    60.0  # with LOCK_WAIT_S, under the shortest caller timeout (iris-mail, 90 s)
)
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
    for method, value in sends:
        if method != "send" and not os.path.isfile(value):
            return {"error": f"media file not found: {value}"}
        last = await getattr(adapter, method)(room, value, metadata=metadata)
        if not last.success:
            return {"error": f"Matrix {method} failed: {last.error}"}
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
        # not cancelled: it may still go out, and a retry could post it twice
        return {"error": f"send still running after {timeout:.0f}s"}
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
    path: str, send: Callable[[str, dict], Any], live: Callable[[], bool] | None = None
) -> OutboxServer:
    """Bind the socket and return the server (call serve_forever on it)."""
    return OutboxServer(path, Outbox(send, live))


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
    holder = {} if holder is None else holder
    try:
        if not _wait_for_runner(ready, wait_s, poll_s) or holder.get("stopped"):
            return
        server = holder["server"] = serve(path, send, live)
        _log.info("matrix-outbox: listening on %s", path)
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
    server.shutdown()
    server.server_close()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    _log.info("matrix-outbox: stopped")


def register(ctx) -> None:
    if not is_gateway_run(sys.argv):
        return
    path, holder = socket_path(), {}
    ctx.on_unload(lambda: stop(holder, path))
    threading.Thread(
        target=_serve_when_ready,
        args=(gateway_send, path),
        kwargs={"holder": holder},
        name="matrix-outbox",
        daemon=True,
    ).start()
