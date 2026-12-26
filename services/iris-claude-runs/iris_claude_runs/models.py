"""Model calls of the native engine: one streamed reply, from Claude or from a local model.

Messages are kept in the Messages API's shape (content blocks: text, thinking, tool_use,
tool_result) whichever model answers. A model whose name starts with "claude-" is called on
the Messages API; any other name goes to the OpenAI-style chat completions endpoint (the
model queue), and the messages are converted on the way out.

History is append-only. Claude ties a thinking block to everything before it, so blocks are
stored and sent back exactly as they came. The local model has a smaller window: older tool
output is left out of the copy sent to it, never out of the history.

Everything here blocks; the engine runs it on a thread.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import re
import select
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

_log = logging.getLogger("iris_claude_runs.models")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2026-10-21"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
CLAUDE_MAX_TOKENS = 32000
LOCAL_MAX_TOKENS = 8192
CONNECT_TIMEOUT_S = 15
# A kept connection whose other end is gone without a word must fail as soon as a new one
# would: what was sent is confirmed in this time, and a silent end is asked for a sign.
LINK_OPTIONS = (
    ((socket.IPPROTO_TCP, socket.TCP_NODELAY), 1),
    ((socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT), CONNECT_TIMEOUT_S * 1000),
    ((socket.SOL_SOCKET, socket.SO_KEEPALIVE), 1),
    ((socket.IPPROTO_TCP, socket.TCP_KEEPIDLE), CONNECT_TIMEOUT_S),
    ((socket.IPPROTO_TCP, socket.TCP_KEEPINTVL), 5),
)
IDLE_S = 60  # an open connection unused for longer is not used again
READ_TIMEOUT_S = 300  # no byte for this long: the reply is lost
RETRY_WAITS_S = (1.0, 4.0)  # a failed call is tried again after each of these
RETRY_AFTER_MAX_S = 30.0
RETRY_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
CHARS_PER_TOKEN = 3.5
REMOVED = "[older output left out to fit the model's window; run it again if needed]"


TOO_LONG = re.compile(r"too long|too large|context|maximum.{0,20}tokens", re.IGNORECASE)


class ModelError(Exception):
    """A model call failed. The text names the kind of failure, never a key or a prompt."""

    def __init__(
        self, message: str, retry: bool = False, wait_s: float = 0.0, status: int = 0
    ) -> None:
        super().__init__(message)
        self.retry = retry
        self.wait_s = wait_s
        self.status = status
        self.too_long = status in (400, 413) and bool(TOO_LONG.search(message))


class Stopped(Exception):
    """The run was stopped while the model was answering."""


@dataclass
class Reply:
    """One whole assistant message."""

    blocks: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = "end_turn"
    usage: dict[str, int] = field(default_factory=dict)
    model: str = ""


@dataclass
class Call:
    """What one model call is made with."""

    model: str
    system: str
    tools: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    effort: str = "low"


class StopHandle:
    """Lets another thread end a call at any point: `stop` cuts the connection in use."""

    def __init__(self) -> None:
        self.stopped = threading.Event()
        self._socket: socket.socket | None = None
        # So that a stop is either before the connection is given up or finds none.
        self._lock = threading.RLock()  # nosafe: SAFE401

    def watch(self, connected: socket.socket | None) -> None:
        """The connection now in use, None when there is none any more."""
        with self._lock:
            self._socket = connected
            if self.stopped.is_set():
                self.stop()

    def stop(self) -> None:
        """End the call: whoever reads the connection sees it close and raises Stopped."""
        with self._lock:
            self.stopped.set()
            if self._socket is None:
                return
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                _log.debug("the connection was already closed")


def is_claude(model: str) -> bool:
    """Whether `model` is served by the Messages API."""
    return model.startswith("claude-")


# ---- HTTP -------------------------------------------------------------------------------


def _http_error(reply: http.client.HTTPResponse) -> ModelError:
    """The failure of a refused request: its status and the server's error type."""
    try:
        doc = json.loads(reply.read(4096) or b"{}")
        error = doc.get("error") if isinstance(doc, dict) else None
        kind = str(error.get("type") or "") if isinstance(error, dict) else ""
        if isinstance(error, str):
            kind = error[:200]
        detail = (
            str(error.get("message") or "")[:200] if isinstance(error, dict) else ""
        )
    except (OSError, ValueError):
        kind = detail = ""
    try:
        wait = min(float(reply.headers.get("retry-after") or 0), RETRY_AFTER_MAX_S)
    except ValueError:
        wait = 0.0
    text = " ".join(x for x in (f"HTTP {reply.status}", kind, detail) if x)
    return ModelError(text, reply.status in RETRY_STATUS, wait, reply.status)


