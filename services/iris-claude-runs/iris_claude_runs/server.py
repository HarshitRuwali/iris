"""The HTTP side: the runs API on 127.0.0.1, bearer-token authenticated.

Routes (the ones the voice relay uses; see CONTRACT.md):

    GET  /health                    no token; {"status": "ok"}
    POST /v1/runs                   start a run; 202 {"run_id", "status", "replayed"}
    GET  /v1/runs[?status=<status>]  the runs, newest first (what waits for an approval);
                                    &seen=<version>&wait=<s> answers at the next change
    GET  /v1/runs/<id>              the run's status document
    GET  /v1/runs/<id>/events       server-sent events, replayed from the first event
    POST /v1/runs/<id>/stop         interrupt a run
    POST /v1/runs/<id>/approval     {"choice": "once"|"deny"[, "request_id"]}

The server is one `ThreadingHTTPServer`; each request is a thread, an event stream is a
thread that waits on the run's condition.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import engine, store, wire

_log = logging.getLogger("iris_claude_runs.server")

MAX_BODY = 1 << 20
KEEPALIVE_S = 15
SESSION_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
RUN_PATH = re.compile(r"^/v1/runs/([A-Za-z0-9_-]{1,80})(?:/(events|stop|approval))?$")
STATUS = re.compile(r"(?:^|&)status=([a-z_]{1,40})(?:&|$)")
SEEN = re.compile(r"(?:^|&)seen=(\d{1,18})(?:&|$)")
WAIT = re.compile(r"(?:^|&)wait=(\d{1,6})(?:&|$)")
MAX_WAIT_S = 25
LAST_SEQ = re.compile(r"(?:^|&)last_seq=(-?\d+)")


class ApiError(Exception):
    """A request the server refuses: status, message and error code."""

    def __init__(
        self,
        status: int,
        message: str,
        code: str,
        err_type: str = "invalid_request_error",
    ):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.err_type = err_type


# ---- request parsing ---------------------------------------------------------------------


def _input_text(body: dict[str, Any]) -> str:
    raw = body.get("input")
    if isinstance(raw, list) and raw and isinstance(raw[-1], dict):
        raw = raw[-1].get("content")
    if not isinstance(raw, str) or not raw.strip():
        raise ApiError(400, "Missing 'input' field", "invalid_input")
    return raw


def _session(body: dict[str, Any]) -> str:
    session = body.get("session_id")
    if session is None:
        return ""
    if not (isinstance(session, str) and SESSION_ID.fullmatch(session)):
        raise ApiError(400, "Invalid 'session_id'", "invalid_session_id")
    return session


def _text(body: dict[str, Any], key: str) -> str:
    value = body.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ApiError(400, f"'{key}' must be a string", f"invalid_{key}")
    return value


def _message(i: int, entry: Any) -> dict[str, str]:
    if not isinstance(entry, dict) or {"role", "content"} - set(entry):
        raise ApiError(
            400,
            f"conversation_history[{i}] must have 'role' and 'content' fields",
            "invalid_history",
        )
    return {"role": str(entry["role"]), "content": str(entry["content"])}


def _history(raw: Any) -> list[dict[str, str]]:
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ApiError(
            400,
            "'conversation_history' must be an array of message objects",
            "invalid_history",
        )
    return [_message(i, entry) for i, entry in enumerate(raw)]


def _effort(options: Any) -> str | None:
    reasoning = options.get("reasoning") if isinstance(options, dict) else None
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    return (
        effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
    )


def parse_request(body: Any) -> tuple[engine.RunRequest, str]:
    """Validate a POST /v1/runs body; returns the request and the relay's session id.
    `provider` and unknown fields are ignored (a Claude run has one provider)."""
    if not isinstance(body, dict):
        raise ApiError(400, "Invalid JSON", "invalid_json")
    req = engine.RunRequest(
        text=_input_text(body),
        instructions=_text(body, "instructions"),
        history=_history(body.get("conversation_history")),
        model=_text(body, "model") or None,
        effort=_effort(body.get("model_options")),
    )
    return req, _session(body)


# ---- the routes, independent of the HTTP plumbing -----------------------------------------


class Api:
    """The routes (so tests and the handler call the same code)."""

    def __init__(
        self, eng: engine.Engine, runs: store.RunStore, token: str, default_model: str
    ):
        self.engine = eng
        self.runs = runs
        self.token = token
        self.default_model = default_model

    def authorised(self, header: str | None) -> bool:
        """True for `Authorization: Bearer <token>` with the right token (constant time)."""
        if not header or not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip().encode(), self.token.encode())

    def start(self, body: Any) -> tuple[int, dict[str, Any]]:
        """POST /v1/runs."""
        req, session = parse_request(body)
        ours = not session.startswith("a2a:")
        if ours and self.runs.busy_count() >= self.engine.settings.max_runs:
            raise ApiError(
                429, "Too many runs in flight", "too_many_runs", "rate_limit_error"
            )
        run = store.Run(session, req.model or self.default_model)
        if not session:
            run.doc["session_id"] = run.run_id
        self.runs.add(run)
        self.engine.submit(run, req)
        return 202, {"run_id": run.run_id, "status": "started", "replayed": False}

    def run(self, run_id: str) -> store.Run:
        """The run, or a 404."""
        run = self.runs.get(run_id)
        if run is None:
            raise ApiError(404, f"Run not found: {run_id}", "run_not_found")
        return run

    def list(self, query: str) -> tuple[int, dict[str, Any]]:
        """GET /v1/runs."""
        seen, wait = SEEN.search(query), WAIT.search(query)
        seconds = min(int(wait.group(1)), MAX_WAIT_S) if seen and wait else 0
        version = self.runs.wait_change(int(seen.group(1)) if seen else 0, seconds)
        match = STATUS.search(query)
        found = self.runs.list(match.group(1) if match else "")
        docs = [wire.status_doc(r.snapshot()) for r in found[:100]]
        return 200, {"runs": docs, "version": version}

    def status(self, run_id: str) -> tuple[int, dict[str, Any]]:
        """GET /v1/runs/<id>."""
        return 200, wire.status_doc(self.run(run_id).snapshot())

    def stop(self, run_id: str) -> tuple[int, dict[str, Any]]:
        """POST /v1/runs/<id>/stop."""
        run = self.run(run_id)
        if run.status in wire.TERMINAL:
            return 200, wire.status_doc(run.snapshot())
        if run.status != "stopping":
            self.engine.stop(run)
        return 200, {"run_id": run_id, "status": "stopping"}

    def approval(self, run_id: str, body: Any) -> tuple[int, dict[str, Any]]:
        """POST /v1/runs/<id>/approval."""
        run = self.run(run_id)
        if not isinstance(body, dict):
            raise ApiError(400, "Invalid JSON", "invalid_json")
        choice = wire.canonical_choice(body.get("choice"))
        if choice is None:
            allowed = ", ".join(sorted(wire.APPROVAL_CHOICES))
            raise ApiError(
                400,
                f"Invalid approval choice; expected one of: {allowed}",
                "invalid_approval_choice",
            )
        request_id = body.get("request_id")
        request_id = (
            request_id.strip()
            if isinstance(request_id, str) and request_id.strip()
            else None
        )
        resolved = self.engine.resolve_approval(run.run_id, choice, request_id)
        if resolved <= 0:
            raise ApiError(
                409,
                f"Run has no pending approval like that: {run_id} (a plan needs its request_id)",
                "approval_not_pending",
            )
        doc = {
            "object": "hermes.run.approval_response",
            "run_id": run_id,
            "choice": choice,
        }
        if request_id:
            doc["request_id"] = request_id
        return 200, {**doc, "resolved": resolved}


# ---- the HTTP plumbing -------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    """One request. `api` is set on the subclass `make_handler` builds."""

    api: Api
    server_version = "iris-claude-runs"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        """Request lines stay out of the log (paths hold run ids)."""
        _log.debug("%s", fmt % args)

    def reply(self, status: int, doc: dict[str, Any]) -> None:
        """Send a JSON reply."""
        data = json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> Any:
        """The request's JSON body (None when empty)."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            raise ApiError(413, "Request body too large", "body_too_large")
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"null")
        except ValueError:
            raise ApiError(400, "Invalid JSON", "invalid_json") from None

    def dispatch(self, method: str) -> None:
        """Route one request; every failure becomes a reply."""
        try:
            self.route(method)
        except ApiError as exc:
            self.reply(exc.status, wire.error_body(exc.message, exc.err_type, exc.code))
        except (BrokenPipeError, ConnectionResetError):
            _log.debug("client went away")
        except Exception as exc:  # noqa: BLE001  # a handler bug is a 500, not a dead thread
            _log.warning("request failed: %s", type(exc).__name__)
            self.reply(
                500, wire.error_body("internal error", "server_error", "internal")
            )

    def route(self, method: str) -> None:
        """Authenticate, then find the handler of (method, path)."""
        path = self.path.split("?", 1)[0]
        if method == "GET" and path == "/health":
            self.reply(200, {"status": "ok"})
            return
        if not self.api.authorised(self.headers.get("Authorization")):
            raise ApiError(
                401,
                "Invalid gateway API key (API_SERVER_KEY)",
                "gateway_auth_failed",
                "gateway_auth_error",
            )
        if method == "POST" and path == "/v1/runs":
            self.reply(*self.api.start(self.body()))
            return
        if method == "GET" and path == "/v1/runs":
            self.reply(*self.api.list(self.path.partition("?")[2]))
            return
        match = RUN_PATH.match(path)
        if match is None:
            raise ApiError(404, "Not found", "not_found")
        run_id, action = match.groups()
        self.run_route(method, run_id, action)

    def run_route(self, method: str, run_id: str, action: str | None) -> None:
        """The routes under /v1/runs/<id>."""
        api = self.api
        if (method, action) == ("GET", None):
            self.reply(*api.status(run_id))
        elif (method, action) == ("GET", "events"):
            self.stream(api.run(run_id))
        elif (method, action) == ("POST", "stop"):
            self.reply(*api.stop(run_id))
        elif (method, action) == ("POST", "approval"):
            self.reply(*api.approval(run_id, self.body()))
        else:
            raise ApiError(404, "Not found", "not_found")

    def stream(self, run: store.Run) -> None:
        """Follow a run's events as server-sent events until its end marker."""
        last: int | None = self.last_seq()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(b": open\n\n")
        self.wfile.flush()
        while last is not None:
            last = self.stream_batch(run, last)

    def stream_batch(self, run: store.Run, last: int) -> int | None:
        """Write what is new after `last`; the new last seq, or None at the end marker."""
        batch = run.wait_events(last, KEEPALIVE_S)
        if not batch:
            self.wfile.write(b": keepalive\n\n")
        for seq, ev in batch:
            if ev is None:
                self.wfile.write(b": stream closed\n\n")
                self.wfile.flush()
                return None
            self.wfile.write(wire.sse_frame({**ev, "seq": seq}, seq))
            last = seq
        self.wfile.flush()
        return last

    def last_seq(self) -> int:
        """The seq to replay after: Last-Event-ID, else ?last_seq=, else -1 (everything)."""
        raw = self.headers.get("Last-Event-ID")
        if raw is None and "?" in self.path:
            match = LAST_SEQ.search(self.path.split("?", 1)[1])
            raw = match.group(1) if match else None
        try:
            return max(-1, int(str(raw).strip())) if raw is not None else -1
        except ValueError:
            return -1

    def do_GET(self) -> None:  # http.server's method names
        """GET."""
        self.dispatch("GET")

    def do_POST(self) -> None:
        """POST."""
        self.dispatch("POST")


def make_handler(api: Api) -> type[Handler]:
    """The request handler class bound to `api`."""
    return type("BoundHandler", (Handler,), {"api": api})


def serve(api: Api, port: int) -> ThreadingHTTPServer:
    """The HTTP server on 127.0.0.1:`port` (not yet serving; the caller runs
    `serve_forever`). Only loopback is ever bound."""
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(api))
    server.daemon_threads = True
    return server


def janitor(
    runs: store.RunStore, stop: Any, every_s: float = 60.0, after: Any = None
) -> None:
    """Thread body: forget finished runs past their TTL until `stop` (an Event) is set;
    `after` (a callable) is run each time, for what else goes stale with them."""
    while not stop.wait(every_s):
        dropped = runs.purge()
        if dropped:
            _log.debug(
                "forgot %d finished runs at %s", dropped, time.strftime("%H:%M:%S")
            )
        if after is not None:
            after()
