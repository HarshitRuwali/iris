"""A fake of the Claude Agent SDK for the tests: no subprocess, no network, no model.

It has the names and attributes iris_claude_runs uses (`ClaudeSDKClient`,
`ClaudeAgentOptions`, `HookMatcher`, the permission results and the message and block
classes) and imitates the one thing the real client does that matters here: for a tool call
it runs the PreToolUse hook, then (when the hook leaves the decision open) `can_use_tool`,
and only then "executes" the tool, which the tests read back from `STATE.executed`.

A test sets `STATE.script` to an async generator function `script(client, prompt)` that
yields SDK messages; `client.call_tool` does the permission flow for a tool call.
"""

from __future__ import annotations

import asyncio
import types
from dataclasses import dataclass, field
from typing import Any

STATE = types.SimpleNamespace(clients=[], executed=[], script=None, counter=0)


def reset() -> None:
    STATE.clients.clear()
    STATE.executed.clear()
    STATE.script = default_script
    STATE.counter = 0


@dataclass
class TextBlock:
    text: str


@dataclass
class ToolUseBlock:
    id: str
    name: str
    input: dict


@dataclass
class ToolResultBlock:
    tool_use_id: str
    content: Any = None
    is_error: bool | None = None


@dataclass
class AssistantMessage:
    content: list
    model: str = "fake"
    parent_tool_use_id: str | None = None


@dataclass
class UserMessage:
    content: Any
    parent_tool_use_id: str | None = None


@dataclass
class StreamEvent:
    event: dict
    uuid: str = "u"
    session_id: str = "s"
    parent_tool_use_id: str | None = None


@dataclass
class ResultMessage:
    subtype: str = "success"
    is_error: bool = False
    session_id: str = ""
    result: str | None = None
    usage: dict | None = None
    errors: list | None = None
    api_error_status: int | None = None
    terminal_reason: str | None = None
    duration_ms: int = 1
    duration_api_ms: int = 1
    num_turns: int = 1


@dataclass
class HookMatcher:
    matcher: str | None = None
    hooks: list = field(default_factory=list)
    timeout: float | None = None
    on_failure: str | None = None


@dataclass
class PermissionResultAllow:
    behavior: str = "allow"
    updated_input: dict | None = None


@dataclass
class PermissionResultDeny:
    behavior: str = "deny"
    message: str = ""
    interrupt: bool = False


class ClaudeAgentOptions:
    """Keeps every keyword it is given as an attribute."""

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


def text_delta(text: str) -> StreamEvent:
    return StreamEvent(
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}
    )


def message_start() -> StreamEvent:
    return StreamEvent({"type": "message_start"})


class ClaudeSDKClient:
    """One fake Claude Code subprocess."""

    def __init__(self, options: ClaudeAgentOptions) -> None:
        self.options = options
        STATE.counter += 1
        self.number = STATE.counter
        self.session_id = options.resume or f"claude-session-{self.number}"
        self.connected = False
        self.disconnected = False
        self.prompt: str | None = None
        self.model: str | None = None
        self.interrupted = asyncio.Event()
        STATE.clients.append(self)

    async def connect(self, prompt: Any = None) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def set_model(self, model: str | None = None) -> None:
        self.model = model

    async def query(self, prompt: Any, session_id: str = "default") -> None:
        self.prompt = prompt

    async def interrupt(self) -> None:
        self.interrupted.set()

    async def receive_response(self):
        async for message in STATE.script(self, self.prompt):
            yield message

    async def call_tool(self, name: str, tool_input: dict) -> tuple[bool, str]:
        """The permission flow of one tool call; (executed, text the model gets back)."""
        pre = self.options.hooks["PreToolUse"][0].hooks[0]
        out = await pre({"tool_name": name, "tool_input": tool_input}, "t1", {})
        verdict = (out or {}).get("hookSpecificOutput", {})
        if verdict.get("permissionDecision") == "deny":
            return False, verdict.get("permissionDecisionReason", "")
        if verdict.get("permissionDecision") != "allow":
            result = await self.options.can_use_tool(name, tool_input, {})
            if result.behavior == "deny":
                return False, result.message
        STATE.executed.append((name, tool_input))
        post = self.options.hooks["PostToolUse"][0].hooks[0]
        await post(
            {"tool_name": name, "tool_input": tool_input, "tool_response": "ok"},
            "t1",
            {},
        )
        return True, "ok"

    def result(self, text: str, **kw: Any) -> ResultMessage:
        return ResultMessage(
            session_id=self.session_id,
            result=text,
            usage={"input_tokens": 10, "output_tokens": 5},
            **kw,
        )


async def default_script(client: ClaudeSDKClient, prompt: str):
    """A plain answer, streamed in two pieces."""
    yield message_start()
    yield text_delta("Hello ")
    yield text_delta("there.")
    yield AssistantMessage([TextBlock("Hello there.")])
    yield client.result("Hello there.")


STATE.script = default_script
