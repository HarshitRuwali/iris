"""The fast tier on a Claude model: the Messages API instead of a local model server.

The relay builds one request shape (OpenAI chat completions) and reads one stream. When
IRIS_FAST_MODEL names a Claude model ("claude-haiku-5-5"), this module turns that body into a
Messages API request and reads the text out of its events, so nothing else in the relay
changes. IRIS_FAST_URL stays as it is: taking the model setting away goes back to it.

The key is read from a file on each request (IRIS_FAST_KEY_FILE, default
~/.config/iris/anthropic.key), which only its owner may read. It is never logged, and an
error never holds it.

response() reads the head of an answer of either kind of server."""

import http.client
import os
import pathlib
import socket
import stat
import threading

# IRIS_FAST_CLAUDE_URL is for tests: a stand-in for the API.
URL = os.environ.get("IRIS_FAST_CLAUDE_URL") or "https://api.anthropic.com/v1/messages"
VERSION = "2026-10-21"
MODEL_PREFIX = "claude-"


def is_claude(model):
    return model.startswith(MODEL_PREFIX)


def key_file():
    set_to = os.environ.get("IRIS_FAST_KEY_FILE")
    return pathlib.Path(set_to or "~/.config/iris/anthropic.key").expanduser()


def read_key():
    """The API key; OSError (the tier's own kind of failure) when there is none to use."""
    path = key_file()
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PermissionError("the Claude key file is readable by others")
    key = path.read_text(encoding="utf-8").strip()
    if not key:
        raise OSError("the Claude key file is empty")
    return key


def response(conn, seconds):
    """conn.getresponse(), given up with a TimeoutError after `seconds` in all. The timeout of
    a connection bounds each read only, so a server that keeps sending header lines would hold
    the request for as long as it likes."""
    sock, late = conn.sock, threading.Event()

    def give_up():
        late.set()
        try:
            sock.shutdown(socket.SHUT_RDWR)  # ends the read that waits
        except OSError:
            pass  # it has just ended by itself

    timer = threading.Timer(seconds, give_up)
    timer.daemon = True
    timer.start()
    try:
        found = conn.getresponse()
    except (OSError, http.client.HTTPException):
        if not late.is_set():
            raise
    finally:
        timer.cancel()
    if late.is_set():
        conn.close()
        raise TimeoutError("timed out")
    return found


def headers():
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "x-api-key": read_key(),
        "anthropic-version": VERSION,
    }


def body(chat):
    """The Messages API request for a chat completions body. The system prompt is the same
    for every request and carries a cache marker. Thinking is off: a reply is one header line
    or two sentences, capped at a few hundred tokens, and he is waiting for its first word."""
    system = "\n".join(m["content"] for m in chat["messages"] if m["role"] == "system")
    turns = [m for m in chat["messages"] if m["role"] != "system" and m["content"]]
    while turns and turns[0]["role"] != "user":  # a conversation starts with the user
        turns = turns[1:]
    return {
        "model": chat["model"],
        "stream": chat["stream"],
        "max_tokens": chat["max_tokens"],
        "thinking": {"type": "disabled"},
        "output_config": {"effort": "low"},
        "system": [
            {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}
        ],
        "messages": [{"role": m["role"], "content": m["content"]} for m in turns],
    }


def event_text(event):
    """The text of one stream event, "" for an event without any. An error event raises
    OSError, like a connection that broke."""
    if event.get("type") == "error":
        raise OSError("the Claude stream reported an error")
    if event.get("type") != "content_block_delta":
        return ""
    # A thinking or signature delta has no "text".
    return str((event.get("delta") or {}).get("text") or "")
