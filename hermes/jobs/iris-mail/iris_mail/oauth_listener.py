"""One-shot loopback listener for the OAuth redirect (browser and box on the same machine).

`sign_in_listening` binds 127.0.0.1 first (so the redirect URI is known), starts the
account's pending session, announces the consent URL, then serves requests until one
carries the right `state`. That request's code is exchanged through `finish_auth`, which
verifies the scopes before anything is written. It then answers with a plain page and
returns. Requests that are not the redirect (favicon, a stale tab with another state) are
refused and do not end the wait. After `LISTEN_TIMEOUT_SECONDS` it gives up and stores nothing.
"""

from __future__ import annotations

import html
import http.server
import logging
import os
import secrets
import shutil
import subprocess
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from .common import IrisMailError
from .google_auth import (
    ClientSecret,
    finish_auth,
    load_pending,
    pending_path,
    start_auth,
)

log = logging.getLogger("iris_mail")

LISTEN_TIMEOUT_SECONDS = 600
DEFAULT_LISTEN_PORT = 8765
LOOPBACK = "127.0.0.1"
_HOSTS = frozenset({"127.0.0.1", "localhost"})


class _Flow:
    """What the request handler needs, and where it leaves the outcome."""

    def __init__(self, client: ClientSecret, account: str, state: str) -> None:
        self.client = client
        self.account = account
        self.state = state
        self.result: str | None = None
        self.error: IrisMailError | None = None

    @property
    def done(self) -> bool:
        return self.result is not None or self.error is not None


class _Handler(http.server.BaseHTTPRequestHandler):
    timeout = 5  # a stalled connection must not hold the one-shot listener hostage
    server_version = "iris-mail"

    def log_message(self, *args: Any) -> None:
        return

    def _page(self, status: int, message: str) -> None:
        body = (
            "<!doctype html><meta charset=utf-8><title>iris-mail</title>"
            f"<p>{html.escape(message)}</p>"
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        flow: _Flow = self.server.flow  # type: ignore[attr-defined]
        parsed = urllib.parse.urlparse(self.path)
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if parsed.path != "/" or host not in _HOSTS:
            self._page(404, "Not found.")
            return
        params = urllib.parse.parse_qs(parsed.query)
        state = params.get("state", [""])[0]
        if not state or not secrets.compare_digest(state, flow.state):
            self._page(
                400,
                "This tab does not belong to the sign-in in progress. Nothing was stored.",
            )
            return
        if "code" not in params and "error" not in params:
            self._page(400, "No authorization code in the request.")
            return
        try:
            flow.result = finish_auth(
                flow.client, "?" + parsed.query, flow.account, require_state=True
            )
        except IrisMailError as exc:
            flow.error = exc
            self._page(400, f"Not signed in: {exc}")
            return
        except Exception as exc:  # noqa: BLE001  never print an unexpected exception's text
            flow.error = IrisMailError(f"sign-in failed ({type(exc).__name__})")
            self._page(500, "Not signed in: unexpected error.")
            return
        self._page(200, "Signed in. You can close this tab.")


def open_in_browser(url: str) -> bool:
    """Open `url` with xdg-open when it exists and a display session is available."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    opener = shutil.which("xdg-open")
    if not opener:
        return False
    try:
        subprocess.Popen(
            [opener, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    return True


def sign_in_listening(
    client: ClientSecret,
    account: str,
    *,
    port: int = DEFAULT_LISTEN_PORT,
    calendar: bool = True,
    login_hint: str | None = None,
    announce: Callable[[str, str], None],
    timeout: float = LISTEN_TIMEOUT_SECONDS,
) -> str:
    """Run the loopback sign-in. `announce(url, redirect_uri)` shows the URL to the user."""
    try:
        server = http.server.HTTPServer((LOOPBACK, port), _Handler)
    except OSError as exc:
        raise IrisMailError(
            f"cannot listen on {LOOPBACK}:{port} ({exc.strerror}): pick another --port, "
            "or use the paste flow (`iris-mail gmail auth-url`)"
        ) from exc
    with server:
        redirect_uri = f"http://{LOOPBACK}:{server.server_address[1]}"
        url = start_auth(
            client, account, redirect_uri, calendar=calendar, login_hint=login_hint
        )
        flow = _Flow(client, account, load_pending(account)["state"])
        server.flow = flow  # type: ignore[attr-defined]
        announce(url, redirect_uri)
        deadline = time.monotonic() + timeout
        while not flow.done and (left := deadline - time.monotonic()) > 0:
            server.timeout = min(0.5, left)
            server.handle_request()
    if flow.error:
        raise flow.error
    if flow.result:
        return flow.result
    pending_path(account).unlink(missing_ok=True)
    raise IrisMailError(
        f"no sign-in within {timeout / 60:g} minutes; nothing was stored. "
        "Run the command again."
    )