class Links:
    """Connections to the model servers, kept open between the calls of a run: a new one
    costs a few round trips and its slow start at every step."""

    def __init__(self) -> None:
        self.lock = threading.Lock()  # nosafe: SAFE401
        self.idle: list[tuple[str, float, http.client.HTTPConnection]] = []
        self.context: ssl.SSLContext | None = (
            None  # loading the certificates takes time
        )

    def take(self, url: str) -> http.client.HTTPConnection | None:
        """An open connection to the url's host that is still good, or None."""
        place = urllib.parse.urlsplit(url).netloc
        with self.lock:
            now = time.monotonic()
            old = [e for e in self.idle if now - e[1] > IDLE_S]
            self.idle = [e for e in self.idle if now - e[1] <= IDLE_S]
            found = next((e for e in reversed(self.idle) if e[0] == place), None)
            if found:
                self.idle.remove(found)
        for _, _, link in old:
            link.close()
        if found is None:
            return None
        link = found[2]
        if link.sock is None or select.select([link.sock], [], [], 0)[0]:
            link.close()  # something to read before anything was asked: it was closed
            return None
        return link

    def open(self, url: str) -> http.client.HTTPConnection:
        """A new connection to the url's host."""
        parts = urllib.parse.urlsplit(url)
        host, wait = parts.hostname or "", CONNECT_TIMEOUT_S
        if parts.scheme == "https":
            self.context = self.context or ssl.create_default_context()
            link: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, parts.port, timeout=wait, context=self.context
            )
        else:
            link = http.client.HTTPConnection(host, parts.port, timeout=wait)
        link.connect()  # nosafe: SAFE401
        for option, value in LINK_OPTIONS:
            link.sock.setsockopt(*option, value)
        link.sock.settimeout(READ_TIMEOUT_S)
        return link

    def keep(self, url: str, link: http.client.HTTPConnection) -> None:
        """Put back a connection whose answer was read to its end."""
        place = urllib.parse.urlsplit(url).netloc
        with self.lock:
            self.idle.append((place, time.monotonic(), link))


def _ask(
    links: Links, url: str, headers: dict[str, str], data: bytes, stop: StopHandle
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """Send the request; the connection and the answer's start. A kept connection the server
    has just closed is replaced once (nothing of an answer had come)."""
    path = urllib.parse.urlsplit(url).path or "/"
    for link in (links.take(url), None):
        kept = link is not None
        link = link or links.open(url)  # nosafe: SAFE401
        stop.watch(link.sock)
        try:
            link.request("POST", path, data, headers)
            return link, link.getresponse()
        except (ConnectionError, http.client.BadStatusLine):
            link.close()
            if not kept or stop.stopped.is_set():
                raise
        except BaseException:
            link.close()
            raise
    raise ConnectionError  # not reached


def sse_events(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    stop: StopHandle,
    links: Links | None = None,
) -> Iterator[dict[str, Any]]:
    """POST `body` and yield each `data:` object of the event stream that comes back."""
    links = links or Links()
    link = None
    try:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", **headers}
        link, reply = _ask(links, url, headers, data, stop)
        if reply.status != 200:
            raise _http_error(reply)
        for raw in reply:
            if stop.stopped.is_set():
                raise Stopped
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data:") and line != "data: [DONE]":
                yield json.loads(line[5:])
        if not reply.will_close:
            stop.watch(None)  # a stop from now on must not reach whoever has it next
            links.keep(url, link)
            link = None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        if stop.stopped.is_set():
            raise Stopped from None
        raise ModelError(f"no reply ({type(exc).__name__})", retry=True) from None
    finally:
        stop.watch(None)
        if link is not None:
            link.close()
    if stop.stopped.is_set():
        raise Stopped


# ---- Claude -----------------------------------------------------------------------------


def claude_body(call: Call) -> dict[str, Any]:
    """The Messages API request. The system prompt and the tools never change within a
    session, so they and the conversation so far are read from the cache."""
    cache = {"type": "ephemeral"}
    body: dict[str, Any] = {
        "model": call.model,
        "max_tokens": CLAUDE_MAX_TOKENS,
        "stream": True,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": call.effort},
        "system": [{"type": "text", "text": call.system, "cache_control": cache}],
        "cache_control": cache,
        "messages": call.messages,
    }
    if call.tools:
        body["tools"] = [{**t, "eager_input_streaming": True} for t in call.tools]
    if "haiku" not in call.model:  # Haiku has no server-side fallback
        body["fallbacks"] = "default"
    return body


class ClaudeReader:
    """Builds the reply from the Messages API's stream events."""

    def __init__(self, on_text: Callable[[str], None]) -> None:
        self.on_text = on_text
        self.reply = Reply()
        self.partial: dict[int, str] = {}
        self.ended = False

    def take(self, event: dict[str, Any]) -> None:
        """One stream event."""
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message") or {}
            self.reply.model = str(message.get("model") or "")
            self._usage(message.get("usage"))
        elif kind == "content_block_start":
            self.reply.blocks.append(dict(event.get("content_block") or {}))
        elif kind == "content_block_delta":
            self._delta(int(event.get("index", -1)), event.get("delta") or {})
        elif kind == "content_block_stop":
            self._close(int(event.get("index", -1)))
        elif kind == "message_delta":
            self._ending(event)
        elif kind == "message_stop":
            self.ended = True
        elif kind == "error":
            error = event.get("error") or {}
            raise ModelError(str(error.get("type") or "stream error"), retry=True)

    def _ending(self, event: dict[str, Any]) -> None:
        stop = (event.get("delta") or {}).get("stop_reason")
        self.reply.stop_reason = str(stop or self.reply.stop_reason)
        self._usage(event.get("usage"))

    def _usage(self, usage: Any) -> None:
        for key, value in (usage or {}).items():
            if isinstance(value, int) and not isinstance(value, bool):
                self.reply.usage[key] = value

    def _delta(self, index: int, delta: dict[str, Any]) -> None:
        block = self.reply.blocks[index]
        kind = delta.get("type")
        if kind == "text_delta":
            block["text"] = block.get("text", "") + delta["text"]
            self.on_text(delta["text"])
        elif kind == "input_json_delta":
            self.partial[index] = self.partial.get(index, "") + delta["partial_json"]
        elif kind == "thinking_delta":
            block["thinking"] = block.get("thinking", "") + delta["thinking"]
        elif kind == "signature_delta":
            block["signature"] = block.get("signature", "") + delta["signature"]

    def _close(self, index: int) -> None:
        if index in self.partial:
            self.reply.blocks[index]["input"] = parse_input(self.partial.pop(index))


def parse_input(text: str) -> dict[str, Any]:
    """A tool call's arguments. Text that is not a JSON object comes back under
    INVALID_JSON, which no tool accepts, so the model is told and can call again."""
    try:
        value = json.loads(text or "{}")
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {"INVALID_JSON": text[:2000]}


# ---- the local model --------------------------------------------------------------------


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        str(b.get("text", "")) for b in content or [] if isinstance(b, dict)
    )


