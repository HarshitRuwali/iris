"""Read-only Gmail access.

Every Gmail API call in iris-mail goes through `gmail_request`, which can only
issue GET to the five endpoints below. There is no code path that sends,
modifies, trashes or deletes mail, and the OAuth scope (gmail.readonly) would
refuse such calls server-side anyway.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

from .common import IrisMailError
from .mailparse import DEFAULT_BODY_CHARS, message_record

log = logging.getLogger("iris_mail")

GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1"

# Endpoint name -> path template. This table is the whole allowlist.
ALLOWED_ENDPOINTS: dict[str, str] = {
    "users.messages.list": "/users/me/messages",
    "users.messages.get": "/users/me/messages/{id}",
    "users.threads.get": "/users/me/threads/{id}",
    "users.labels.list": "/users/me/labels",
    "users.getProfile": "/users/me/profile",
}
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_MAX_PAGES = 20

# Replaced in tests so retries do not slow the suite down.
_sleep: Callable[[float], None] = time.sleep


class ForbiddenGmailCall(IrisMailError):
    """Raised for any method other than GET or any endpoint off the allowlist."""


class GmailError(IrisMailError):
    """The Gmail API answered with an error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Gmail API {status}: {message}")
        self.status = status


def _build_url(
    base_url: str, endpoint: str, path_id: str | None, params: dict[str, Any] | None
) -> str:
    template = ALLOWED_ENDPOINTS[endpoint]
    if "{id}" in template:
        if path_id is None or not _ID.fullmatch(path_id):
            raise ForbiddenGmailCall(f"{endpoint} needs a plain message or thread id")
        template = template.replace("{id}", path_id)
    elif path_id is not None:
        raise ForbiddenGmailCall(f"{endpoint} takes no id")
    url = base_url.rstrip("/") + template
    return f"{url}?{urllib.parse.urlencode(params, doseq=True)}" if params else url


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        payload = json.loads(exc.read().decode("utf-8"))
        return str(payload.get("error", {}).get("message", exc.reason))[:300]
    except (ValueError, OSError, AttributeError):
        return str(exc.reason)
    finally:
        exc.close()


def gmail_request(
    method: str,
    endpoint: str,
    token: str,
    *,
    path_id: str | None = None,
    params: dict[str, Any] | None = None,
    base_url: str = GMAIL_BASE,
    retries: int = 2,
) -> dict[str, Any]:
    """The only function that talks to the Gmail API: GET on an allowlisted endpoint."""
    if method != "GET":
        raise ForbiddenGmailCall(
            f"Gmail method {method!r} is not allowed: read-only, GET only"
        )
    if endpoint not in ALLOWED_ENDPOINTS:
        raise ForbiddenGmailCall(
            f"Gmail endpoint {endpoint!r} is not on the read-only allowlist"
        )
    url = _build_url(base_url, endpoint, path_id, params)
    request = urllib.request.Request(
        url, method="GET", headers={"Authorization": f"Bearer {token}"}
    )
    for attempt in range(retries + 1):
        try:
            return _read_json(request)
        except IrisMailError as exc:
            _raise_unless_retryable(exc, attempt, retries)
        _sleep(2**attempt)
    raise IrisMailError("Gmail request failed")  # pragma: no cover


def _raise_unless_retryable(exc: IrisMailError, attempt: int, retries: int) -> None:
    """Re-raise `exc` when retrying is pointless: out of attempts, or a client error."""
    permanent = isinstance(exc, GmailError) and exc.status not in _RETRY_STATUS
    if permanent or attempt >= retries:
        raise exc
    log.warning("Gmail request failed (%s); retrying", exc)


def _read_json(request: urllib.request.Request) -> dict[str, Any]:
    """Perform one GET and decode the JSON reply, mapping failures to our errors."""
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise GmailError(exc.code, _http_error_message(exc)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise IrisMailError(f"Gmail API unreachable: {exc}") from exc


class GmailClient:
    """Thin read-only client. `token_provider` returns a fresh access token."""

    def __init__(
        self, token_provider: Callable[[], str], base_url: str = GMAIL_BASE
    ) -> None:
        self._token_provider = token_provider
        self._base_url = base_url

    def _get(self, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        return gmail_request(
            "GET", endpoint, self._token_provider(), base_url=self._base_url, **kwargs
        )

    def profile(self) -> dict[str, Any]:
        return self._get("users.getProfile")

    def labels(self) -> dict[str, str]:
        """Label id -> display name."""
        reply = self._get("users.labels.list")
        return {item["id"]: item["name"] for item in reply.get("labels", [])}

    def thread(self, thread_id: str) -> dict[str, Any]:
        return self._get(
            "users.threads.get", path_id=thread_id, params={"format": "minimal"}
        )

    def message_ids(self, query: str, limit: int) -> Iterator[str]:
        """Yield up to `limit` message ids matching a Gmail search, newest first."""
        seen = 0
        page_token: str | None = None
        for _ in range(_MAX_PAGES):
            params: dict[str, Any] = {"q": query, "maxResults": min(500, limit - seen)}
            if page_token:
                params["pageToken"] = page_token
            reply = self._get("users.messages.list", params=params)
            for item in reply.get("messages", [])[: limit - seen]:
                seen += 1
                yield item["id"]
            page_token = reply.get("nextPageToken")
            if not page_token or seen >= limit:
                return

    def raw_message(self, msg_id: str) -> dict[str, Any]:
        return self._get("users.messages.get", path_id=msg_id, params={"format": "raw"})


def decode_raw(reply: dict[str, Any]) -> bytes:
    """Decode the base64url `raw` field of a messages.get(format=raw) reply."""
    data = reply.get("raw", "")
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def gmail_records(
    client: GmailClient,
    query: str,
    limit: int,
    body_chars: int = DEFAULT_BODY_CHARS,
) -> Iterator[dict[str, Any]]:
    """Fetch messages matching `query` as records; adds `internal_date_ms`."""
    names = client.labels()
    for msg_id in client.message_ids(query, limit):
        reply = client.raw_message(msg_id)
        record = message_record(
            decode_raw(reply),
            msg_id=reply["id"],
            thread_id=reply.get("threadId"),
            labels=[names.get(label, label) for label in reply.get("labelIds", [])],
            snippet=reply.get("snippet"),
            body_chars=body_chars,
        )
        record["internal_date_ms"] = int(reply.get("internalDate", 0))
        yield record
