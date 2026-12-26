"""The HTTP side, on 127.0.0.1 only; `tailscale serve` publishes it inside the tailnet.

    GET    /                         the page and its files (they hold nothing private)
    POST   /v1/pair                  {"code", "name"}; sets the device's cookie
    GET    /v1/me                    the device, the push key, whether the agent answers
    GET    /v1/feed?after=N&wait=S   the items changed after N
    POST   /v1/messages              {"client_id", "text"[, "new_chat"]}
    POST   /v1/approvals/<id>        {"choice": "once"|"deny"}
    POST   /v1/runs/<id>/stop
    PUT    /v1/push                  the browser's subscription; DELETE removes it
    POST   /v1/push/test             ring the phones
    GET    /v1/notice                what the last notification was about

A request needs the login header `tailscale serve` adds and, but for the page and pairing, the
token of a device that login has paired (a cookie, or `Authorization: Bearer`).
"""

from __future__ import annotations

import functools
import gzip
import hashlib
import json
import logging
import pathlib
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import push
from .agent import AgentError
from .hub import Hub
from .store import NameTaken, Store

_log = logging.getLogger("iris_app.server")

LOGIN = "Tailscale-User-Login"
COOKIE = "iris_app"
COOKIE_LIFE_S = 400 * 86400  # the longest a browser keeps one
MAX_BODY = 1 << 16
MAX_TEXT = 20000
MAX_WAIT_S = 25
SMALL = 1000  # bytes not worth compressing
PAGE = pathlib.Path(__file__).resolve().parent / "page"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/manifest+json"),
    "/icon.png": ("icon.png", "image/png"),
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
CLIENT_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
DEVICE = re.compile(r"[A-Za-z0-9._-]{1,32}")
APPROVAL = re.compile(r"/v1/approvals/([A-Za-z0-9_-]{1,80})")
STOP = re.compile(r"/v1/runs/([A-Za-z0-9_-]{1,80})/stop")


@functools.lru_cache(16)
def _packed(data: bytes) -> bytes:
    return gzip.compress(data, 9)


def _page_file(name: str) -> bytes:
    """A file of the page. The worker, the page and its script carry a mark of all the files:
    a phone gets new ones when any has changed, and never keeps some old beside some new."""
    data = (PAGE / name).read_bytes()
    if b"@VERSION@" not in data:
        return data
    every = b"".join((PAGE / n).read_bytes() for n, _ in sorted(FILES.values()))
    return data.replace(b"@VERSION@", hashlib.sha256(every).hexdigest()[:12].encode())


class Refused(Exception):
    """A request that is not served."""

    def __init__(self, status: int, message: str, **more: Any) -> None:
        super().__init__(message)
        self.status = status
        self.doc = {"error": message, **more}


class App:
    """What the handlers work with."""

    def __init__(self, store: Store, hub: Hub, pusher: push.Pusher) -> None:
        self.store = store
        self.hub = hub
        self.pusher = pusher


