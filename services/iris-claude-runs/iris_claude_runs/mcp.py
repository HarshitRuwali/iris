"""A small MCP client: the tools of the configured servers, over stdio or HTTP.

A server is started (or first contacted) when its tools are first needed and kept. One that
cannot be reached is left out and tried again later, so it never holds up a request for long.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any

from . import localtools

_log = logging.getLogger("iris_claude_runs.mcp")

PROTOCOL = "2025-06-18"
START_TIMEOUT_S = 15
CALL_TIMEOUT_S = 120
RETRY_S = 60
LINE_MAX = 16 << 20


class McpError(Exception):
    """A server could not be reached or refused a request."""


class Forgotten(McpError):
    """The server was restarted: the call was not run, and works on a new connection."""


class Stdio:
    """A server that is a child process, one JSON message a line."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.process: asyncio.subprocess.Process | None = None
        self.waiting: dict[int, asyncio.Future[Any]] = {}
        self.reader: asyncio.Task[None] | None = None

    async def open(self) -> None:
        """Start the process."""
        self.process = await asyncio.create_subprocess_exec(
            self.spec["command"],
            *self.spec.get("args", []),
            env={**localtools.shell_env(), **self.spec.get("env", {})},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=LINE_MAX,
        )
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        """Hand each reply to the request waiting for it, until the process ends."""
        assert self.process is not None and self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                try:
                    message = json.loads(line)
                except ValueError:  # a line the server logged, not a message
                    _log.debug("a line that is not JSON")
                    continue
                if not isinstance(message, dict):
                    continue
                if (
                    "method" in message
                ):  # the server's own request or notice, not a reply
                    await self._answer(message)
                    continue
                future = self.waiting.pop(message.get("id"), None)
                if future is not None and not future.done():
                    future.set_result(message)
        finally:
            for future in self.waiting.values():
                if not future.done():
                    future.set_exception(McpError("the server ended"))
            self.waiting.clear()

    async def _answer(self, message: dict[str, Any]) -> None:
        """A ping is answered; nothing else is offered to servers."""
        if "id" not in message or self.process is None or self.process.stdin is None:
            return
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        if message["method"] == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": "not supported"}
        self.process.stdin.write(json.dumps(reply).encode() + b"\n")
        await self.process.stdin.drain()

    @property
    def alive(self) -> bool:
        reading = self.reader is not None and not self.reader.done()
        return self.process is not None and self.process.returncode is None and reading

    async def send(self, message: dict[str, Any]) -> Any:
        """Send a message; the reply when it is a request, else None."""
        if not self.alive or self.process is None or self.process.stdin is None:
            raise McpError("the server is not running")
        future = None
        if "id" in message:
            future = asyncio.get_running_loop().create_future()
            self.waiting[message["id"]] = future
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        await self.process.stdin.drain()
        try:
            return await future if future is not None else None
        finally:
            self.waiting.pop(message.get("id", -1), None)

    async def close(self) -> None:
        if self.process is None or self.process.returncode is not None:
            return
        self.process.terminate()
        try:
            await asyncio.wait_for(self.process.wait(), 5)
        except asyncio.TimeoutError:
            self.process.kill()


