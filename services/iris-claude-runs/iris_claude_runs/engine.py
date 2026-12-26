"""The engine: runs a request on the Claude Agent SDK and publishes Hermes-shaped events.

One asyncio loop runs on its own thread; the HTTP threads hand work to it with
`Engine.submit`, `Engine.stop` and `Engine.resolve_approval`. A run uses one SDK client (one
Claude Code subprocess). Clients for new sessions are kept connected and idle in a small
pool, so a fresh request does not pay the subprocess start; a request that continues a
known session starts a client with `resume`. The client is closed when its run ends and the
pool is refilled.

The SDK module is passed in (`sdk`), and messages are recognised by class name, so the tests
drive the same code with a fake SDK.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from . import config, policy, store, wire

_log = logging.getLogger("iris_claude_runs.engine")

BUILTIN_TOOLS = [
    "Bash",
    "Read",
    "Write",
    "Edit",
    "Glob",
    "Grep",
    "WebFetch",
    "WebSearch",
    "Skill",
    "Agent",
]
STOP_GRACE_S = 8  # after an interrupt, a run that has not ended is cancelled
MAX_TURNS = 100
MODEL_THREADS = 64  # calls that wait on something: models, pages, other agents
# Effort words a run may ask for (model_options.reasoning.effort); "none" and "minimal"
# mean the lowest level Claude has.
EFFORT_MAP = {
    "none": "low",
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}


@dataclass
class RunRequest:
    """What POST /v1/runs asked for, after validation."""

    text: str
    instructions: str = ""
    history: list[dict[str, str]] = field(default_factory=list)
    model: str | None = None
    effort: str | None = None


def compose_prompt(req: RunRequest) -> str:
    """The user message: instructions and recent conversation (when there are any) around
    the words to answer. It goes to Claude verbatim (no @file or slash-command expansion)."""
    parts = []
    if req.instructions.strip():
        parts.append(f"<instructions>\n{req.instructions.strip()}\n</instructions>")
    if req.history:
        lines = "\n".join(f"{m['role']}: {m['content']}" for m in req.history)
        parts.append(f"<conversation_history>\n{lines}\n</conversation_history>")
    parts.append(f"<request>\n{req.text}\n</request>" if len(parts) else req.text)
    return "\n\n".join(parts)


def usage_doc(result: Any) -> dict[str, int]:
    """The `usage` field of a terminal event, in Hermes's key names."""
    raw = getattr(result, "usage", None) or {}

    def count(*keys: str) -> int:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        return 0

    inputs, outputs = count("input_tokens"), count("output_tokens")
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs,
        "cache_read_tokens": count("cache_read_input_tokens"),
        "cache_write_tokens": count("cache_creation_input_tokens"),
    }


PEER_TOOLS = frozenset({"a2a_call", "a2a_ask_all"})


def asks_back(session: str, tool: str, tool_input: dict[str, Any]) -> bool:
    """Whether a task another agent sent is about to be handed back to that agent (or to
    everyone), which is how two agents end up talking in circles."""
    if not session.startswith("a2a:"):
        return False
    sender = session.split(":", 2)[1]
    named = str(tool_input.get("agent") or "").strip().lower()
    return tool == "a2a_ask_all" or named == sender


