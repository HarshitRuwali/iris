"""The MCP server: protocol round trip in process and over a real stdio pipe."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory.mcp import TOOLS, McpServer
from support import ROOT, MemoryCase

WRITE_ON = {"IRIS_MEMORY_MCP_WRITE": "1"}
READ_TOOLS = ["memory_profile", "memory_recall", "memory_episodes"]


def call(server, method, params=None, ident=1):
    message = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        message["params"] = params
    return server.handle(message)


def tool(server, tool_name, /, **arguments):
    return call(server, "tools/call", {"name": tool_name, "arguments": arguments})[
        "result"
    ]


def listed(server):
    return [t["name"] for t in call(server, "tools/list")["result"]["tools"]]


LAMP = {"type": "device", "name": "lamp", "description": "the lamp", "body": "warm"}


class ProtocolTest(MemoryCase):
    def setUp(self):
        super().setUp()
        self.server = McpServer(self.memory, env={})
        self.writer = McpServer(self.memory, env=WRITE_ON)

    def test_initialize_negotiates_the_version(self):
        reply = call(
            self.server,
            "initialize",
            {"protocolVersion": "2024-11-05", "capabilities": {}},
        )
        self.assertEqual(reply["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(reply["result"]["serverInfo"]["name"], "iris-memory")
        self.assertIn("tools", reply["result"]["capabilities"])
        self.assertEqual(
            call(self.server, "initialize", {"protocolVersion": "1999"})["result"][
                "protocolVersion"
            ],
            "2025-06-18",
        )

    def test_notification_gets_no_reply(self):
        self.assertIsNone(
            self.server.handle(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
        )

    def test_tools_list_is_read_only_unless_writes_are_enabled(self):
        self.assertEqual(listed(self.server), READ_TOOLS)
        self.assertEqual(
            listed(self.writer),
            ["memory_profile", "memory_recall", "memory_remember", "memory_episodes"],
        )
        for entry in TOOLS:
            self.assertEqual(entry["inputSchema"]["type"], "object")

    def test_only_the_exact_value_one_enables_writes(self):
        for value in ("", "0", "true", "yes", "2", " 1"):
            server = McpServer(self.memory, env={"IRIS_MEMORY_MCP_WRITE": value})
            self.assertNotIn("memory_remember", listed(server), value)

    def test_forget_is_never_exposed_over_mcp(self):
        fact = self.save("lamp")
        for server in (self.server, self.writer):
            self.assertNotIn("memory_forget", listed(server))
            reply = call(
                server,
                "tools/call",
                {"name": "memory_forget", "arguments": {"id": fact.id}},
            )
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertTrue(self.store.get_fact(fact.id).active)
        self.assertNotIn("memory_forget", [t["name"] for t in TOOLS])

    def test_remember_is_refused_with_the_way_to_enable_it(self):
        saved = tool(self.server, "memory_remember", **LAMP)
        self.assertTrue(saved["isError"])
        self.assertIn("IRIS_MEMORY_MCP_WRITE=1", saved["content"][0]["text"])
        self.assertEqual(self.store.list_facts(), [])

    def test_remember_recall_profile_episodes(self):
        saved = tool(self.writer, "memory_remember", **LAMP)
        self.assertFalse(saved["isError"])
        fact = self.store.active_by_name("lamp")
        self.assertEqual(fact.source, "mcp")
        self.assertIn(f"[{fact.id}]", saved["content"][0]["text"])
        for server in (self.server, self.writer):
            self.assertIn(
                "warm",
                tool(server, "memory_recall", query="lamp")["content"][0]["text"],
            )
            self.assertIn(
                "lamp: the lamp", tool(server, "memory_profile")["content"][0]["text"]
            )
        self.memory.log_episode("voice", "lamp on", "done")
        self.assertIn(
            "lamp on", tool(self.server, "memory_episodes", n=3)["content"][0]["text"]
        )
        self.assertIn(
            "lamp on",
            tool(self.server, "memory_episodes", query="lamp")["content"][0]["text"],
        )

    def test_tool_failures_are_results_not_protocol_errors(self):
        secret = tool(
            self.writer,
            "memory_remember",
            type="user",
            name="x",
            description="d",
            body="password is hunter2hunter2",
        )
        self.assertTrue(secret["isError"])
        self.assertIn("sensitive", secret["content"][0]["text"])
        self.assertNotIn("hunter2", secret["content"][0]["text"])
        self.assertTrue(
            tool(
                self.writer,
                "memory_remember",
                type="nope",
                name="x",
                description="d",
                body="b",
            )["isError"]
        )
        self.assertEqual(self.store.list_facts(), [])

    def test_a_database_error_is_a_tool_error_and_the_server_keeps_serving(self):
        self.memory.log_episode("voice", "lamp on", "done")
        locked = sqlite3.OperationalError("database is locked")
        with mock.patch.object(self.store, "recent_episodes", side_effect=locked):
            failed = tool(self.server, "memory_episodes", n=3)
        self.assertTrue(failed["isError"])
        self.assertIn("database is locked", failed["content"][0]["text"])
        after = tool(self.server, "memory_episodes", n=3)
        self.assertFalse(after["isError"])
        self.assertIn("lamp on", after["content"][0]["text"])

    def test_the_serve_loop_survives_a_database_error(self):
        self.memory.log_episode("voice", "lamp on", "done")
        locked = sqlite3.OperationalError("database is locked")
        lines = "".join(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": i,
                    "method": "tools/call",
                    "params": {"name": "memory_episodes", "arguments": {"n": 3}},
                }
            )
            + "\n"
            for i in (1, 2)
        )
        out = io.StringIO()
        real = self.store.recent_episodes
        with mock.patch.object(
            self.store, "recent_episodes", side_effect=[locked, real(3)]
        ):
            self.server.serve(io.StringIO(lines), out)
        first, second = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertTrue(first["result"]["isError"])
        self.assertFalse(second["result"]["isError"])
        self.assertIn("lamp on", second["result"]["content"][0]["text"])

    def test_protocol_errors(self):
        self.assertEqual(call(self.server, "nope")["error"]["code"], -32601)
        self.assertEqual(
            call(self.server, "tools/call", {"name": "nope"})["error"]["code"], -32602
        )
        self.assertEqual(self.server.handle([1])["error"]["code"], -32600)
        self.assertEqual(
            self.server.handle({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"][
                "code"
            ],
            -32600,
        )

    def test_serve_loop_handles_garbage_lines(self):
        lines = (
            "\n".join(
                [
                    "not json",
                    "",
                    json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}),
                ]
            )
            + "\n"
        )
        out = io.StringIO()
        self.server.serve(io.StringIO(lines), out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertIsNone(replies[0]["id"])
        self.assertEqual(replies[1], {"jsonrpc": "2.0", "id": 7, "result": {}})


class StdioTest(unittest.TestCase):
    def run_server(self, tmp, write):
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "memory_remember",
                    "arguments": {
                        "type": "user",
                        "name": "pet",
                        "description": "has a cat",
                        "body": "a cat named Mo",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "memory_recall", "arguments": {"query": "cat"}},
            },
        ]
        env = {k: v for k, v in os.environ.items() if k != "IRIS_MEMORY_MCP_WRITE"}
        if write:
            env["IRIS_MEMORY_MCP_WRITE"] = "1"
        done = subprocess.run(
            [
                sys.executable,
                str(ROOT / "iris_memory_cli.py"),
                "--db",
                f"{tmp}/m/m.db",
                "--no-semantic",
                "mcp",
            ],
            input="".join(json.dumps(m) + "\n" for m in messages),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=env,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 4, 2, 3])
        return {r["id"]: r for r in replies}

    def test_real_process_round_trip_with_writes_enabled(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            replies = self.run_server(tmp, write=True)
            names = [t["name"] for t in replies[4]["result"]["tools"]]
            self.assertIn("memory_remember", names)
            self.assertNotIn("memory_forget", names)
            self.assertFalse(replies[2]["result"]["isError"])
            self.assertIn("a cat named Mo", replies[3]["result"]["content"][0]["text"])

    def test_real_process_is_read_only_by_default(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            replies = self.run_server(tmp, write=False)
            names = [t["name"] for t in replies[4]["result"]["tools"]]
            self.assertEqual(names, READ_TOOLS)
            self.assertTrue(replies[2]["result"]["isError"])
            self.assertIn(
                "IRIS_MEMORY_MCP_WRITE=1", replies[2]["result"]["content"][0]["text"]
            )
            self.assertIn(
                "nothing remembered", replies[3]["result"]["content"][0]["text"]
            )


if __name__ == "__main__":
    unittest.main()
