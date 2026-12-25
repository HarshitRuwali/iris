"""Iris's own agent loop: ask the model, run the tools it calls, repeat until it answers.

It has the shape of the Claude Agent SDK's client (`ClaudeSDKClient`, its options, messages
and permission results), so `engine.Engine` drives either one and the runs API, sessions,
approvals, stop handling and the policy are the same code whichever runs. Every tool call
passes the engine's PreToolUse hook and `can_use_tool` before it runs; there is no other way
to a tool.

A session is a JSON file (mode 0600) that is only ever added to. It keeps the system prompt
and tool list it began with, because Claude checks that a conversation's beginning has not
changed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from . import localtools, models

_log = logging.getLogger("iris_claude_runs.native")

SESSION_KEEP_S = 7 * 86400
SESSION_ID = re.compile(r"iris-[0-9a-f]{32}")
INTERRUPTED = "Interrupted before it finished; part of it may have been done. Check."
ACTED = frozenset(
    {localtools.PLAN_TOOL, "a2a_call", "a2a_ask_all"}
)  # not to be done twice
CARRIED_CALL = 1500
GO_ON = (
    "Go on with the last request; what you had found so far has to be looked up again."
)
SAME_MAX = 3  # an identical call with an identical result, this often in a row
QUICK_S = 2.0  # one that took longer was waiting for something, which is not a loop
FULL_TOKENS = 100_000  # a conversation longer than this goes on from its text alone
CARRIED_CHARS = 24_000
CARRIED = (
    "This conversation goes on from an earlier one that grew too long. What was said, oldest "
    "first (tool output left out; look again rather than guess):\n\n"
)


# ---- the SDK's shapes (the engine tells messages apart by class name) -----------------------


@dataclass
class TextBlock:
    text: str


@dataclass
class ToolUseBlock:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ToolResultBlock:
    tool_use_id: str
    content: str
    is_error: bool = False


@dataclass
class AssistantMessage:
    content: list[Any]
    parent_tool_use_id: str | None = None


@dataclass
class UserMessage:
    content: list[Any]
    parent_tool_use_id: str | None = None


@dataclass
class StreamEvent:
    event: dict[str, Any]
    parent_tool_use_id: str | None = None


@dataclass
class ResultMessage:
    session_id: str
    subtype: str = "success"
    is_error: bool = False
    result: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    api_error_status: int | None = None


@dataclass
class HookMatcher:
    hooks: list[Any]
    timeout: float | None = None
    on_failure: str | None = None


@dataclass
class PermissionResultAllow:
    behavior: str = "allow"


@dataclass
class PermissionResultDeny:
    message: str = ""
    behavior: str = "deny"


class ClaudeAgentOptions:
    """The options the engine sets; every keyword is an attribute."""

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


# ---- sessions -------------------------------------------------------------------------------


class SessionFiles:
    """The conversations, one private file each."""

    def __init__(self, folder: pathlib.Path) -> None:
        self.folder = folder

    def load(self, session_id: str | None) -> dict[str, Any] | None:
        """A stored session, or None when there is none (or it cannot be read)."""
        if not session_id or not SESSION_ID.fullmatch(session_id):
            return None
        try:
            doc = json.loads((self.folder / f"{session_id}.json").read_text("utf-8"))
        except (OSError, ValueError):
            return None
        return doc if isinstance(doc, dict) and doc.get("messages") else None

    def save(self, doc: dict[str, Any]) -> None:
        """Write a session, replacing its file in one step."""
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.folder / f"{doc['id']}.json"
        tmp = path.with_suffix(".tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(tmp, flags, 0o600)  # nosafe: SAFE401
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle)
        tmp.replace(path)

    def purge(self) -> int:
        """Forget sessions unused for a week; returns how many."""
        cutoff = time.time() - SESSION_KEEP_S
        stale = [p for p in self.folder.glob("iris-*.json") if _mtime(p) < cutoff]
        for path in stale:
            path.unlink(missing_ok=True)
        return len(stale)


def _mtime(path: pathlib.Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return time.time()


def unanswered(messages: list[dict[str, Any]]) -> list[str]:
    """The ids of tool calls in the last message that have no result."""
    if not messages or messages[-1]["role"] != "assistant":
        return []
    return [b["id"] for b in messages[-1]["content"] if b.get("type") == "tool_use"]


def results_message(results: list[ToolResultBlock]) -> dict[str, Any]:
    """The user message that carries the results of one assistant message's calls."""
    return {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": r.tool_use_id,
                "content": r.content or "(no output)",
                **({"is_error": True} if r.is_error else {}),
            }
            for r in results
        ],
    }