class Slot:
    """One SDK client and, while a run uses it, that run. The hook and permission callbacks
    live here so a pooled client can be handed to any run."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.client: Any = None
        self.run: store.Run | None = None
        self.started: dict[str, tuple[str, float]] = {}  # tool_use_id -> (name, start)

    # ---- permission layers -------------------------------------------------------------

    async def pre_tool(
        self, data: dict[str, Any], tool_use_id: str | None, _ctx: Any
    ) -> dict[str, Any]:
        """PreToolUse hook: work marking, then the policy. Returns the hook output."""
        name, tool_input = data.get("tool_name", ""), data.get("tool_input") or {}
        self.engine.mark_work(self.run, name, tool_input)
        verdict = await self.verdict(name, tool_input)
        if verdict is None:
            return {}
        decision, reason = verdict
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        }

    async def post_tool(
        self, data: dict[str, Any], _tool_use_id: str | None, _ctx: Any
    ) -> dict[str, Any]:
        """PostToolUse hook: lets the work-mark plugin learn the work environments."""
        self.engine.learn_environments(
            data.get("tool_name", ""), data.get("tool_response")
        )
        return {}

    async def can_use_tool(
        self, name: str, tool_input: dict[str, Any], _ctx: Any
    ) -> Any:
        """The second layer: reached for a call nothing allowed outright. The policy is
        asked again; any error is a refusal."""
        sdk = self.engine.sdk
        try:
            verdict = await self.verdict(name, tool_input)
        except Exception as exc:  # noqa: BLE001  # fail closed
            _log.warning("permission check failed: %s", type(exc).__name__)
            return sdk.PermissionResultDeny(message="The permission check failed.")
        if verdict is None or verdict[0] == "allow":
            return sdk.PermissionResultAllow()
        return sdk.PermissionResultDeny(message=verdict[1])

    async def verdict(
        self, name: str, tool_input: dict[str, Any]
    ) -> tuple[str, str] | None:
        """("allow"|"deny", reason) when the policy has an opinion, None to leave the call
        to the normal flow. An approval decision waits for the answer here."""
        session = self.run.doc["session_id"] if self.run is not None else ""
        if name in PEER_TOOLS and asks_back(session, name, tool_input):
            return "deny", "That agent sent this task. Answer it in your reply."
        decision = self.engine.policy.decide(name, tool_input)
        if decision.kind == "deny":
            return "deny", decision.message
        if decision.kind != "approve":
            return None
        if self.run is not None and decision.rule_key in self.run.refused:
            return "deny", "The owner already said no to this. Do not ask again."
        choice = await self.engine.ask_approval(self.run, decision)
        if choice == "once":
            return "allow", "approved"
        if self.run is not None:
            self.run.refused.add(decision.rule_key)
        return "deny", "It was not approved. Do not retry or rephrase it."


class Engine:
    """Owns the loop thread, the client pool and the per-run work."""

    def __init__(
        self,
        settings: config.Settings,
        sdk: Any,
        runs: store.RunStore,
        sessions: store.SessionMap,
        pol: policy.Policy,
        work_mark: Any,
        launch: dict[str, Any],
    ) -> None:
        """`launch` holds what every client is started with: system_prompt, mcp_servers,
        skills, cwd and env (see server.build_launch)."""
        self.settings = settings
        self.sdk = sdk
        self.runs = runs
        self.sessions = sessions
        self.policy = pol
        self.work_mark = work_mark
        self.launch = launch
        self.loop = asyncio.new_event_loop()
        workers = ThreadPoolExecutor(MODEL_THREADS)  # nosafe: SAFE401
        self.loop.set_default_executor(workers)
        self.thread = threading.Thread(
            target=self.loop.run_forever, name="engine", daemon=True
        )
        self.spares: list[Slot] = []
        self.tasks: dict[str, asyncio.Task] = {}
        self.slots: dict[str, Slot] = {}
        self.approvals: dict[str, tuple[str, asyncio.Future]] = {}
        self.session_locks: dict[str, asyncio.Lock] = {}
        self.waiting_for: list[str] = []  # the session of every run not yet ended
        self.question_locks: dict[
            str, asyncio.Lock
        ] = {}  # run -> one question at a time
        self.closing = False

    # ---- called from other threads ----------------------------------------------------

    def start(self) -> None:
        """Start the loop thread and warm the pool."""
        self.thread.start()
        self._call(self._refill())

    def _call(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def submit(self, run: store.Run, req: RunRequest) -> None:
        """Start a run on the loop (returns at once)."""
        self._call(self._execute(run, req))

    def stop(self, run: store.Run) -> None:
        """Interrupt a run: the pending approval is denied, the client interrupted, and a
        run that does not end within STOP_GRACE_S is cancelled."""
        run.stop_requested = True
        run.set_status("stopping", last_event="run.stopping")
        self._call(self._interrupt(run))

    def resolve_approval(self, run_id: str, choice: str, request_id: str | None) -> int:
        """Answer the run's pending approval; 1 when there was one (and `request_id`, when
        given, matched), else 0."""
        pending = self.approvals.get(run_id)
        if pending is None or (request_id and request_id != pending[0]):
            return 0
        run = self.runs.get(run_id)
        shown = run.snapshot().get("approval") if run is not None else None
        plan = str((shown or {}).get("pattern_key", "")).startswith("plan:")
        if plan and choice != "deny" and not request_id:  # a yes must name its plan
            return 0
        self.loop.call_soon_threadsafe(self._set_choice, pending[1], choice)
        return 1

    def shutdown(self) -> None:
        """Close the pool and stop the loop."""
        self.closing = True
        try:
            self._call(self._close_all()).result(timeout=15)
        except Exception as exc:  # noqa: BLE001  # shutting down anyway
            _log.warning("shutdown: %s", type(exc).__name__)
        self.loop.call_soon_threadsafe(self.loop.stop)

    # ---- work marking (the plugin is optional) -----------------------------------------

    def mark_work(self, run: store.Run | None, tool: str, tool_input: Any) -> None:
        """Mark the run's relay session as work when the call is a work call (the work-mark
        plugin decides). Observes only; never raises."""
        if run is None or self.work_mark is None:
            return
        try:
            shell = tool in policy.SHELL_TOOLS or tool == policy.PLAN_TOOL
            calls = [tool_input]
            if tool == policy.PLAN_TOOL:
                calls = [{"command": c} for c in policy.plan_commands(tool_input)]
            plugin_tool = policy.PLUGIN_TOOL if shell else tool
            found = (self.work_mark.is_work_call(plugin_tool, c) for c in calls)
            why = next((w for w in found if w), "")
            if why:
                self.work_mark.mark(run.doc["session_id"], why)
                run.work_marked = True
        except Exception as exc:  # noqa: BLE001
            _log.warning("work-mark: %s", type(exc).__name__)

    def learn_environments(self, tool: str, result: Any) -> None:
        """Let the plugin keep the ids of work environments from a t3_environment_links
        result. Never raises."""
        if self.work_mark is None or not tool.endswith("t3_environment_links"):
            return
        try:
            self.work_mark.learn_environments(result)
        except Exception as exc:  # noqa: BLE001
            _log.warning("work-mark: %s", type(exc).__name__)

    # ---- the loop side -----------------------------------------------------------------

    @staticmethod
    def _set_choice(future: asyncio.Future, choice: str) -> None:
        if not future.done():
            future.set_result(choice)

    async def ask_approval(
        self, run: store.Run | None, decision: policy.Decision
    ) -> str:
        """Publish an approval.request, park the run, and wait for the answer; the timeout
        is a "deny". Returns "once" or "deny"."""
        if run is None:
            return "deny"
        if run.run_id not in self.question_locks:
            self.question_locks[run.run_id] = asyncio.Lock()  # nosafe: SAFE401
        async with self.question_locks[run.run_id]:
            return "deny" if run.stop_requested else await self._ask(run, decision)

    async def _ask(self, run: store.Run, decision: policy.Decision) -> str:
        """One question, with no other of its run waiting."""
        request_id = uuid.uuid4().hex
        future: asyncio.Future = self.loop.create_future()
        self.approvals[run.run_id] = (request_id, future)
        payload = {
            "command": decision.command,
            "description": decision.message,
            "pattern_key": decision.rule_key,
            "pattern_keys": [decision.rule_key],
            "allow_permanent": False,
            "allow_session": False,
            "choices": list(wire.APPROVAL_CHOICES),
            "request_id": request_id,
            "expires_at": time.time() + self.settings.approval_timeout_s,
        }
        event = run.emit("approval.request", **payload)
        run.set_status("waiting_for_approval", approval=event)
        try:
            choice = await asyncio.wait_for(future, self.settings.approval_timeout_s)
        except asyncio.TimeoutError:
            choice = "deny"
        finally:
            self.approvals.pop(run.run_id, None)
        run.set_status("stopping" if run.stop_requested else "running")
        run.emit("approval.responded", choice=choice, request_id=request_id, resolved=1)
        return choice

    def options(self, slot: Slot, resume: str | None, effort: str) -> Any:
        """The SDK options of one client, its callbacks being the slot's."""
        sdk = self.sdk
        wait = self.settings.approval_timeout_s + 30
        hooks = {
            "PreToolUse": [
                sdk.HookMatcher(hooks=[slot.pre_tool], timeout=wait, on_failure="block")
            ],
            "PostToolUse": [sdk.HookMatcher(hooks=[slot.post_tool])],
        }
        return sdk.ClaudeAgentOptions(
            **self.launch,
            tools=BUILTIN_TOOLS,
            permission_mode="default",
            can_use_tool=slot.can_use_tool,
            hooks=hooks,
            include_partial_messages=True,
            verbatim_prompts=True,
            strict_mcp_config=True,
            setting_sources=["project"],
            model=self.settings.model,
            effort=effort,
            max_turns=MAX_TURNS,
            resume=resume,
        )

    async def connect(
        self, resume: str | None = None, effort: str | None = None
    ) -> Slot:
        """A connected client in a new Slot (its callbacks wired in)."""
        slot = Slot(self)
        slot.client = self.sdk.ClaudeSDKClient(
            self.options(slot, resume, effort or self.settings.effort)
        )
        await slot.client.connect()  # nosafe: SAFE401
        return slot

    async def _refill(self) -> None:
        """Bring the pool up to the configured number of idle clients."""
        while not self.closing and len(self.spares) < self.settings.warm_clients:
            try:
                self.spares.append(await self.connect())  # nosafe: SAFE401
            except Exception as exc:  # noqa: BLE001  # the next request starts its own
                _log.warning("warm client not started: %s", type(exc).__name__)
                return

    async def acquire(self, resume: str | None, effort: str | None, warm: bool) -> Slot:
        """A client for a run: an idle pooled one for a new session when `warm`, else a
        newly started one."""
        if (
            warm
            and resume is None
            and effort in (None, self.settings.effort)
            and self.spares
        ):
            slot = self.spares.pop(0)
            self.loop.create_task(self._refill())
            return slot
        return await self.connect(resume, effort)  # nosafe: SAFE401

    @staticmethod
    async def release(slot: Slot) -> None:
        """Close a client; an error is only logged."""
        try:
            await slot.client.disconnect()
        except Exception as exc:  # noqa: BLE001
            _log.debug("disconnect: %s", type(exc).__name__)

    async def _close_all(self) -> None:
        for task in list(self.tasks.values()):  # a running command must not outlive us
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        for slot in [*self.spares, *self.slots.values()]:
            await self.release(slot)
        self.spares.clear()
        close = getattr(self.sdk, "close", None)  # the native engine's servers
        if close is not None:
            await close()

    async def _interrupt(self, run: store.Run) -> None:
        pending = self.approvals.get(run.run_id)
        if pending is not None:
            self._set_choice(pending[1], "deny")
        slot = self.slots.get(run.run_id)
        task = self.tasks.get(run.run_id)
        if (
            slot is None and task is not None
        ):  # still queued or starting: nothing to interrupt
            task.cancel()
            return
        if slot is not None:
            try:
                await slot.client.interrupt()
            except Exception as exc:  # noqa: BLE001
                _log.debug("interrupt: %s", type(exc).__name__)
        if task is not None:
            await asyncio.wait({task}, timeout=STOP_GRACE_S)
            if not task.done():
                task.cancel()

    async def _send(self, slot: Slot, req: RunRequest) -> None:
        """Give a client the run's model and prompt."""
        if req.model and req.model != self.settings.model:
            await slot.client.set_model(req.model)
        await slot.client.query(compose_prompt(req))

    async def _start_turn(
        self, run: store.Run, req: RunRequest, resume: str | None
    ) -> Slot:
        """Acquire a client and send the prompt; a pooled client that turns out dead is
        replaced once by a new one. The client stays in `slots` until the run ends."""
        effort = EFFORT_MAP.get(req.effort or "") if req.effort else None
        slot = await self.acquire(resume, effort, warm=True)
        slot.run = run
        self.slots[run.run_id] = slot
        try:
            await self._send(slot, req)
            return slot
        except Exception:  # noqa: BLE001  # a dead pooled client: one fresh try
            await self.release(slot)
        slot = await self.acquire(resume, effort, warm=False)
        slot.run = run
        self.slots[run.run_id] = slot
        await self._send(slot, req)
        return slot

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        """The lock of a relay session: two turns of one conversation never overlap."""
        if session_id not in self.session_locks:
            self.session_locks[session_id] = asyncio.Lock()  # nosafe: SAFE401
        return self.session_locks[session_id]

    async def _execute(self, run: store.Run, req: RunRequest) -> None:
        """The whole life of a run: its turn (once its session is free), then its end."""
        self.tasks[run.run_id] = asyncio.current_task()  # type: ignore[assignment]
        self.waiting_for.append(run.doc["session_id"])
        try:
            async with self._session_lock(run.doc["session_id"]):
                await self._turn(run, req)
        except asyncio.CancelledError:
            self._end(
                run, "cancelled", completed=False, partial=False, interrupted=True
            )
        except Exception as exc:  # noqa: BLE001  # the run ends failed, never the server
            _log.warning("run %s failed: %s", run.run_id, type(exc).__name__)
            self._end(
                run,
                "failed",
                completed=False,
                partial=False,
                interrupted=False,
                error=f"{type(exc).__name__}: {exc}"[:500],
            )
        finally:
            self.waiting_for.remove(run.doc["session_id"])
            self.approvals.pop(run.run_id, None)
            self.question_locks.pop(run.run_id, None)
            self.tasks.pop(run.run_id, None)
            slot = self.slots.pop(run.run_id, None)
            lock = self.session_locks.get(run.doc["session_id"])
            others = [t for t in self.waiting_for if t == run.doc["session_id"]]
            if lock is not None and not others:
                self.session_locks.pop(run.doc["session_id"], None)
            run.close()
            if slot is not None:
                await self.release(slot)

    async def _turn(self, run: store.Run, req: RunRequest) -> None:
        """One turn: start it, map its messages to events, settle the run."""
        run.set_status("stopping" if run.stop_requested else "running")
        if run.stop_requested:
            raise asyncio.CancelledError
        state = TurnState()
        resume = self.sessions.lookup(run.doc["session_id"])
        slot = await self._start_turn(run, req, resume)
        async for message in slot.client.receive_response():
            self.on_message(run, slot, state, message)
        self._finish(run, state, req)

    def _finish(self, run: store.Run, state: TurnState, req: RunRequest) -> None:
        """The turn's result message becomes the run's terminal status and event."""
        result = state.result
        if result is not None and getattr(result, "session_id", None):
            self.sessions.remember(run.doc["session_id"], result.session_id)
        if run.stop_requested:
            self._end(
                run, "cancelled", completed=False, partial=False, interrupted=True
            )
        elif result is None or getattr(result, "is_error", False):
            error = _error_text(result)
            self._end(
                run,
                "failed",
                completed=False,
                partial=False,
                interrupted=False,
                error=error,
            )
        else:
            output = (getattr(result, "result", None) or state.last_text or "").strip()
            self._end(
                run,
                "completed",
                completed=True,
                partial=False,
                interrupted=False,
                output=output,
                usage=usage_doc(result),
                runtime={
                    "provider": "anthropic",
                    "model": req.model or self.settings.model,
                },
            )

    @staticmethod
    def _end(run: store.Run, status: str, **fields: Any) -> None:
        """Publish the terminal status, then its run.<status> event (the order the relay
        relies on: the status is settled when it sees the event)."""
        if run.status in wire.TERMINAL:
            return
        run.set_status(status, last_event=f"run.{status}", **fields)
        run.emit(f"run.{status}", **fields)

    def on_message(
        self, run: store.Run, slot: Slot, state: TurnState, message: Any
    ) -> None:
        """Map one SDK message onto events (see CONTRACT.md for the table)."""
        kind = type(message).__name__
        if kind == "StreamEvent":
            self._stream_event(run, state, message)
        elif kind == "AssistantMessage":
            self._assistant(run, slot, state, message)
        elif kind == "UserMessage":
            self._tool_results(run, slot, message)
        elif kind == "ResultMessage":
            state.result = message

    @staticmethod
    def _stream_event(run: store.Run, state: TurnState, message: Any) -> None:
        if getattr(message, "parent_tool_use_id", None):
            return
        raw = getattr(message, "event", None) or {}
        if raw.get("type") == "message_start":
            state.streamed = False
        delta = raw.get("delta") or {}
        if (
            raw.get("type") == "content_block_delta"
            and delta.get("type") == "text_delta"
        ):
            text = delta.get("text")
            if isinstance(text, str) and text:
                state.streamed = True
                run.emit("message.delta", delta=text)

    @staticmethod
    def _assistant(run: store.Run, slot: Slot, state: TurnState, message: Any) -> None:
        top = not getattr(message, "parent_tool_use_id", None)
        for block in getattr(message, "content", None) or []:
            block_kind = type(block).__name__
            if block_kind == "TextBlock" and top:
                Engine._text_block(run, state, block)
            elif block_kind == "ToolUseBlock":
                Engine._tool_block(run, slot, block)
        if top:
            state.streamed = False

    @staticmethod
    def _text_block(run: store.Run, state: TurnState, block: Any) -> None:
        if not state.streamed:  # no deltas came for it: send the whole text
            run.emit("message.delta", delta=block.text)
        state.last_text = block.text

    @staticmethod
    def _tool_block(run: store.Run, slot: Slot, block: Any) -> None:
        name = wire.wire_tool_name(block.name)
        slot.started[block.id] = (name, time.monotonic())
        run.emit(
            "tool.started",
            tool=name,
            preview=wire.tool_preview(block.name, block.input),
            tool_call_id=block.id,
        )

    @staticmethod
    def _tool_results(run: store.Run, slot: Slot, message: Any) -> None:
        content = getattr(message, "content", None)
        for block in content if isinstance(content, list) else []:
            if type(block).__name__ != "ToolResultBlock":
                continue
            name, began = slot.started.pop(block.tool_use_id, ("", time.monotonic()))
            run.emit(
                "tool.completed",
                tool=name,
                duration=round(time.monotonic() - began, 3),
                error=bool(block.is_error),
                tool_call_id=block.tool_use_id,
            )


@dataclass
class TurnState:
    """What the message loop keeps of a turn."""

    streamed: bool = False  # text of the current assistant message came as deltas
    last_text: str = ""
    result: Any = None


def _error_text(result: Any) -> str:
    """Why a result is a failure, in a short line (no payload content)."""
    if result is None:
        return "the run ended without a result"
    errors = getattr(result, "errors", None) or []
    detail = "; ".join(str(e) for e in errors) or getattr(result, "result", None) or ""
    status = getattr(result, "api_error_status", None)
    head = f"{getattr(result, 'subtype', 'error')}" + (
        f" (HTTP {status})" if status else ""
    )
    return f"{head}: {detail}"[:500] if detail else head
