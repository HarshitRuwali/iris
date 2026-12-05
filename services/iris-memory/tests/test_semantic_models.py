"""The open-memory client and the model clients, against local stub servers."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [
    str(Path(__file__).resolve().parent),
    str(Path(__file__).resolve().parent.parent),
]
from iris_memory import Store
from iris_memory.models import (
    THINKING_HEADROOM,
    AnthropicClient,
    ModelError,
    QueueClient,
    default_client,
)
from iris_memory.semantic import Semantic
from support import StubServer


class SemanticTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()  # nosafe: SAFE401
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "m" / "m.db")
        self.addCleanup(self.store.close)
        self.fact = self.store.add_fact("device", "lamp", "the lamp", "warm", "test")

    def serve(self, handler):
        stub = StubServer(handler)
        self.addCleanup(stub.close)
        return stub

    def test_search_scopes_to_iris_and_maps_ids(self):
        stub = self.serve(
            lambda *a: (
                200,
                {
                    "chunks": [
                        {"file_path": "iris/facts/7.md", "score": 0.91},
                        {"file_path": "elsewhere/note.md", "score": 0.99},
                        {"file_path": "iris/facts/3.md", "score": 0.8},
                    ],
                    "total": 3,
                },
            )
        )
        hits = Semantic(stub.url).search("lamp colour", 5)
        self.assertEqual(hits, [(7, 0.91), (3, 0.8)])
        method, path, _, body = stub.requests[0]
        self.assertEqual((method, path), ("POST", "/memory/search"))
        self.assertEqual(
            (body["agent_id"], body["project"], body["top_k"]), ("iris", "iris", 5)
        )

    def test_upsert_and_delete_requests(self):
        stub = self.serve(lambda *a: (200, {"chunk_id": "x", "upserted": True}))
        client = Semantic(stub.url)
        self.assertTrue(client.upsert(self.fact))
        self.assertTrue(client.delete(self.fact.id))
        (m1, p1, _, b1), (m2, p2, _, b2) = stub.requests
        self.assertEqual((m1, p1), ("POST", "/memory/store"))
        self.assertEqual(b1["file_path"], f"iris/facts/{self.fact.id}.md")
        self.assertEqual(
            (b1["agent_id"], b1["project"], b1["chunk_index"]), ("iris", "iris", 0)
        )
        self.assertIn("lamp: the lamp", b1["chunk_text"])
        self.assertEqual((m2, p2), ("DELETE", "/memory/delete"))
        self.assertEqual(
            b2, {"file_path": b1["file_path"], "agent_id": "iris", "project": "iris"}
        )
        self.assertNotIn("all_scopes", b2)

    def test_sensitive_text_is_never_sent(self):
        stub = self.serve(lambda *a: (200, {"chunks": []}))
        client = Semantic(stub.url)
        self.assertEqual(client.search("the password is hunter2hunter2", 5), [])
        secret = self.store.add_fact(
            "user", "s", "d", "b with sk-ant-api03-abcdefghijklmnop", "t"
        )
        self.assertFalse(client.upsert(secret))
        mail = self.store.add_fact("user", "m", "d", "b", "mail:inbox")
        self.assertFalse(client.upsert(mail))
        self.assertEqual(stub.requests, [])

    def test_down_service_degrades_and_logs_once(self):
        ticks = [0.0]
        client = Semantic("http://127.0.0.1:9", timeout=0.5, clock=lambda: ticks[0])
        with self.assertLogs("iris-memory", "WARNING") as logs:
            self.assertEqual(client.search("lamp", 3), [])
            self.assertFalse(
                client.upsert(self.fact)
            )  # inside the pause: no second attempt
            self.assertFalse(client.delete(self.fact.id))
        self.assertEqual(len(logs.records), 1)
        self.assertIn("keyword search only", logs.output[0])

    def test_retries_after_the_pause_and_logs_again_after_recovery(self):
        ticks = [0.0]
        stub = self.serve(
            lambda *a: (200, {"chunks": [{"file_path": "iris/facts/1.md", "score": 1}]})
        )
        client = Semantic("http://127.0.0.1:9", timeout=0.5, clock=lambda: ticks[0])
        with self.assertLogs("iris-memory", "WARNING"):
            client.search("lamp", 3)
        client.url = stub.url
        self.assertEqual(client.search("lamp", 3), [])  # still paused
        ticks[0] = 301.0
        self.assertEqual(client.search("lamp", 3), [(1, 1.0)])

    def test_off_when_url_is_empty(self):
        self.assertFalse(Semantic("").enabled)
        self.assertEqual(Semantic("").search("lamp", 3), [])

    def test_off_by_default_and_on_with_the_variable(self):
        from unittest import mock

        with mock.patch.dict(os.environ):
            os.environ.pop("IRIS_MEMORY_SEMANTIC_URL", None)
            self.assertFalse(Semantic().enabled)
            os.environ["IRIS_MEMORY_SEMANTIC_URL"] = ""
            self.assertFalse(Semantic().enabled)
            os.environ["IRIS_MEMORY_SEMANTIC_URL"] = "http://127.0.0.1:8080/"
            self.assertEqual(Semantic().url, "http://127.0.0.1:8080")

    def test_http_error_status_is_a_failure_not_a_crash(self):
        stub = self.serve(lambda *a: (500, {"detail": "boom"}))
        with self.assertLogs("iris-memory", "WARNING"):
            self.assertEqual(Semantic(stub.url).search("lamp", 3), [])


class QueueClientTest(unittest.TestCase):
    def test_request_shape_and_reply(self):
        stub = StubServer(
            lambda *a: (200, {"choices": [{"message": {"content": " hello "}}]})
        )
        self.addCleanup(stub.close)
        text = QueueClient(
            stub.url + "/v1/chat/completions", "qwen3.8-27b", 5
        ).complete("sys", "usr", 50)
        self.assertEqual(text, "hello")
        _, path, headers, body = stub.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(body["model"], "qwen3.8-27b")
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertNotIn("authorization", headers)

    def test_down_proxy_is_a_clear_error(self):
        with self.assertRaisesRegex(
            ModelError, "model queue unavailable: .*did not answer"
        ):
            QueueClient("http://127.0.0.1:9/v1/chat/completions", timeout=0.5).complete(
                "s", "u"
            )

    def test_bad_replies(self):
        for reply in (
            {"choices": []},
            {"choices": [{"message": {"content": "  "}}]},
            {"x": 1},
        ):
            stub = StubServer(lambda *a, r=reply: (200, r))
            self.addCleanup(stub.close)
            with self.assertRaises(ModelError):
                QueueClient(stub.url).complete("s", "u")


class AnthropicClientTest(unittest.TestCase):
    KEY = "sk-ant-test-0123456789abcdef"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()  # nosafe: SAFE401
        self.addCleanup(self.tmp.cleanup)
        self.key_file = Path(self.tmp.name) / "anthropic.key"
        self.key_file.write_text(self.KEY + "\n")
        os.chmod(self.key_file, 0o600)

    def test_messages_request_and_key_header(self):
        stub = StubServer(
            lambda *a: (200, {"content": [{"type": "text", "text": "ok"}]})
        )
        self.addCleanup(stub.close)
        client = AnthropicClient(
            str(self.key_file), "claude-haiku-5-5", stub.url + "/v1/messages"
        )
        self.assertEqual(client.complete("sys", "usr", 40), "ok")
        _, path, headers, body = stub.requests[0]
        self.assertEqual(headers["x-api-key"], self.KEY)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")
        self.assertEqual(path, "/v1/messages")
        # The whole body, so a stray parameter fails here. Claude Haiku 5.5 answers HTTP 400 to
        # a non-default temperature, top_p or top_k; it thinks by default and thinking counts
        # toward max_tokens, so the cap leaves room for it and effort is kept low.
        self.assertEqual(
            body,
            {
                "model": "claude-haiku-5-5",
                "max_tokens": 40 + THINKING_HEADROOM,
                "output_config": {"effort": "low"},
                "system": "sys",
                "messages": [{"role": "user", "content": "usr"}],
            },
        )

    def reply_with(self, reply):
        stub = StubServer(lambda *a: (200, reply))
        self.addCleanup(stub.close)
        return AnthropicClient(str(self.key_file), url=stub.url + "/v1/messages")

    def test_the_answer_is_the_text_blocks_after_thinking_blocks(self):
        client = self.reply_with(
            {
                "stop_reason": "end_turn",
                "content": [
                    {"type": "thinking", "thinking": "", "signature": "sig"},
                    {"type": "text", "text": " first "},
                    {"type": "text", "text": "second "},
                ],
            }
        )
        self.assertEqual(client.complete("s", "u"), "first second")

    def test_thinking_text_is_never_the_answer(self):
        client = self.reply_with(
            {
                "stop_reason": "end_turn",
                "content": [{"type": "thinking", "text": "private", "signature": "x"}],
            }
        )
        with self.assertRaisesRegex(ModelError, "empty"):
            client.complete("s", "u")

    def test_a_reply_cut_off_or_declined_says_so(self):
        cut = self.reply_with(
            {
                "stop_reason": "max_tokens",
                "content": [{"type": "thinking", "thinking": "", "signature": "x"}],
            }
        )
        with self.assertRaisesRegex(ModelError, "max_tokens"):
            cut.complete("s", "u")
        declined = self.reply_with(
            {
                "stop_reason": "refusal",
                "stop_details": {"type": "refusal", "category": "general_harms"},
                "content": [],
            }
        )
        with self.assertRaisesRegex(ModelError, "declined.*general_harms"):
            declined.complete("s", "u")

    def test_the_key_is_never_in_an_error_or_a_log(self):
        stub = StubServer(lambda *a: (401, {"error": "invalid x-api-key"}))
        self.addCleanup(stub.close)
        client = AnthropicClient(str(self.key_file), url=stub.url)
        with self.assertRaises(ModelError) as caught, self.assertNoLogs("iris-memory"):
            client.complete("s", "u")
        self.assertNotIn(self.KEY, str(caught.exception))
        self.assertNotIn(self.KEY, repr(client.__dict__))

    def test_missing_or_empty_key_file(self):
        with self.assertRaisesRegex(ModelError, "cannot read"):
            AnthropicClient(str(self.key_file) + ".gone").complete("s", "u")
        self.key_file.write_text("\n")
        with self.assertRaisesRegex(ModelError, "empty"):
            AnthropicClient(str(self.key_file)).complete("s", "u")


class DefaultClientTest(unittest.TestCase):
    def test_picks_anthropic_only_when_opted_in_with_a_0600_key_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "k"
            key.write_text("sk-x")
            env = {
                "IRIS_MEMORY_ANTHROPIC_KEY_FILE": str(key),
                "IRIS_MEMORY_REMOTE_MODEL": "1",
            }
            os.chmod(key, 0o600)
            self.assertIsInstance(default_client(env), AnthropicClient)
            os.chmod(key, 0o640)
            with self.assertLogs("iris-memory", "WARNING"):
                self.assertIsInstance(default_client(env), QueueClient)

    def test_a_key_file_alone_never_selects_the_hosted_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "k"
            key.write_text("sk-x")
            os.chmod(key, 0o600)
            base = {"IRIS_MEMORY_ANTHROPIC_KEY_FILE": str(key)}
            for flag in (None, "", "0", "true", "yes", "2"):
                env = (
                    dict(base)
                    if flag is None
                    else {**base, "IRIS_MEMORY_REMOTE_MODEL": flag}
                )
                self.assertIsInstance(default_client(env), QueueClient, flag)

    def test_queue_when_there_is_no_key_file_and_env_overrides(self):
        env = {
            "IRIS_MEMORY_ANTHROPIC_KEY_FILE": "/nonexistent/key",
            "IRIS_MEMORY_MODEL_URL": "http://x/y",
            "IRIS_MEMORY_MODEL": "other",
        }
        self.assertEqual(
            default_client({}).url, "http://127.0.0.1:8099/v1/chat/completions"
        )
        client = default_client(env)
        self.assertIsInstance(client, QueueClient)
        self.assertEqual((client.url, client.model), ("http://x/y", "other"))
        self.assertEqual(
            default_client({"IRIS_MEMORY_ANTHROPIC_KEY_FILE": "/nonexistent"}).model,
            "qwen3.8-27b",
        )


if __name__ == "__main__":
    unittest.main()
