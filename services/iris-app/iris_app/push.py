"""Web Push without a payload: the message only wakes the phone, which then asks this service
over the tailnet what happened. So the push services (Apple's, Google's, Mozilla's) learn that
something happened and nothing else, and no encryption library is needed: the one signature a
push must carry (VAPID, RFC 8292) is made by the `openssl` command.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import pathlib
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from .store import Store

_log = logging.getLogger("iris_app.push")

# Where a subscription may point: the browsers' own services. Anything else would let a paired
# phone make this box send requests to an address of its choice.
SERVICES = re.compile(
    r"(web\.push\.apple\.com|fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com"
    r"|[a-z0-9-]+\.notify\.windows\.com)"
)
TTL_S = 3600
TIMEOUT_S = 15
OPENSSL = "openssl"


def encoded(raw: bytes) -> str:
    """Base64url without padding."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _openssl(*args: str, data: bytes = b"") -> bytes:
    done = subprocess.run(
        [OPENSSL, *args], input=data, capture_output=True, check=True, timeout=10
    )
    return done.stdout


def raw_signature(der: bytes) -> bytes:
    """An ECDSA signature as r and s of 32 bytes each, from openssl's DER form."""
    out, at = b"", 2
    for _ in range(2):
        length = der[at + 1]
        out += der[at + 2 : at + 2 + length].lstrip(b"\0").rjust(32, b"\0")
        at += 2 + length
    return out


class Vapid:
    """This server's key pair for push services, made on first use (mode 0600)."""

    def __init__(self, folder: pathlib.Path, contact: str) -> None:
        self.path = folder / "vapid.pem"
        self.contact = contact
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.path.exists():
            pem = _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout")
            fd = os.open(  # nosafe: SAFE401
                self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(pem)
        der = _openssl("ec", "-in", str(self.path), "-pubout", "-outform", "DER")
        self.public = encoded(der[-65:])

    def header(self, endpoint: str) -> str:
        """The Authorization header of one push."""
        parts = urlsplit(endpoint)
        claims = {
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": int(time.time()) + 12 * 3600,
            "sub": self.contact,
        }
        words = [{"typ": "JWT", "alg": "ES256"}, claims]
        text = ".".join(
            encoded(json.dumps(w, separators=(",", ":")).encode()) for w in words
        )
        der = _openssl("dgst", "-sha256", "-sign", str(self.path), data=text.encode())
        return f"vapid t={text}.{encoded(raw_signature(der))}, k={self.public}"


def acceptable(subscription: Any) -> bool:
    """Whether a browser's subscription names a push service."""
    endpoint = subscription.get("endpoint") if isinstance(subscription, dict) else None
    if not (isinstance(endpoint, str) and re.fullmatch(r"[!-~]{1,2000}", endpoint)):
        return False
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return False
    host = parts.hostname or ""
    plain = parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc
    return plain and SERVICES.fullmatch(host) is not None


class Pusher:
    """Sends the notifications from a thread of its own, so nothing waits for them."""

    def __init__(self, store: Store, vapid: Vapid) -> None:
        self.store = store
        self.vapid = vapid
        self.queue: queue.Queue[str | None] = queue.Queue(100)
        self.thread = threading.Thread(target=self._work, name="push", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def notify(self, title: str, tag: str) -> None:
        """Wake every phone; `title` is what a phone shows once it has asked, in the place
        of the last notification with the same `tag`."""
        self.store.set_meta("notice", json.dumps({"title": title, "tag": tag}))
        try:
            self.queue.put_nowait(title)
        except queue.Full:
            _log.warning("too many notifications waiting; one was dropped")

    def _work(self) -> None:
        while self.queue.get() is not None:
            try:
                devices = [d for d in self.store.devices() if d["push"]]
            except Exception as exc:  # noqa: BLE001  # this thread must outlive any error
                _log.warning("no notification went out: %s", type(exc).__name__)
                continue
            for device in devices:
                try:
                    self._try(device["name"], json.loads(device["push"])["endpoint"])
                except Exception as exc:  # noqa: BLE001
                    _log.warning("push to %s: %s", device["name"], type(exc).__name__)

    def _try(self, name: str, endpoint: str) -> None:
        """Send to one device, three times at most. A subscription its service has ended is
        dropped; the page makes a new one when it is next opened."""
        for wait in (2, 10, 0):
            try:
                status = self.send(endpoint)
            except (
                OSError,
                subprocess.SubprocessError,
                http.client.HTTPException,
            ) as e:
                status = 0
                _log.warning("push to %s failed: %s", name, type(e).__name__)
            if 200 <= status < 300:
                self.store.push_worked(name)
                return
            if status in (404, 410):
                _log.warning("the subscription of %s has ended", name)
                self.store.set_push(name, None)
                return
            _log.warning("push to %s: HTTP %s", name, status)
            if status and status != 429 and status < 500:
                return
            time.sleep(wait)

    def send(self, endpoint: str) -> int:
        """One push; the HTTP status."""
        headers = {
            "Authorization": self.vapid.header(endpoint),
            "TTL": str(TTL_S),
            "Urgency": "high",
            "Content-Length": "0",
        }
        request = urllib.request.Request(  # checked by `acceptable`
            endpoint, b"", headers, method="POST"
        )
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=TIMEOUT_S) as reply:
                return int(reply.status)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        """A push service has no reason to send us elsewhere."""
