"""Shared test helpers: isolated config dirs, fake HTTP servers, command stubs."""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import tempfile
import threading
import unittest
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self, TypeVar
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
JOB_DIR = TESTS_DIR.parent
FIXTURES = TESTS_DIR / "fixtures"
EML_DIR = FIXTURES / "eml"


def eml_bytes(name: str) -> bytes:
    return (EML_DIR / name).read_bytes()


def gmail_raw(name: str) -> str:
    """A fixture as the base64url `raw` field Gmail returns for format=raw."""
    return base64.urlsafe_b64encode(eml_bytes(name)).decode("ascii").rstrip("=")


_S = TypeVar("_S")


class IsolatedCase(unittest.TestCase):
    """Each test gets private config and state dirs and no IRIS_MAIL_* leakage."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="iris-mail-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.config_dir = self.tmp / "config"
        self.config_dir.mkdir(mode=0o700)
        self.state_dir = self.tmp / "state"
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("IRIS_MAIL_") and k != "IRIS_OWNER_TARGET"
        }
        clean["IRIS_MAIL_CONFIG_DIR"] = str(self.config_dir)
        clean["IRIS_MAIL_STATE_DIR"] = str(self.state_dir)
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, server: _S) -> _S:
        """Start a fake server for the rest of the test (stopped automatically)."""
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server

    def write_config_file(self, name: str, text: str) -> Path:
        """Write a file into the private config dir with the mode real credentials have."""
        path = self.config_dir / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
        return path

    def mode(self, path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    def stub_path(self, stubs: Path) -> None:
        """Put a directory of command stubs first on PATH for this test."""
        patcher = mock.patch.dict(os.environ, {"PATH": f"{stubs}:{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)


def write_stub(directory: Path, name: str, body: str) -> Path:
    """Write an executable /bin/sh script called `name` into `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


@dataclass
class Recorded:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


@dataclass
class Reply:
    status: int = 200
    body: Any = field(default_factory=dict)


Handler = Callable[[Recorded], Reply]


class FakeServer:
    """A tiny threaded HTTP server that records every request and answers via `handler`."""

    def __init__(self, handler: Handler) -> None:
        self.requests: list[Recorded] = []
        outer = self

        class _H(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                path, _, query = self.path.partition("?")
                recorded = Recorded(
                    self.command,
                    path,
                    query,
                    {k.lower(): v for k, v in self.headers.items()},
                    self.rfile.read(length),
                )
                outer.requests.append(recorded)
                reply = handler(recorded)
                payload = (
                    reply.body
                    if isinstance(reply.body, str)
                    else json.dumps(reply.body)
                )
                data = payload.encode("utf-8")
                self.send_response(reply.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _serve

            def log_message(self, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def chat_reply(text: str, finish: str = "stop") -> Reply:
    """An OpenAI-style chat completion carrying `text`."""
    return Reply(
        200,
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": finish,
                }
            ]
        },
    )


class FakeLLM(FakeServer):
    """OpenAI-compatible fake. `replies` are consumed in order; the last one repeats."""

    def __init__(
        self, replies: list[str | Reply] | Callable[[dict[str, Any]], str | Reply]
    ) -> None:
        self._replies = replies
        self._count = 0
        super().__init__(self._answer)

    def _answer(self, req: Recorded) -> Reply:
        if callable(self._replies):
            choice = self._replies(req.json())
        else:
            choice = self._replies[min(self._count, len(self._replies) - 1)]
        self._count += 1
        return choice if isinstance(choice, Reply) else chat_reply(choice)

    def chat_calls(self) -> list[Recorded]:
        return [r for r in self.requests if r.path.endswith("/chat/completions")]


def have_openssl() -> bool:
    return shutil.which("openssl") is not None
