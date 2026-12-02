"""One small JSON-over-HTTP helper for the semantic backend and the model clients."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


class HttpError(RuntimeError):
    """A request failed. The message names the URL host and the reason, never a header."""


def request_json(
    method: str,
    url: str,
    payload: object | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
):
    """Send `payload` as JSON and return the decoded JSON reply."""
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    host = urllib.parse.urlparse(url).netloc
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            body = reply.read()
    except urllib.error.HTTPError as err:
        err.close()
        raise HttpError(f"{host} answered HTTP {err.code} {err.reason}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        reason = getattr(err, "reason", err)
        raise HttpError(
            f"{host} did not answer within {timeout:g} s: {reason}"
        ) from None
    try:
        return json.loads(body or b"null")
    except ValueError:
        raise HttpError(f"{host} sent a reply that is not JSON") from None