class Handler(BaseHTTPRequestHandler):
    """One connection. `app` is set on the subclass `serve` makes."""

    app: App
    protocol_version = "HTTP/1.1"
    server_version = "iris-app"
    sys_version = ""
    timeout = 60

    def log_message(self, fmt: str, *args: Any) -> None:
        _log.debug(fmt, *args)

    # ---- in and out ------------------------------------------------------------------------

    def send(self, status: int, data: bytes, kind: str, **headers: str) -> None:
        packed = kind != "image/png" and len(data) > SMALL
        if packed and "gzip" in self.headers.get("Accept-Encoding", ""):
            data = _packed(data) if self.path in FILES else gzip.compress(data, 5)
            headers["Content_Encoding"] = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def reply(self, status: int, doc: dict[str, Any], **headers: str) -> None:
        self.send(status, json.dumps(doc).encode(), "application/json", **headers)

    def body(self) -> dict[str, Any]:
        """The request's JSON object."""
        length = self.headers.get("Content-Length") or "0"
        if not length.isdecimal() or int(length) > MAX_BODY:
            raise Refused(413, "too large")
        raw = self.rfile.read(int(length))
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            raise Refused(415, "send JSON")
        try:
            doc = json.loads(raw)
        except ValueError:
            raise Refused(400, "not JSON") from None
        if not isinstance(doc, dict):
            raise Refused(400, "not a JSON object")
        return doc

    # ---- who asks --------------------------------------------------------------------------

    def login(self) -> str:
        """The tailnet login; `tailscale serve` sets it and drops one a client sends."""
        login = (self.headers.get(LOGIN) or "").strip()
        if not login:
            raise Refused(403, "open this through tailscale serve")
        return login

    def device(self) -> str:
        """The paired device that asks."""
        header = self.headers.get("Authorization") or ""
        token = header[7:].strip() if header.startswith("Bearer ") else ""
        if not token:
            # Read by hand: a cookie another service on this host set may be malformed, and
            # the standard parser gives up on all of them then.
            pairs = (c.split("=", 1) for c in self.headers.get("Cookie", "").split(";"))
            found = [
                p[1].strip() for p in pairs if len(p) == 2 and p[0].strip() == COOKIE
            ]
            token = found[0] if found else ""
        name = self.app.store.device(token, self.login()) if token else None
        if name is None:
            raise Refused(401, "this device is not paired")
        return name

    def same_origin(self) -> None:
        """A change must come from this page, not from another site in the same browser."""
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"https://{self.headers.get('Host')}":
            raise Refused(403, "wrong origin")

    # ---- routes ------------------------------------------------------------------------------

    def dispatch(self) -> None:
        # What is left unread of a body would be taken for the next request, and serve hands
        # the connection to the next one who asks: so it is closed then.
        reading = self.command in ("GET", "HEAD")
        if "Transfer-Encoding" in self.headers or (
            reading and self.headers.get("Content-Length", "0") != "0"
        ):
            self.close_connection = True
        try:
            self.login()
            url = urlsplit(self.path)
            if self.command in ("GET", "HEAD") and url.path in FILES:
                name, kind = FILES[url.path]
                self.send(200, _page_file(name), kind)
                return
            if self.command == "GET":
                self.read(url.path, parse_qs(url.query))
                return
            self.same_origin()
            self.change(url.path, self.body())
        except Refused as exc:
            self.close_connection = True
            self.reply(exc.status, exc.doc)
        except AgentError:
            self.reply(502, {"error": "Iris is not reachable"})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001  # a bug is a 500, not a dead connection
            _log.exception("request failed: %s", type(exc).__name__)
            self.close_connection = True
            self.reply(500, {"error": "internal error"})

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = dispatch

    def read(self, path: str, query: dict[str, list[str]]) -> None:
        name = self.device()
        app = self.app
        if path == "/v1/feed":
            after = _number(query, "after", 1 << 53)
            seq, items = app.store.feed(after, _number(query, "wait", MAX_WAIT_S))
            self.reply(200, {"seq": seq, "items": items, "agent_up": app.hub.up})
        elif path == "/v1/me":
            mine = next(d for d in app.store.devices() if d["name"] == name)
            self.reply(
                200,
                {
                    "device": name,
                    "push_key": app.pusher.vapid.public,
                    "push": bool(mine["push"]),
                    "push_ok": mine["push_ok"],
                    "agent_up": app.hub.up,
                },
            )
        elif path == "/v1/notice":
            waiting = len(app.store.find("approval", "pending"))
            notice = json.loads(app.store.meta("notice") or "{}")
            self.reply(200, {"title": "", "tag": "", **notice, "waiting": waiting})
        else:
            raise Refused(404, "not found")

    def change(self, path: str, body: dict[str, Any]) -> None:
        if (self.command, path) == ("POST", "/v1/pair"):
            self.pair(body)
            return
        name = self.device()
        store, hub = self.app.store, self.app.hub
        approval, stop = APPROVAL.fullmatch(path), STOP.fullmatch(path)
        if (self.command, path) == ("PUT", "/v1/push"):
            if not push.acceptable(body):
                raise Refused(400, "not a push subscription")
            store.set_push(name, {"endpoint": body["endpoint"]})
            self.reply(200, {"push": True})
        elif (self.command, path) == ("DELETE", "/v1/push"):
            store.set_push(name, None)
            self.reply(200, {"push": False})
        elif self.command != "POST":
            raise Refused(404, "not found")
        elif path == "/v1/messages":
            self.message(body)
        elif path == "/v1/push/test":
            self.app.pusher.notify("Notifications work", "test")
            self.reply(202, {})
        elif approval:
            self.approve(approval.group(1), body)
        elif stop:
            if not hub.stop(stop.group(1)):
                raise Refused(404, "not a job of this app")
            self.reply(200, {})
        else:
            raise Refused(404, "not found")

    def pair(self, body: dict[str, Any]) -> None:
        code, name = body.get("code"), body.get("name")
        if not (isinstance(name, str) and DEVICE.fullmatch(name)):
            raise Refused(400, "the name may hold letters, digits, dot, dash")
        code = re.sub(r"\s", "", code) if isinstance(code, str) else ""
        try:
            token = self.app.store.pair(code, name, self.login())
        except NameTaken:
            raise Refused(
                409, "a phone with that name is paired; use another"
            ) from None
        if token is None:
            raise Refused(403, "that code is wrong or too old")
        _log.info("paired %s", name)
        flags = f"Max-Age={COOKIE_LIFE_S}; Path=/; Secure; HttpOnly; SameSite=Strict"
        self.reply(200, {"device": name}, Set_Cookie=f"{COOKIE}={token}; {flags}")

    def message(self, body: dict[str, Any]) -> None:
        client_id, text = body.get("client_id"), body.get("text")
        if not (isinstance(client_id, str) and CLIENT_ID.fullmatch(client_id)):
            raise Refused(400, "client_id is missing")
        if not (isinstance(text, str) and text.strip() and len(text) <= MAX_TEXT):
            raise Refused(400, "the message is empty or too long")
        new_chat = body.get("new_chat") is True
        self.reply(202, self.app.hub.send(client_id, text.strip(), new_chat))

    def approve(self, request_id: str, body: dict[str, Any]) -> None:
        choice = body.get("choice")
        if choice not in ("once", "deny"):
            raise Refused(400, "the choice is once or deny")
        counted, state = self.app.hub.answer(request_id, choice)
        _log.info("answer %s to %s: %s", choice, request_id, state)
        if not counted:
            raise Refused(404 if state == "unknown" else 409, "not open", state=state)
        self.reply(200, {"state": state})


def _number(query: dict[str, list[str]], key: str, most: int) -> int:
    """A whole number of the query, 0 when absent, at most `most`."""
    text = query.get(key, ["0"])[0]
    if not re.fullmatch(r"\d{1,16}", text):
        raise Refused(400, f"{key} must be a number")
    return min(int(text), most)


def serve(app: App, port: int) -> ThreadingHTTPServer:
    """The server on 127.0.0.1 (not yet serving)."""
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.daemon_threads = True
    return server
