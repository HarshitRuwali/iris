"""Shared set-up of the tests: the server on a free loopback port, a fake SDK under it, a
temporary data directory, and small HTTP helpers. Nothing here touches the network beyond
127.0.0.1 or any file outside the temporary directory.
"""

from __future__ import annotations

import json
import pathlib
import re
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import fake_sdk
from iris_claude_runs import config, engine, policy, server, store

TOKEN = "t" * 40


def announce_check(ok: bool, what: str) -> None:
    """The tests' assertion: a failure prints and exits non-zero."""
    if not ok:
        raise SystemExit(f"FAIL {what}")
    print(f"ok   {what}")


check = announce_check


def stub_sudo_gate() -> types.SimpleNamespace:
    """A stand-in for the sudo-approval-gate plugin: `sudo` asks, a deny rule blocks."""

    def check_call(tool_name, args, deny_rule=lambda text: None):
        text = json.dumps(args)
        if tool_name != "terminal" or not re.search(r"\bsudo\b", text):
            return None
        rule = deny_rule(text)
        if rule:
            return {"action": "block", "message": f"BLOCKED: {rule}"}
        return {
            "action": "approve",
            "message": f"Iris wants to run: {text}",
            "rule_key": "k1",
        }

    return types.SimpleNamespace(check=check_call)


class StubWorkMark:
    """A stand-in for the work-mark plugin: a call that names "work-env" is work."""

    def __init__(self) -> None:
        self.marked: list[tuple[str, str]] = []
        self.learned: list[object] = []

    def is_work_call(self, tool_name, args):
        return "t3 environment" if "work-env" in json.dumps(args) else ""

    def mark(self, session_id, why):
        self.marked.append((session_id, why))

    def learn_environments(self, result):
        self.learned.append(result)


class Rig:
    """One running server with its engine, runs, sessions and temporary directory."""

    def __init__(
        self, sudo_gate=None, work_mark=None, globs=(), elevation="refuse", **overrides
    ) -> None:
        """`elevation="ask"` turns on the approval flow (the service itself never does)."""
        fake_sdk.reset()
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="iris-claude-runs-test-"))
        base = {
            "data_dir": self.tmp,
            "app_dir": self.tmp / "app",
            "warm_clients": 0,
            "approval_timeout_s": 5,
            "token_file": self.tmp / "t.env",
        }
        self.settings = config.Settings(**{**base, **overrides})
        self.runs = store.RunStore(self.settings.run_ttl_s)
        self.sessions = store.SessionMap(self.tmp / "sessions.json")
        self.policy = policy.Policy(
            sudo_gate or stub_sudo_gate(),
            list(globs),
            home=self.tmp / "home",
            work_dir=self.tmp,
            elevation=elevation,
        )
        self.work_mark = work_mark
        launch = {
            "system_prompt": "test persona",
            "mcp_servers": {},
            "skills": [],
            "cwd": str(self.tmp),
            "env": {},
        }
        self.engine = engine.Engine(
            self.settings,
            fake_sdk,
            self.runs,
            self.sessions,
            self.policy,
            work_mark,
            launch,
        )
        self.api = server.Api(self.engine, self.runs, TOKEN, self.settings.model)
        self.httpd = server.serve(self.api, 0)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.engine.start()
        serve = self.httpd.serve_forever
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.engine.shutdown()
        self.httpd.server_close()

    def call(self, method, path, body=None, token=TOKEN):
        """One JSON request; returns (status, decoded body)."""
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.url + path, method=method, data=data, headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as reply:
                return reply.status, json.load(reply)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def events(self, run_id, headers=None):
        """Every data event of a run's stream, read until it closes."""
        req = urllib.request.Request(
            f"{self.url}/v1/runs/{run_id}/events",
            headers={"Authorization": "Bearer " + TOKEN, **(headers or {})},
        )
        with urllib.request.urlopen(req, timeout=20) as reply:
            lines = [raw.decode().strip() for raw in reply]
        return [json.loads(line[5:]) for line in lines if line.startswith("data:")]

    def wait_status(self, run_id, wanted, seconds=10):
        """Poll GET /v1/runs/<id> until its status is in `wanted`; returns the document."""
        import time

        end = time.time() + seconds
        doc = {}
        while time.time() < end:
            _, doc = self.call("GET", f"/v1/runs/{run_id}")
            if doc.get("status") in wanted:
                return doc
            time.sleep(0.05)
        raise SystemExit(
            f"FAIL run {run_id} never reached {wanted}; last {doc.get('status')}"
        )

    def start(self, text="hi", **extra):
        """POST /v1/runs; returns the run id."""
        status, doc = self.call("POST", "/v1/runs", {"input": text, **extra})
        if status != 202:
            raise SystemExit(f"FAIL start returned {status}: {doc}")
        return doc["run_id"]