class Http:
    """A server reached by POST (streamable HTTP)."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.session = ""
        self.alive = True

    async def open(self) -> None:
        """Nothing to start."""

    async def close(self) -> None:
        """Nothing to end."""

    async def send(self, message: dict[str, Any]) -> Any:
        return await asyncio.to_thread(self._post, message)

    def _post(self, message: dict[str, Any]) -> Any:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL,
            **self.spec.get("headers", {}),
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(
            self.spec["url"], data=json.dumps(message).encode(), headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=CALL_TIMEOUT_S) as reply:
                self.session = reply.headers.get("Mcp-Session-Id") or self.session
                if "id" not in message:
                    return None
                if reply.headers.get_content_type() != "text/event-stream":
                    return json.loads(reply.read(LINE_MAX))
                return _event_reply(reply, message["id"])
        except urllib.error.HTTPError as exc:
            if (
                exc.code in (400, 404) and self.session
            ):  # it no longer knows the session
                self.alive = False
                raise Forgotten("the server forgot the session") from None
            raise McpError(f"HTTP {exc.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise McpError(type(exc).__name__) from None


def _event_reply(stream: Any, wanted: int) -> Any:
    """The message with id `wanted` in an event stream."""
    for raw in stream:
        line = raw.decode("utf-8", "replace").strip()
        if line.startswith("data:"):
            message = json.loads(line[5:])
            if not isinstance(message, dict):
                continue
            if message.get("id") == wanted and "method" not in message:
                return message
    raise McpError("the stream ended without a reply")


class Server:
    """One configured server: its connection and its tools."""

    def __init__(self, name: str, spec: dict[str, Any]) -> None:
        self.name = name
        self.spec = spec
        self.lock = asyncio.Lock()  # nosafe: SAFE401
        self.link: Stdio | Http | None = None
        self.tools: list[dict[str, Any]] = []
        self.retry_at = 0.0
        self.count = 0

    async def request(
        self, link: Stdio | Http, method: str, params: dict[str, Any], limit: float
    ) -> dict[str, Any]:
        """One request; its result, or McpError."""
        self.count += 1
        message = {
            "jsonrpc": "2.0",
            "id": self.count,
            "method": method,
            "params": params,
        }
        try:
            reply = await asyncio.wait_for(link.send(message), limit)
        except asyncio.TimeoutError:
            raise McpError(f"no reply in {limit} s") from None
        except OSError as exc:
            raise McpError(type(exc).__name__) from None
        if not isinstance(reply, dict) or "error" in reply:
            error = reply.get("error") if isinstance(reply, dict) else None
            detail = error.get("message") if isinstance(error, dict) else ""
            raise McpError(str(detail or "refused")[:300])
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    async def ready(self) -> Stdio | Http | None:
        """The open connection, made now if there is none; None while it cannot be."""
        async with self.lock:
            if self.link is not None and self.link.alive:
                return self.link
            if time.monotonic() < self.retry_at:
                return None
            link = Http(self.spec) if "url" in self.spec else Stdio(self.spec)
            try:
                await self._start(link)
            except Exception as exc:  # noqa: BLE001  # one bad server must not stop the rest
                _log.warning("MCP server %s not available: %s", self.name, exc)
                self.retry_at = time.monotonic() + RETRY_S
                await link.close()
                return None
            if self.link is not None:
                await self.link.close()
            self.link = link
            return link

    async def _start(self, link: Stdio | Http) -> None:
        await link.open()  # nosafe: SAFE401
        about = {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "iris", "version": "1"},
        }
        await self.request(link, "initialize", about, START_TIMEOUT_S)
        await link.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        found: list[dict[str, Any]] = []
        cursor = None
        for _ in range(20):  # pages
            params = {"cursor": cursor} if cursor else {}
            page = await self.request(link, "tools/list", params, START_TIMEOUT_S)
            found += page.get("tools") or []
            cursor = page.get("nextCursor")
            if not cursor:
                break
        self.tools = [
            localtools.definition(
                f"mcp__{self.name}__{t['name']}",
                str(t.get("description") or "")[:1500],
                t.get("inputSchema") or {"type": "object", "properties": {}},
            )
            for t in found
            if isinstance(t, dict) and isinstance(t.get("name"), str)
        ]


class Hub:
    """All configured servers (`name -> spec`, as tools.mcp_servers returns them)."""

    def __init__(self, specs: dict[str, dict[str, Any]]) -> None:
        self.servers = {name: Server(name, spec) for name, spec in specs.items()}

    async def definitions(self) -> list[dict[str, Any]]:
        """The tools of every server that can be reached, in a fixed order."""
        servers = [self.servers[n] for n in sorted(self.servers)]
        links = await asyncio.gather(*(s.ready() for s in servers))
        return [
            t for s, link in zip(servers, links, strict=True) if link for t in s.tools
        ]

    async def call(self, name: str, given: dict[str, Any]) -> localtools.Result:
        """Call `mcp__<server>__<tool>`."""
        _, server_name, tool = (name.split("__", 2) + ["", ""])[:3]
        server = self.servers.get(server_name)
        link = await server.ready() if server else None
        if server is None or link is None:
            return f"The {server_name} server is not available now.", True
        params = {"name": tool, "arguments": given}
        try:
            try:
                result = await server.request(
                    link, "tools/call", params, CALL_TIMEOUT_S
                )
            except Forgotten:
                link = await server.ready()
                if link is None:
                    raise
                result = await server.request(
                    link, "tools/call", params, CALL_TIMEOUT_S
                )
        except McpError as exc:
            return f"The {server_name} server failed: {exc}", True
        texts = [
            str(c.get("text") or f"[{c.get('type')}]")
            for c in result.get("content") or []
            if isinstance(c, dict)
        ]
        if not texts and result.get("structuredContent") is not None:
            texts = [json.dumps(result["structuredContent"])]
        return "\n".join(texts) or "(no output)", bool(result.get("isError"))

    async def close(self) -> None:
        """End the child processes."""
        for server in self.servers.values():
            if server.link is not None:
                await server.link.close()