def _chat_assistant(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    calls = [
        {
            "id": b["id"],
            "type": "function",
            "function": {"name": b["name"], "arguments": json.dumps(b["input"])},
        }
        for b in blocks
        if b.get("type") == "tool_use"
    ]
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = calls
    return message


def chat_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The conversation as chat completions messages (thinking blocks are left out)."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            out.append({"role": message["role"], "content": content})
        elif message["role"] == "assistant":
            out.append(_chat_assistant(content))
        else:
            out += [
                {
                    "role": "tool",
                    "tool_call_id": b["tool_use_id"],
                    "content": _result_text(b.get("content")),
                }
                for b in content
                if b.get("type") == "tool_result"
            ]
    return out


def fit(messages: list[dict[str, Any]], budget_tokens: int) -> list[dict[str, Any]]:
    """`messages` (chat form) with the oldest tool output replaced until they fit; the last
    four messages are always whole. It is replaced a quarter of the budget at a time: the
    server has read the unchanged beginning already, and each new cut makes it read again."""
    budget = budget_tokens * CHARS_PER_TOKEN
    over = sum(len(json.dumps(m)) for m in messages) - budget
    if over > 0:
        over = math.ceil(over / (budget / 4)) * (budget / 4)
    out = list(messages)
    for index, message in enumerate(messages[:-4]):
        if over <= 0:
            break
        saved = len(str(message.get("content") or "")) - len(REMOVED)
        if message["role"] == "tool" and saved > 0:
            out[index] = {**message, "content": REMOVED}
            over -= saved
    return out


class ChatReader:
    """Builds the reply from chat completions stream chunks."""

    def __init__(self, on_text: Callable[[str], None]) -> None:
        self.on_text = on_text
        self.text = ""
        self.calls: dict[int, dict[str, str]] = {}
        self.finish = ""
        self.usage: dict[str, int] = {}

    def take(self, chunk: dict[str, Any]) -> None:
        """One chunk."""
        if chunk.get("error"):
            raise ModelError("the local model returned an error", retry=True)
        usage = chunk.get("usage") or {}
        if usage:
            details = usage.get("prompt_tokens_details") or {}
            cached = int(details.get("cached_tokens") or 0)
            self.usage = {
                "input_tokens": int(usage.get("prompt_tokens") or 0) - cached,
                "output_tokens": int(usage.get("completion_tokens") or 0),
                "cache_read_input_tokens": cached,
            }
        for choice in chunk.get("choices") or []:
            self.finish = choice.get("finish_reason") or self.finish
            self._delta(choice.get("delta") or {})

    def _delta(self, delta: dict[str, Any]) -> None:
        if delta.get("content"):
            self.text += delta["content"]
            self.on_text(delta["content"])
        for part in delta.get("tool_calls") or []:
            index = int(part.get("index", len(self.calls)))
            call = self.calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
            function = part.get("function") or {}
            call["id"] = part.get("id") or call["id"]
            call["name"] = function.get("name") or call["name"]
            call["arguments"] += function.get("arguments") or ""

    def reply(self, model: str) -> Reply:
        """The whole message, in the Messages API's shape."""
        blocks: list[dict[str, Any]] = []
        if self.text.strip():
            blocks.append({"type": "text", "text": self.text})
        for index, call in sorted(self.calls.items()):
            blocks.append(
                {
                    "type": "tool_use",
                    "id": call["id"] or f"call_{index}",
                    "name": call["name"],
                    "input": parse_input(call["arguments"]),
                }
            )
        stop = "max_tokens" if self.finish == "length" else "end_turn"
        if self.calls and stop == "end_turn":
            stop = "tool_use"
        return Reply(blocks, stop, self.usage, model)


# ---- one call, with its retries -----------------------------------------------------------


class Models:
    """The two endpoints and what they need. `fallback` names the model that takes over
    when the first cannot be reached ("" for none)."""

    def __init__(
        self,
        api_key: str = "",
        local_url: str = "",
        local_context: int = 60000,
        fallback: str = "",
        anthropic_url: str = ANTHROPIC_URL,
        waits: tuple[float, ...] = RETRY_WAITS_S,
        local_effort: str = "none",
    ) -> None:
        self.api_key = api_key
        self.local_url = local_url
        self.local_context = local_context
        self.fallback = fallback
        self.anthropic_url = anthropic_url
        self.waits = waits
        self.local_effort = "" if local_effort == "off" else local_effort
        self.links = Links()

    def reply(
        self, call: Call, on_text: Callable[[str], None], stop: StopHandle
    ) -> Reply:
        """The model's reply; `on_text` gets the text as it comes. A failure that may pass
        is tried again, then the fallback model is, but never once text has been given out
        (it would be said twice)."""
        said = False

        def tell(text: str) -> None:
            nonlocal said
            said = True
            on_text(text)

        chain = [call.model]
        if self.fallback and self.fallback != call.model:
            chain.append(self.fallback)
        failure = ModelError("no model is configured")
        for model in chain:
            attempt = Call(model, call.system, call.tools, call.messages, call.effort)
            for wait in (*self.waits, None):
                try:
                    return self._once(attempt, tell, stop)
                except ModelError as exc:
                    failure = exc
                    _log.warning("%s: %s", model, exc)
                if failure.too_long:  # another model does not make it shorter
                    raise failure
                if said:
                    raise failure
                if wait is None or not failure.retry:
                    break
                if stop.stopped.wait(max(wait, failure.wait_s)):
                    raise Stopped
        raise failure

    def _once(
        self, call: Call, on_text: Callable[[str], None], stop: StopHandle
    ) -> Reply:
        if is_claude(call.model):
            return self._claude(call, on_text, stop)
        return self._local(call, on_text, stop)

    def _claude(
        self, call: Call, on_text: Callable[[str], None], stop: StopHandle
    ) -> Reply:
        if not self.api_key:
            raise ModelError("no Anthropic key is configured")
        headers = {"x-api-key": self.api_key, "anthropic-version": ANTHROPIC_VERSION}
        body = claude_body(call)
        if "fallbacks" in body:
            headers["anthropic-beta"] = FALLBACK_BETA
        reader = ClaudeReader(on_text)
        for event in sse_events(self.anthropic_url, headers, body, stop, self.links):
            reader.take(event)
        if not reader.ended:
            raise ModelError("the reply was cut off", retry=True)
        return reader.reply

    def _local(
        self, call: Call, on_text: Callable[[str], None], stop: StopHandle
    ) -> Reply:
        if not self.local_url:
            raise ModelError("no local model endpoint is configured")
        body: dict[str, Any] = {
            "model": call.model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": LOCAL_MAX_TOKENS,
            "messages": fit(
                chat_messages(call.system, call.messages), self.local_context
            ),
        }
        if self.local_effort:
            body["reasoning_effort"] = self.local_effort
        if call.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["input_schema"],
                    },
                }
                for t in call.tools
            ]
        reader = ChatReader(on_text)
        for chunk in sse_events(self.local_url, {}, body, stop, self.links):
            reader.take(chunk)
        if not reader.finish:
            raise ModelError("the reply was cut off", retry=True)
        return reader.reply(call.model)
