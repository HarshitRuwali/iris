"""Minimal OpenAI-compatible chat completions client (standard library only).

The default endpoint is a local OpenAI-compatible server, so mail stays on the
owner's own network (see `Settings.llm_base_url`). Mail is untrusted input; the
callers' system prompts say so.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .common import IrisMailError, Settings

log = logging.getLogger("iris_mail")

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})

# Replaced in tests so retries do not slow the suite down.
_sleep: Callable[[float], None] = time.sleep


class LLMError(IrisMailError):
    """The model endpoint failed or returned nothing usable."""

    def __init__(self, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class Completion:
    text: str
    finish_reason: str


def _request_body(
    settings: Settings, system: str, user: str, max_tokens: int, temperature: float
) -> bytes:
    body: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    body.update(settings.llm_extra_body)
    return json.dumps(body).encode("utf-8")


def check_destination(settings: Settings) -> None:
    """Refuse to send mail content to a host that resolves to a public address.

    The name check in settings cannot see through DNS (a name can point anywhere), so
    the addresses the host resolves to are checked again just before sending.
    """
    if settings.allow_remote_llm:
        return
    parsed = urllib.parse.urlparse(settings.llm_base_url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        found = socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise LLMError(
            f"cannot resolve the model endpoint host ({exc.strerror})"
        ) from exc
    public = [
        a[4][0] for a in found if ipaddress.ip_address(a[4][0].split("%")[0]).is_global
    ]
    if public:
        raise LLMError(
            "the model endpoint resolves to a public address; refusing to send mail content"
        )


def _headers(settings: Settings) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"
    return headers


def _parse_reply(payload: dict[str, Any]) -> Completion:
    try:
        choice = payload["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError("model reply has no choices[0].message.content") from exc
    text = _THINK_BLOCK.sub("", content or "").strip()
    if not text:
        raise LLMError("model returned an empty reply")
    return Completion(text=text, finish_reason=str(choice.get("finish_reason") or ""))


# Never go through an HTTP(S)_PROXY from the environment: mail content must reach the model directly.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _post_json(request: urllib.request.Request, timeout: int) -> dict[str, Any]:
    """POST once; raise LLMError, flagged retryable or not, on any failure."""
    try:
        with _DIRECT.open(request, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        exc.close()
        raise LLMError(
            f"model endpoint answered HTTP {exc.code}",
            retryable=exc.code in _RETRY_STATUS,
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise LLMError(f"model endpoint unreachable: {exc}", retryable=True) from exc
    except json.JSONDecodeError as exc:
        raise LLMError(f"model endpoint sent malformed JSON: {exc.msg}") from exc


def _raise_unless_retryable(exc: LLMError, attempt: int, retries: int) -> None:
    """Re-raise `exc` when retrying is pointless: out of attempts or a permanent failure."""
    if not exc.retryable or attempt >= retries:
        raise exc
    log.warning("model call failed (%s); retrying", exc)


def chat(
    settings: Settings,
    system: str,
    user: str,
    max_tokens: int,
    temperature: float = 0.2,
    retries: int = 2,
) -> Completion:
    """One chat completion. The API key, if any, is only ever sent as a header."""
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    check_destination(settings)
    body = _request_body(settings, system, user, max_tokens, temperature)
    for attempt in range(retries + 1):
        request = urllib.request.Request(
            url, data=body, method="POST", headers=_headers(settings)
        )
        try:
            return _parse_reply(_post_json(request, settings.llm_timeout))
        except LLMError as exc:
            _raise_unless_retryable(exc, attempt, retries)
        _sleep(2 ** (attempt + 1))
    raise LLMError("model call failed")  # pragma: no cover
