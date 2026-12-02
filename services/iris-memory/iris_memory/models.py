"""Model clients for the writer (`distill`) and the daily summary.

Two clients, one method: `complete(system, user, max_tokens) -> str`.

* `QueueClient`: the local model-queue proxy (OpenAI chat completions, no key, reasoning off).
  It can be down or slow: every failure is a `ModelError` with a sentence saying what happened.
* `AnthropicClient`: a direct Messages API call to a hosted model, so voice transcripts leave
  the box. It is opt-in: `IRIS_MEMORY_REMOTE_MODEL=1` and a ~/.config/iris/anthropic.key with
  mode 0600. The key is read from the file, sent in one header and never printed, logged or
  put in an error message.

`default_client()` picks the Anthropic client only when both hold, else the queue: a key file
alone never selects the hosted model.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from typing import Protocol

from .http import HttpError, request_json

QUEUE_URL = "http://100.88.214.113:8099/v1/chat/completions"
QUEUE_MODEL = "qwen3.8-27b"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL = "claude-haiku-5-5"
KEY_FILE = "~/.config/iris/anthropic.key"
REMOTE_FLAG = "IRIS_MEMORY_REMOTE_MODEL"
THINKING_HEADROOM = (
    2048  # tokens added to the caller's cap for the model's own thinking
)
log = logging.getLogger("iris-memory")


class ModelError(RuntimeError):
    """The model call failed or returned nothing usable."""


class ModelClient(Protocol):
    name: str

    def complete(self, system: str, user: str, max_tokens: int = 800) -> str: ...


class QueueClient:
    def __init__(
        self, url: str = QUEUE_URL, model: str = QUEUE_MODEL, timeout: float = 90.0
    ):
        self.url, self.model, self.timeout = url, model, timeout
        self.name = f"queue:{model}"

    def complete(self, system: str, user: str, max_tokens: int = 800) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": 0,
            "reasoning_effort": "none",
        }
        try:
            reply = request_json("POST", self.url, payload, timeout=self.timeout)
            text = reply["choices"][0]["message"]["content"]
        except HttpError as err:
            raise ModelError(f"model queue unavailable: {err}") from None
        except (KeyError, IndexError, TypeError):
            raise ModelError("model queue reply has no message content") from None
        if not isinstance(text, str) or not text.strip():
            raise ModelError("model queue returned an empty message")
        return text.strip()


class AnthropicClient:
    def __init__(
        self,
        key_file: str,
        model: str = ANTHROPIC_MODEL,
        url: str = ANTHROPIC_URL,
        timeout: float = 60.0,
    ):
        self.key_file, self.model, self.url, self.timeout = (
            key_file,
            model,
            url,
            timeout,
        )
        self.name = f"anthropic:{model}"

    def _key(self) -> str:
        try:
            key = Path(self.key_file).read_text().strip()
        except OSError as err:
            raise ModelError(
                f"cannot read the Anthropic key file: {err.strerror}"
            ) from None
        if not key:
            raise ModelError("the Anthropic key file is empty")
        return key

    def complete(self, system: str, user: str, max_tokens: int = 800) -> str:
        # No sampling parameters: Claude Haiku 5.5 answers HTTP 400 to a non-default
        # temperature, top_p or top_k. It thinks by default and the thinking counts toward
        # max_tokens, so the cap leaves room for it and effort stays low.
        payload = {
            "model": self.model,
            "max_tokens": max_tokens + THINKING_HEADROOM,
            "output_config": {"effort": "low"},
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        headers = {"x-api-key": self._key(), "anthropic-version": "2023-06-01"}
        try:
            reply = request_json("POST", self.url, payload, headers, self.timeout)
            blocks = reply["content"]
            stop = reply.get("stop_reason")
        except HttpError as err:
            raise ModelError(f"Anthropic API unavailable: {err}") from None
        except (KeyError, TypeError, AttributeError):
            raise ModelError("Anthropic reply has no content") from None
        if stop == "refusal":
            details = reply.get("stop_details")
            category = details.get("category") if isinstance(details, dict) else None
            raise ModelError(
                f"Anthropic declined the request ({category or 'no category'})"
            )
        # A reply can start with thinking blocks: only the text blocks are the answer.
        text = "".join(
            b.get("text", "")
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
        if not text.strip():
            if stop == "max_tokens":
                raise ModelError("Anthropic ran out of max_tokens before any text")
            raise ModelError("Anthropic returned an empty message")
        return text.strip()


def usable_key_file(path: str) -> bool:
    """The key file exists, is a regular file and has no group or other permissions."""
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if info.st_mode & 0o077:
        log.warning("%s is readable by others (want 0600); ignoring it", path)
        return False
    return True


def default_client(env: dict | None = None) -> ModelClient:
    env = os.environ if env is None else env
    key_file = str(
        Path(env.get("IRIS_MEMORY_ANTHROPIC_KEY_FILE") or KEY_FILE).expanduser()
    )
    if env.get(REMOTE_FLAG) == "1" and usable_key_file(key_file):
        return AnthropicClient(
            key_file, env.get("IRIS_MEMORY_ANTHROPIC_MODEL") or ANTHROPIC_MODEL
        )
    return QueueClient(
        env.get("IRIS_MEMORY_MODEL_URL") or QUEUE_URL,
        env.get("IRIS_MEMORY_MODEL") or QUEUE_MODEL,
        float(env.get("IRIS_MEMORY_MODEL_TIMEOUT") or 90.0),
    )
