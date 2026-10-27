"""Pull server for the reminders queue.

An iPhone Shortcut GETs the pending to-dos and POSTs back the ids it created in
Reminders. The server only ever binds 127.0.0.1 (reach it from the phone through
`tailscale serve`), and every request, whatever the method or path, must carry
`Authorization: Bearer <token>` before the server says anything about its routes.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .common import IrisMailError, config_dir, write_private
from .state import ack_ids, pending_items

log = logging.getLogger("iris_mail")

BIND_HOST = "127.0.0.1"
MAX_BODY_BYTES = 64 * 1024
DRAIN_LIMIT_BYTES = 256 * 1024
MAX_ACK_IDS = 500
PENDING_LIMIT = 100
MAX_LOG_PATH = 120
ID_PATTERN = re.compile(r"[0-9a-f]{32}")
_LENGTH_PATTERN = re.compile(r"[0-9]{1,12}")
_TOKEN_LIKE = re.compile(r"[A-Za-z0-9_-]{20,}")
# Known paths and the one method each accepts.
ROUTES = {"/todos": "GET", "/todos/ack": "POST"}


def token_path() -> Path:
    return config_dir() / "queue_token"


def _tighten(path: Path) -> None:
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        log.warning("%s is mode %o, tightening to 600", path, mode)
        path.chmod(0o600)


def _load_token() -> str:
    """The stored token, or "" when the file is missing or empty."""
    path = token_path()
    try:
        _tighten(path)
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        raise IrisMailError(
            f"cannot read the queue token ({type(exc).__name__})"
        ) from exc


def read_token() -> str:
    """The bearer token the server expects. Raises IrisMailError if there is none."""
    token = _load_token()
    if not token:
        raise IrisMailError(
            "no queue token yet: run `iris-mail queue token-show` first"
        )
    return token


def show_token(rotate: bool = False) -> tuple[str, bool]:
    """Return `(token, created)`, creating the token (or replacing it on rotate)."""
    if not rotate:
        existing = _load_token()
        if existing:
            return existing, False
    token = secrets.token_urlsafe(32)
    write_private(token_path(), token + "\n")
    log.info("wrote a new queue token to %s", token_path())
    return token, True


class _Reject(Exception):
    """Turn a bad request into an error response with a fixed message."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _bearer(header: str | None) -> bytes | None:
    """The credential from `Authorization: Bearer <credential>`, else None."""
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value:
        return None
    return value.encode("latin-1")


def _loggable_path(raw: str) -> str:
    """The request path made safe for a log line: no query, no control characters."""
    path = raw.partition("?")[0].partition("#")[0]
    path = "".join(c if c.isascii() and c.isprintable() else "?" for c in path)
    return _TOKEN_LIKE.sub("<redacted>", path)[:MAX_LOG_PATH]


