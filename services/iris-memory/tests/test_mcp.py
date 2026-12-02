"""The MCP server: protocol round trip in process and over a real stdio pipe."""

import io
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory.mcp import TOOLS, McpServer
from support import ROOT, MemoryCase


def call(server, method, params=None, ident=1):
    message = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        message["params"] = params
    return server.handle(message)


def tool(server, tool_name, /, **arguments):
    return call(server, "tools/call", {"name": tool_name, "arguments": arguments})[
        "result"
    ]


class ProtocolTest(MemoryCase):
    def setUp(self):
        super().setUp()
        self.server = McpServer(self.memory)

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

    def test_tools_list_names(self):
        names = [t["name"] for t in call(self.server, "tools/list")["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "memory_profile",
                "memory_recall",
                "memory_remember",
                "memory_forget",
                "memory_episodes",
            ],
        )
        for entry in TOOLS:
            self.assertEqual(entry["inputSchema"]["type"], "object")

    def test_remember_recall_profile_forget_episodes(self):
        saved = tool(
            self.server,
            "memory_remember",
            type="device",
            name="lamp",
            description="the lamp",
            body="warm",
        )
        self.assertFalse(saved["isError"])
        fact = self.store.active_by_name("lamp")
        self.assertEqual(fact.source, "mcp")
        self.assertIn(f"[{fact.id}]", saved["content"][0]["text"])
        self.assertIn(
            "warm",
            tool(self.server, "memory_recall", query="lamp")["content"][0]["text"],
        )
        self.assertIn(
            "lamp: the lamp", tool(self.server, "memory_profile")["content"][0]["text"]
        )
        self.memory.log_episode("voice", "lamp on", "done")
        self.assertIn(
            "lamp on", tool(self.server, "memory_episodes", n=3)["content"][0]["text"]
        )
        self.assertIn(
            "lamp on",
            tool(self.server, "memory_episodes", query="lamp")["content"][0]["text"],
        )
        gone = tool(self.server, "memory_forget", id=fact.id)
        self.assertFalse(gone["isError"])
        self.assertIsNone(self.store.get_fact(fact.id))
        self.assertIn(
            "nothing remembered",
            tool(self.server, "memory_recall", query="lamp")["content"][0]["text"],
        )

    def test_tool_failures_are_results_not_protocol_errors(self):
        secret = tool(
            self.server,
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
                self.server,
                "memory_remember",
                type="nope",
                name="x",
                description="d",
                body="b",
            )["isError"]
        )
        self.assertTrue(tool(self.server, "memory_forget", id="abc")["isError"])
        self.assertEqual(self.store.list_facts(), [])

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
    def test_real_process_round_trip(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            messages = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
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
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            replies = [json.loads(line) for line in done.stdout.splitlines()]
            self.assertEqual([r["id"] for r in replies], [1, 2, 3])
            self.assertIn("a cat named Mo", replies[2]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
