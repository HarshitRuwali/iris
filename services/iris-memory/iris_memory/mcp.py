"""The MCP server: `iris-memory mcp` speaks JSON-RPC over stdio, one JSON message per line.

Tools: memory_profile, memory_recall and memory_episodes always; memory_remember only when
`IRIS_MEMORY_MCP_WRITE=1` (what it saves is loaded into every later prompt through `profile()`,
so text injected from a page or a message must not be able to reach it by default). There is
no tool that deletes: `memory_forget` is a CLI action and a correction keeps its history. A
tool failure, a database error included, is a result with `isError: true`, a protocol failure a
JSON-RPC error.

Every tool takes a `scope` argument, `personal` (the default) or `work`.
Work content may be spoken and posted only to the work room, so a call that does not name the
work scope never reads it, and a write whose text has a work signal lands in the work scope
whatever was asked (see `scope.py`).
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import IO

from .guard import SensitiveText
from .memory import Memory
from .scope import PERSONAL, SCOPES, WORK, ScopeError
from .store import TYPES, Fact, ValidationError

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER = {"name": "iris-memory", "version": "0"}
PARSE_ERROR, INVALID_REQUEST, NO_METHOD, INVALID_PARAMS = -32700, -32600, -32601, -32602

SCOPE_PROPERTY = {
    "type": "string",
    "enum": list(SCOPES),
    "default": PERSONAL,
    "description": "personal (default) or work; work content is never mixed into personal",
}

WRITE_FLAG = "IRIS_MEMORY_MCP_WRITE"
WRITE_TOOLS = frozenset({"memory_remember"})

TOOLS = [
    {
        "name": "memory_profile",
        "description": "The always-loaded memory profile: one line per standing fact and preference.",
        "inputSchema": {"type": "object", "properties": {"scope": SCOPE_PROPERTY}},
    },
    {
        "name": "memory_recall",
        "description": "Find remembered facts relevant to a query (keyword and semantic).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "k": {"type": "integer", "minimum": 1, "maximum": 20},
                "scope": SCOPE_PROPERTY,
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_remember",
        "description": (
            "Save a durable fact the owner stated or that surprised you. Never save anything "
            "transient, derivable or secret. A fact with an existing name replaces it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": list(TYPES)},
                "name": {"type": "string"},
                "description": {
                    "type": "string",
                    "description": "one line, used to decide relevance",
                },
                "body": {"type": "string"},
                "scope": SCOPE_PROPERTY,
            },
            "required": ["type", "name", "description", "body"],
        },
    },
    {
        "name": "memory_episodes",
        "description": "Recent exchanges, or a search over all of them.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "n": {"type": "integer", "minimum": 1, "maximum": 50},
                "query": {"type": "string"},
                "since": {"type": "string", "description": "ISO time, with query only"},
                "scope": SCOPE_PROPERTY,
            },
        },
    },
]


def format_fact(fact: Fact) -> str:
    return f"[{fact.id}] ({fact.type}) {fact.name}: {fact.description}\n{fact.body}"


def _scope(args: dict) -> str:
    """The scope argument: personal when absent, a ToolError when it is not a scope."""
    scope = args.get("scope", PERSONAL)
    if scope not in SCOPES:
        raise ToolError(f"scope must be one of {', '.join(SCOPES)}")
    return scope


class ToolError(Exception):
    """A tool call that fails with a message the caller can read."""


def _recall(memory: Memory, args: dict) -> str:
    facts = memory.recall(
        str(args.get("query", "")), int(args.get("k", 5)), scope=_scope(args)
    )
    return "\n\n".join(format_fact(f) for f in facts) or "nothing remembered about that"


def _remember(memory: Memory, args: dict) -> str:
    try:
        fact = memory.remember(
            str(args.get("type", "")),
            str(args.get("name", "")),
            str(args.get("description", "")),
            str(args.get("body", "")),
            "mcp",
            _scope(args),
        )
    except (SensitiveText, ValidationError, ScopeError) as err:
        raise ToolError(str(err)) from None
    return f"saved [{fact.id}] {fact.name}" + (
        " (work scope)" if fact.scope == WORK else ""
    )


def _episodes(memory: Memory, args: dict) -> str:
    n = max(1, min(int(args.get("n", 10)), 50))
    query = str(args.get("query", "")).strip()
    scope = _scope(args)
    found = (
        memory.search_episodes(query, args.get("since"), n, scope=scope)
        if query
        else memory.recent(n, scope=scope)
    )
    return (
        "\n".join(f"{e.ts} {e.origin}: {e.said} => {e.reply}" for e in found)
        or "no episodes"
    )


HANDLERS = {
    "memory_profile": lambda memory, args: memory.profile(scope=_scope(args)),
    "memory_recall": _recall,
    "memory_remember": _remember,
    "memory_episodes": _episodes,
}


class McpServer:
    def __init__(self, memory: Memory, env: dict | None = None):
        self.memory = memory
        env = os.environ if env is None else env
        self.writes = env.get(WRITE_FLAG) == "1"
        self.tools = [t for t in TOOLS if self.writes or t["name"] not in WRITE_TOOLS]

    def handle(self, message: object) -> dict | None:
        """The reply to one JSON-RPC message, or None for a notification."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
        if "id" not in message:
            return None
        method, ident = message.get("method"), message["id"]
        params = message.get("params") or {}
        if not isinstance(method, str) or not isinstance(params, dict):
            return _error(ident, INVALID_REQUEST, "bad method or params")
        if method == "tools/call":
            return self._call(ident, params)
        result = _simple(method, params, self.tools)
        if result is None:
            return _error(ident, NO_METHOD, f"unknown method {method}")
        return _result(ident, result)

    def _call(self, ident, params: dict) -> dict:
        name = str(params.get("name"))
        handler = HANDLERS.get(name)
        args = params.get("arguments") or {}
        if handler is None or not isinstance(args, dict):
            return _error(ident, INVALID_PARAMS, "unknown tool or bad arguments")
        try:
            if name in WRITE_TOOLS and not self.writes:
                raise ToolError(
                    f"{name} is off: start the server with {WRITE_FLAG}=1 to allow writes"
                )
            text, failed = handler(self.memory, args), False
        except ToolError as err:
            text, failed = str(err), True
        except (TypeError, ValueError) as err:
            text, failed = f"bad arguments: {err}", True
        except sqlite3.Error as err:
            text, failed = f"database error: {err}", True
        return _result(
            ident, {"content": [{"type": "text", "text": text}], "isError": failed}
        )

    def serve(self, source: IO[str], sink: IO[str]) -> None:
        """Read one message per line until end of input."""
        for line in source:
            if not line.strip():
                continue
            try:
                reply = self.handle(json.loads(line))
            except ValueError:
                reply = _error(None, PARSE_ERROR, "parse error")
            if reply is not None:
                sink.write(json.dumps(reply) + "\n")
                sink.flush()


def _simple(method: str, params: dict, tools: list[dict]) -> dict | None:
    """The result of a method that needs no tool, or None when the method is unknown."""
    if method == "initialize":
        wanted = params.get("protocolVersion")
        return {
            "protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tools}
    return None


def _result(ident, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def _error(ident, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}
