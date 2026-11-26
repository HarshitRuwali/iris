"""Optional semantic search through the open-memory service on the tailnet.

Only facts go there (never episodes), each as one chunk under agent id `iris` and project
`iris`, and only text that passes the guard. When the service is down the calls return
nothing, one line is logged (once per outage) and the memory searches by keyword only. The
service is the same one the relay's memory pre-fetch reads (`IRIS_MEMORY_URL` there); this
client has its own variable, `IRIS_MEMORY_SEMANTIC_URL`.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable

from . import guard
from .http import HttpError, request_json
from .store import Fact

DEFAULT_URL = "http://100.114.215.78:8080"
AGENT_ID = "iris"
PROJECT = "iris"
RETRY_AFTER_S = 300.0
_PATH = re.compile(r"^iris/facts/(\d+)\.md$")
log = logging.getLogger("iris-memory")


def chunk_text(fact: Fact) -> str:
    return f"{fact.name}: {fact.description}\n{fact.body}"


def fact_path(fact_id: int) -> str:
    return f"iris/facts/{fact_id}.md"


def sendable(fact: Fact) -> bool:
    """A fact may leave the machine when its source is not mail or calendar and it is clean."""
    if guard.private_origin(fact.source.split(":")[0]):
        return False
    return guard.check(chunk_text(fact)) is None


class Semantic:
    """Search, upsert and delete against open-memory; every failure degrades to 'no result'."""

    def __init__(
        self,
        url: str | None = None,
        timeout: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        if url is None:
            url = os.environ.get("IRIS_MEMORY_SEMANTIC_URL", DEFAULT_URL)
        self.url = url.rstrip("/")
        self.timeout = timeout
        self._clock = clock
        self._down_until = 0.0
        self._warned = False

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def _call(self, method: str, path: str, payload: dict | None = None):
        """The decoded reply, or None when the service is off, in its pause or failed."""
        if not self.enabled or self._clock() < self._down_until:
            return None
        try:
            reply = request_json(method, self.url + path, payload, timeout=self.timeout)
        except HttpError as err:
            self._down_until = self._clock() + RETRY_AFTER_S
            if not self._warned:
                self._warned = True
                log.warning(
                    "semantic search is down (%s); using keyword search only", err
                )
            return None
        self._warned = False
        return reply

    def search(self, query: str, k: int) -> list[tuple[int, float]]:
        """(fact id, score) pairs, best first, for the facts this agent stored."""
        if guard.check(query):
            return []
        body = {
            "query": query,
            "top_k": max(1, min(int(k), 20)),
            "agent_id": AGENT_ID,
            "project": PROJECT,
        }
        reply = self._call("POST", "/memory/search", body)
        found: list[tuple[int, float]] = []
        for chunk in (reply or {}).get("chunks", []):
            match = _PATH.match(str(chunk.get("file_path", "")))
            if match:
                found.append((int(match.group(1)), float(chunk.get("score", 0.0))))
        return found

    def upsert(self, fact: Fact) -> bool:
        """Store the fact as one chunk (the same file path replaces it)."""
        if not sendable(fact):
            return False
        body = {
            "file_path": fact_path(fact.id),
            "chunk_index": 0,
            "chunk_text": chunk_text(fact),
            "type": fact.type,
            "tags": [fact.type],
            "summary": fact.description,
            "agent_id": AGENT_ID,
            "project": PROJECT,
        }
        return self._call("POST", "/memory/store", body) is not None

    def delete(self, fact_id: int) -> bool:
        body = {
            "file_path": fact_path(fact_id),
            "agent_id": AGENT_ID,
            "project": PROJECT,
        }
        return self._call("DELETE", "/memory/delete", body) is not None
