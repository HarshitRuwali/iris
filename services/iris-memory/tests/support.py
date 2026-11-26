"""Shared helpers for the iris-memory tests (standard library only)."""

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from iris_memory import Memory, Store


class Clock:
    """A settable UTC clock for `Store(now=...)`."""

    def __init__(self, stamp="2026-11-26T10:00:00Z"):
        self.stamp = stamp

    def __call__(self):
        return self.stamp


class FakeSemantic:
    """Stands in for the open-memory client: canned hits, a record of every call."""

    def __init__(self, hits=None):
        self.hits = hits or []
        self.upserts = []
        self.deleted = []
        self.queries = []

    def search(self, query, k):
        self.queries.append(query)
        return list(self.hits)

    def upsert(self, fact):
        self.upserts.append(fact.id)
        return True

    def delete(self, fact_id):
        self.deleted.append(fact_id)
        return True


class FakeClient:
    """A model client that returns canned replies in order and records the prompts."""

    name = "fake:model"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, system, user, max_tokens=800):
        self.calls.append((system, user))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class StubServer:
    """A local HTTP server; `handler(method, path, headers, body) -> (status, json)`."""

    def __init__(self, handler):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size) or b"null")
                outer.requests.append(
                    (
                        self.command,
                        self.path,
                        {k.lower(): v for k, v in self.headers.items()},
                        body,
                    )
                )
                status, reply = handler(self.command, self.path, self.headers, body)
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_DELETE = do_GET = _serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        ).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class MemoryCase(unittest.TestCase):
    """A fresh store in a temporary directory for every test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()  # nosafe: SAFE401
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.clock = Clock()
        self.store = Store(self.dir / "memory" / "memory.db", now=self.clock)
        self.addCleanup(self.store.close)
        self.semantic = FakeSemantic()
        self.memory = Memory(self.store, self.semantic)

    def save(self, name, description="a description", body="a body", type="reference"):
        return self.memory.remember(type, name, description, body, "test")
