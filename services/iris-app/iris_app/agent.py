"""The client of Iris's runs API (see CONTRACT.md of the agent's own service)."""

from __future__ import annotations

import http.client
import json
import pathlib
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

TIMEOUT_S = 15
STREAM_TIMEOUT_S = 60  # the agent sends a keepalive every 15 s
TOKEN_KEY = "API_SERVER_KEY="


class AgentError(Exception):
    """The agent answered with an error (`status`), or not at all (0). `unsure`: the request
    may have arrived all the same, only its answer did not."""

    def __init__(self, message: str, status: int = 0, unsure: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.unsure = unsure


class Agent:
    """One agent at `url`; its token is read from its file for every call, so a new token
    needs no restart here."""

    def __init__(self, url: str, token_file: pathlib.Path) -> None:
        self.url = url.rstrip("/")
        self.token_file = token_file

    def _token(self) -> str:
        try:
            lines = self.token_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            raise AgentError("the agent's token file cannot be read") from None
        for line in lines:
            if line.startswith(TOKEN_KEY):
                return line[len(TOKEN_KEY) :].strip()
        raise AgentError("the agent's token file holds no token")

    def _open(
        self, method: str, path: str, body: Any, timeout: float, last: int = -1
    ) -> Any:
        headers = {"Authorization": f"Bearer {self._token()}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if last >= 0:
            headers["Last-Event-ID"] = str(last)
        request = urllib.request.Request(  # the owner's own setting
            self.url + path, data, headers, method=method
        )
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            with exc:
                raise AgentError(f"HTTP {exc.code}", exc.code) from None
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            unsure = not isinstance(reason, ConnectionRefusedError)
            raise AgentError(type(exc).__name__, unsure=unsure) from None

    def call(
        self, method: str, path: str, body: Any = None, wait: float = 0
    ) -> dict[str, Any]:
        """One request, its JSON answer; `wait` is how long the agent may hold it."""
        with self._open(method, path, body, TIMEOUT_S + wait) as reply:
            try:
                doc = json.loads(reply.read())
            except (OSError, ValueError, http.client.HTTPException) as exc:
                raise AgentError(type(exc).__name__, unsure=True) from None
        if not isinstance(doc, dict):
            raise AgentError("not a JSON object")
        return doc

    def events(self, run_id: str, last: int) -> Iterator[tuple[int, dict[str, Any]]]:
        """The run's events after `last`, as (seq, event), until its stream ends."""
        path = f"/v1/runs/{run_id}/events"
        with self._open("GET", path, None, STREAM_TIMEOUT_S, last) as stream:
            try:
                for line in stream:
                    if line.startswith(b"data:"):
                        event = json.loads(line[5:])
                        yield int(event["seq"]), event
            except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
                raise AgentError(type(exc).__name__) from None