def parse_ack_ids(raw: bytes) -> list[str]:
    """Validate an ack body: a list of ids, or an object with an `ids` list."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise _Reject(400, "invalid json") from exc
    ids = data.get("ids") if isinstance(data, dict) else data
    if not isinstance(ids, list):
        raise _Reject(400, "expected a list of ids")
    if len(ids) > MAX_ACK_IDS:
        raise _Reject(400, "too many ids")
    if not all(isinstance(i, str) and ID_PATTERN.fullmatch(i) for i in ids):
        raise _Reject(400, "invalid id")
    return ids


class _Handler(BaseHTTPRequestHandler):
    timeout = 15
    server_version = "iris-mail"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    _status = 0
    _consumed = 0

    def __getattr__(self, name: str) -> Any:
        # Route every HTTP method, even ones we do not know, through the same
        # authenticated handler instead of the stock unauthenticated 501.
        if name.startswith("do_"):
            return self._handle
        raise AttributeError(name)

    # Logging: one fixed-shape INFO line per request, never headers or bodies.

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        path = _loggable_path(getattr(self, "path", ""))
        method = "".join(
            c if c.isascii() and c.isprintable() else "?" for c in (self.command or "-")
        )
        log.info("queue-server %s %s -> %s", method[:16], path, code)

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("queue-server: %s", format)

    def log_error(self, format: str, *args: Any) -> None:
        # The format string is a library constant; the args may echo client text.
        log.debug("queue-server: %s", format)

    # Responses.

    def send_error(self, code: int, message: Any = None, explain: Any = None) -> None:
        """Protocol-level failures (bad request line and so on) also answer in JSON."""
        phrase = self.responses.get(int(code), ("error",))[0].lower()
        self._send_json(int(code), {"error": phrase})

    def _send_json(
        self, status: int, payload: Any, headers: dict[str, str] | None = None
    ) -> None:
        if self._status:
            log.warning(
                "queue-server: a response was already sent, dropping %d", status
            )
            return
        self._status = status
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # Request handling.

    def _handle(self) -> None:
        self._status = 0
        self._consumed = 0
        try:
            self._dispatch()
        except _Reject as rejected:
            self._send_json(rejected.status, {"error": rejected.message})
        except Exception as exc:  # noqa: BLE001  answer 500, log the type only, keep serving
            log.error("queue-server: unhandled %s", type(exc).__name__)
            self._send_json(500, {"error": "internal error"})
        self._drain_request_body()

    def _authorized(self) -> bool:
        try:
            expected = read_token()
        except IrisMailError as exc:
            log.error("queue-server: cannot check credentials: %s", exc)
            return False
        presented = _bearer(self.headers.get("Authorization"))
        if presented is None:
            return False
        return hmac.compare_digest(presented, expected.encode("utf-8"))

    def _dispatch(self) -> None:
        if not self._authorized():
            self._send_json(
                401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"}
            )
            return
        path = self.path.partition("?")[0]
        allowed = ROUTES.get(path)
        if allowed is None:
            self._send_json(404, {"error": "not found"})
        elif self.command != allowed:
            self._send_json(405, {"error": "method not allowed"}, {"Allow": allowed})
        elif path == "/todos":
            items = pending_items(PENDING_LIMIT)
            self._send_json(200, {"items": items, "count": len(items)})
        else:
            self._ack()

    def _ack(self) -> None:
        result = ack_ids(parse_ack_ids(self._read_body()), via="shortcut")
        self._send_json(
            200,
            {
                "acked": result.acked,
                "already_acked": result.already,
                "unknown": result.unknown,
            },
        )

    def _declared_length(self) -> int | None:
        """The Content-Length value, None if absent, -1 if malformed."""
        raw = self.headers.get("Content-Length")
        if raw is None:
            return None
        raw = raw.strip()
        return int(raw) if _LENGTH_PATTERN.fullmatch(raw) else -1

    def _read_body(self) -> bytes:
        length = self._declared_length()
        if length is None:
            raise _Reject(400, "length required")
        if length < 0:
            raise _Reject(400, "invalid content length")
        if length > MAX_BODY_BYTES:
            raise _Reject(413, "body too large")
        try:
            data = self.rfile.read(length)
        except OSError as exc:
            log.warning("queue-server: reading the body failed: %s", type(exc).__name__)
            raise _Reject(408, "request timeout") from exc
        self._consumed = len(data)
        if len(data) < length:
            raise _Reject(400, "incomplete body")
        return data

    def _drain_request_body(self) -> None:
        """Discard a small unread body so closing the socket cannot reset the reply."""
        declared = self._declared_length() or 0
        left = declared - self._consumed
        if left <= 0 or declared > DRAIN_LIMIT_BYTES:
            return
        try:
            self.rfile.read(left)
        except OSError as exc:
            log.debug("queue-server: draining the body failed: %s", type(exc).__name__)


class _QueueServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exception()
        name = type(exc).__name__ if exc else "error"
        log.warning("queue-server: connection error: %s", name)


def make_server(port: int) -> ThreadingHTTPServer:
    """A server bound to 127.0.0.1 only. Port 0 picks a free port."""
    try:
        return _QueueServer((BIND_HOST, port), _Handler)
    except OSError as exc:
        raise IrisMailError(
            f"cannot listen on {BIND_HOST}:{port}: {exc.strerror}"
        ) from exc


def serve(port: int) -> None:
    """Serve until interrupted. Fails fast, before binding, if there is no token."""
    read_token()
    server = make_server(port)
    try:
        log.info("listening on %s:%d", BIND_HOST, server.server_address[1])
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("queue-server: interrupted, shutting down")
    finally:
        server.server_close()
