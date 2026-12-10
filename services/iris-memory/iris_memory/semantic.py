"""Optional semantic search through the open-memory service (off until its URL is set).

Only facts go there (never episodes), each as one chunk under agent id `iris` and only text
that passes the guard. Personal facts are stored in project `iris` and work facts in project
`iris-work` (file path prefix `iris-work/` instead of `iris/`); a search names one project and
only accepts hits whose path carries that project's prefix, so the two never mix. When the service is down the calls return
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
from .scope import PERSONAL, WORK, check_scope
from .store import Fact

# No service by default: semantic search is off until IRIS_MEMORY_SEMANTIC_URL is set.
DEFAULT_URL = ""
AGENT_ID = "iris"
PROJECTS = {PERSONAL: "iris", WORK: "iris-work"}
RETRY_AFTER_S = 300.0
_PATH = re.compile(r"^([a-z-]+)/facts/(\d+)\.md$")
log = logging.getLogger("iris-memory")


def chunk_text(fact: Fact) -> str:
    return f"{fact.name}: {fact.description}\n{fact.body}"


def project_of(scope: str) -> str:
    return PROJECTS[check_scope(scope)]


def fact_path(fact_id: int, scope: str = PERSONAL) -> str:
    return f"{project_of(scope)}/facts/{fact_id}.md"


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

    def search(
        self, query: str, k: int, scope: str = PERSONAL
    ) -> list[tuple[int, float]]:
        """(fact id, score) pairs, best first, for the facts of one scope this agent stored."""
        if guard.check(query):
            return []
        project = project_of(scope)
        body = {
            "query": query,
            "top_k": max(1, min(int(k), 20)),
            "agent_id": AGENT_ID,
            "project": project,
        }
        reply = self._call("POST", "/memory/search", body)
        found: list[tuple[int, float]] = []
        for chunk in (reply or {}).get("chunks", []):
            match = _PATH.match(str(chunk.get("file_path", "")))
            if match and match.group(1) == project:
                found.append((int(match.group(2)), float(chunk.get("score", 0.0))))
        return found

    def upsert(self, fact: Fact) -> bool:
        """Store the fact as one chunk (the same file path replaces it)."""
        if not sendable(fact):
            return False
        body = {
            "file_path": fact_path(fact.id, fact.scope),
            "chunk_index": 0,
            "chunk_text": chunk_text(fact),
            "type": fact.type,
            "tags": [fact.type, fact.scope],
            "summary": fact.description,
            "agent_id": AGENT_ID,
            "project": project_of(fact.scope),
        }
        return self._call("POST", "/memory/store", body) is not None

    def delete(self, fact_id: int, scope: str = PERSONAL) -> bool:
        body = {
            "file_path": fact_path(fact_id, scope),
            "agent_id": AGENT_ID,
            "project": project_of(scope),
        }
        return self._call("DELETE", "/memory/delete", body) is not None