# ---- the client -----------------------------------------------------------------------------


class NativeClient:
    """One conversation turn at a time: `query`, then `receive_response` to its end."""

    def __init__(self, sdk: NativeSDK, options: Any) -> None:
        self.sdk = sdk
        self.options = options
        self.model: str = options.model
        self.stop = asyncio.Event()
        self.handle = models.StopHandle()
        self.usage: dict[str, int] = {}
        self.doc: dict[str, Any] = {}
        self.seen: dict[str, tuple[str, int]] = {}  # call -> (last result, times)
        self.shrunk = False

    async def connect(self, prompt: Any = None) -> None:
        """Open the session: the stored one to continue, else a new one."""
        stored = self.sdk.sessions.load(self.options.resume)
        self.doc = stored or {
            "id": f"iris-{uuid.uuid4().hex}",
            "system": self.options.system_prompt,
            "tools": await self.sdk.tools.definitions(),
            "messages": [],
        }

    async def disconnect(self) -> None:
        """Nothing outlives a turn; a call still being read is ended."""
        self.handle.stop()

    async def set_model(self, model: str | None = None) -> None:
        """The model of the next call."""
        self.model = model or self.model

    async def interrupt(self) -> None:
        """Stop the turn: the model call ends and running tools are killed."""
        self.stop.set()
        self.handle.stop()

    async def query(self, prompt: str) -> None:
        """Add the user's message. Tool calls an earlier interruption left open are
        answered first, as every call needs a result."""
        messages = self.doc["messages"]
        open_calls = [
            ToolResultBlock(i, INTERRUPTED, True) for i in unanswered(messages)
        ]
        if open_calls:
            messages.append(results_message(open_calls))
        if self.doc.get("tokens", 0) > FULL_TOKENS:
            await self._start_over()
            messages = self.doc["messages"]
        messages.append({"role": "user", "content": prompt})
        self.sdk.sessions.save(self.doc)

    async def _start_over(self) -> None:
        """Go on in a new session that opens with what was said so far. Claude does not
        accept a conversation whose beginning was edited, so the old one is left as it is."""
        said = carried_text(self.doc["messages"])
        self.doc = {
            "id": f"iris-{uuid.uuid4().hex}",
            "system": self.options.system_prompt,
            "tools": await self.sdk.tools.definitions(),
            "messages": [
                {"role": "user", "content": CARRIED + said},
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Understood."}],
                },
            ],
        }

    async def receive_response(self) -> AsyncIterator[Any]:
        """The turn as SDK messages, ending with one ResultMessage."""
        text = ""
        for _ in range(self.options.max_turns):
            yield StreamEvent({"type": "message_start"})
            pending: asyncio.Queue[Any] = asyncio.Queue()
            call = asyncio.create_task(self._model(pending))
            while (delta := await pending.get()) is not None:
                kind = {"type": "text_delta", "text": delta}
                yield StreamEvent({"type": "content_block_delta", "delta": kind})
            try:
                reply = await call
            except models.Stopped:
                yield self._failed("interrupted", "stopped")
                return
            except models.ModelError as exc:
                asked = self.doc["messages"][-1]
                if exc.too_long and not self.shrunk:
                    self.shrunk = True
                    if isinstance(asked["content"], str):
                        self.doc["messages"].pop()
                    await self._start_over()
                    if isinstance(asked["content"], str):
                        self.doc["messages"].append(asked)
                    else:
                        self.doc["messages"].append({"role": "user", "content": GO_ON})
                    self.sdk.sessions.save(self.doc)
                    continue
                yield self._failed("model_error", str(exc), exc.status)
                return
            text = self._keep(reply)
            uses = _tool_uses(reply)
            yield AssistantMessage([*([TextBlock(text)] if text else []), *uses])
            if reply.stop_reason != "tool_use":
                yield self._ended(reply, text, uses)
                return
            results = await self._run_tools(uses)
            self.doc["messages"].append(results_message(results))
            self.sdk.sessions.save(self.doc)
            yield UserMessage(results)
            if self.stop.is_set():
                yield self._failed("interrupted", "stopped")
                return
        yield self._failed("max_turns", f"stopped after {self.options.max_turns} steps")

    # ---- the model ----------------------------------------------------------------------

    async def _model(self, pending: asyncio.Queue[Any]) -> models.Reply:
        """One model call on a thread; its text goes to `pending`, then a None."""
        loop = asyncio.get_running_loop()
        call = models.Call(
            self.model,
            self.doc["system"],
            self.doc["tools"],
            self.doc["messages"],
            self.options.effort,
        )

        def tell(text: str) -> None:
            loop.call_soon_threadsafe(pending.put_nowait, text)

        try:
            return await asyncio.to_thread(
                self.sdk.models.reply, call, tell, self.handle
            )
        finally:
            loop.call_soon(pending.put_nowait, None)

    def _keep(self, reply: models.Reply) -> str:
        """Add the reply to the session exactly as it came; returns its text."""
        reply.blocks = after_fallback(reply.blocks)
        used = reply.usage
        self.doc["tokens"] = sum(
            used.get(k, 0)
            for k in (
                "input_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
                "output_tokens",
            )
        )
        for key, value in used.items():
            self.usage[key] = self.usage.get(key, 0) + value
        if reply.blocks:
            self.doc["messages"].append({"role": "assistant", "content": reply.blocks})
            self.sdk.sessions.save(self.doc)
        parts = [b["text"] for b in reply.blocks if b.get("type") == "text"]
        return "".join(parts).strip()

    def _ended(
        self, reply: models.Reply, text: str, uses: list[ToolUseBlock]
    ) -> ResultMessage:
        """The result of a reply that calls no tool (or whose calls must not be run)."""
        if reply.stop_reason == "refusal":
            return self._failed("refusal", "the model declined this request")
        if reply.stop_reason == "max_tokens" and (uses or not text):
            return self._failed("max_tokens", "the reply was longer than allowed")
        if not text:
            return self._failed("empty", "the model gave no answer")
        return ResultMessage(self.doc["id"], result=text, usage=self.usage)

    def _failed(self, subtype: str, why: str, status: int = 0) -> ResultMessage:
        return ResultMessage(
            self.doc["id"],
            subtype=subtype,
            is_error=True,
            usage=self.usage,
            errors=[why],
            api_error_status=status or None,
        )

    # ---- the tools ----------------------------------------------------------------------

    async def _run_tools(self, uses: list[ToolUseBlock]) -> list[ToolResultBlock]:
        """Run one message's calls side by side; a stop ends those still running. There is
        one result for every call, in order."""
        notes: list[list[str]] = [[] for _ in uses]
        tasks = [
            asyncio.create_task(self._tool(use, note))
            for use, note in zip(uses, notes, strict=True)
        ]
        stopper = asyncio.create_task(self.stop.wait())
        every = asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.wait({every, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopper.cancel()
            for task in tasks:
                task.cancel()
        done = await asyncio.gather(*tasks, return_exceptions=True)
        return [
            d
            if isinstance(d, ToolResultBlock)
            else ToolResultBlock(use.id, "\n\n".join([*note, INTERRUPTED]), True)
            for use, d, note in zip(uses, done, notes, strict=True)
        ]

    async def _tool(self, use: ToolUseBlock, notes: list[str]) -> ToolResultBlock:
        """One call: check its arguments, ask permission, run it."""
        problem = localtools.bad_input(self.doc["tools"], use.name, use.input)
        if problem:
            return ToolResultBlock(use.id, problem, True)
        key = json.dumps([use.name, use.input], sort_keys=True)
        last, times = self.seen.get(key, ("", 0))
        if times >= SAME_MAX:
            why = f"This exact call gave the same result {times} times. Do something else."
            return ToolResultBlock(use.id, why, True)
        refusal = await self._refusal(use)
        if refusal is not None:
            return ToolResultBlock(use.id, refusal, True)
        began = time.monotonic()
        try:
            where = localtools.Where(
                self.options.cwd, self.doc["id"], self.sdk.wrap, notes
            )
            text, failed = await self.sdk.tools.run(use.name, use.input, where)
        except Exception as exc:  # noqa: BLE001  # the model is told, the turn goes on
            _log.warning("tool %s failed: %s", use.name, type(exc).__name__)
            return ToolResultBlock(use.id, f"The tool failed: {exc}"[:500], True)
        for matcher in self.options.hooks.get("PostToolUse", []):
            data = {"tool_name": use.name, "tool_response": text}
            await matcher.hooks[0](data, use.id, {})
        quick = time.monotonic() - began < QUICK_S
        again = times + 1 if text == last else 1
        self.seen = {key: (text, again)} if quick else {}
        return ToolResultBlock(use.id, text, failed)

    async def _refusal(self, use: ToolUseBlock) -> str | None:
        """Why the call may not run, None when it may. An error in a check is a refusal."""
        data = {"tool_name": use.name, "tool_input": use.input}
        try:
            for matcher in self.options.hooks["PreToolUse"]:
                out = await matcher.hooks[0](data, use.id, {})
                verdict = (out or {}).get("hookSpecificOutput", {})
                if verdict.get("permissionDecision") == "deny":
                    return str(verdict.get("permissionDecisionReason") or "Refused.")
                if verdict.get("permissionDecision") == "allow":
                    return None
            result = await self.options.can_use_tool(use.name, use.input, {})
        except Exception as exc:  # noqa: BLE001  # fail closed
            _log.warning("permission check failed: %s", type(exc).__name__)
            return "The permission check failed, so this was not run."
        return None if result.behavior == "allow" else result.message


def after_fallback(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A reply that another model finished after the first declined: the first one's thinking
    and tool calls are dropped (they must be neither run nor sent back)."""
    marks = [i for i, b in enumerate(blocks) if b.get("type") == "fallback"]
    last = marks[-1] if marks else 0
    return [
        b
        for i, b in enumerate(blocks)
        if i >= last or b.get("type") in ("text", "fallback")
    ]


def carried_text(messages: list[dict[str, Any]]) -> str:
    """What was said in a conversation, and what was already done in it (plans that ran, jobs
    given to other agents); without other tool calls. The end of it when it is long."""
    lines: list[str] = []
    acted: set[str] = set()
    for message in messages:
        content = message["content"]
        if isinstance(content, list):
            texts = [b.get("text", "") for b in content if b.get("type") == "text"]
            for block in content:
                if block.get("type") == "tool_use" and block["name"] in ACTED:
                    acted.add(block["id"])
                    given = json.dumps(block["input"])[:CARRIED_CALL]
                    texts.append(f"\n[called {block['name']}: {given}]")
                elif block.get("tool_use_id") in acted:
                    result = str(block.get("content"))[-CARRIED_CALL:]
                    texts.append(f"\n[its result: {result}]")
            content = "".join(texts)
        if content.strip():
            lines.append(f"{message['role']}: {content.strip()}")
    return "\n\n".join(lines)[-CARRIED_CHARS:]


def _tool_uses(reply: models.Reply) -> list[ToolUseBlock]:
    return [
        ToolUseBlock(b["id"], b["name"], b["input"])
        for b in reply.blocks
        if b.get("type") == "tool_use"
    ]


class NativeSDK:
    """What `engine.Engine` takes as its SDK: the client and the classes it is used with."""

    ClaudeAgentOptions = ClaudeAgentOptions
    HookMatcher = HookMatcher
    PermissionResultAllow = PermissionResultAllow
    PermissionResultDeny = PermissionResultDeny

    def __init__(
        self,
        model_client: models.Models,
        tools: localtools.Toolbox,
        sessions: SessionFiles,
        wrap: tuple[str, ...] = (),
    ) -> None:
        """`wrap` is put before every command: the sandbox (localtools.sandbox)."""
        self.models = model_client
        self.tools = tools
        self.sessions = sessions
        self.wrap = wrap

    async def close(self) -> None:
        """End what outlives a turn."""
        if self.tools.mcp is not None:
            await self.tools.mcp.close()

    def ClaudeSDKClient(self, options: Any) -> NativeClient:  # the SDK's name
        """A client for one turn."""
        return NativeClient(self, options)
