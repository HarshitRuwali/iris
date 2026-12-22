"""The fast tier on a Claude model: the request the Messages API gets, the text read back, the
key file's rules, and that a local model's path is unchanged.
Run: python3 -I services/iris-voice-relay/tests/test_claude_tier.py (from the repo root)."""

import http.server
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import iris_voice_relay as m

LOCAL = "http://127.0.0.1:8099/v1/chat/completions"
CHAT = {
    "model": "claude-haiku-5-5",
    "stream": True,
    "max_tokens": 200,
    "reasoning_effort": "none",
    "messages": [
        {"role": "system", "content": "You route."},
        {"role": "assistant", "content": "An old reply."},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": ""},
        {"role": "user", "content": "what time is it in Lima"},
    ],
}


def sse(*events):
    return "".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events
    ).encode()


def text(piece):
    return {
        "type": "content_block_delta",
        "delta": {"type": "text_delta", "text": piece},
    }


THINKING = {
    "type": "content_block_delta",
    "delta": {"type": "thinking_delta", "thinking": "hm"},
}


class Claude(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp(prefix="iris-claude-test-")
        self.addCleanup(shutil.rmtree, folder)
        self.key = pathlib.Path(folder, "key")
        self.key.write_text("test-key\n")
        self.key.chmod(0o600)
        env = {
            "IRIS_FAST_MODEL": "claude-haiku-5-5",
            "IRIS_FAST_URL": LOCAL,
            "IRIS_FAST_KEY_FILE": str(self.key),
        }
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("IRIS_FAST", "FAST_KEEPALIVE_S"):
            os.environ.pop(name, None)

    def serve(self, reply):
        """A stand-in for the API; returns the requests it got."""
        got = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers["Content-Length"])
                got.append((dict(self.headers), json.loads(self.rfile.read(size))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/v1/messages"
        patch = mock.patch.object(m.iris_claude, "URL", url)
        patch.start()
        self.addCleanup(patch.stop)
        return got

    def read(self):
        with m.fast_post(m.fast_url(), CHAT, 5) as resp:
            return "".join(m.deltas(resp, time.monotonic() + 5))

    def test_the_text_of_the_stream_is_read_and_nothing_else(self):
        self.serve(
            sse(
                {"type": "message_start", "message": {}},
                {"type": "ping"},
                THINKING,
                text("=> answer\n"),
                text("Noon."),
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                {"type": "message_stop"},
            )
        )
        self.assertEqual(self.read(), "=> answer\nNoon.")

    def test_the_request_is_a_messages_request_with_the_key(self):
        got = self.serve(sse(text("x")))
        self.read()
        headers, body = got[0]
        self.assertEqual(headers["x-api-key"], "test-key")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(body["system"][0]["text"], "You route.")
        self.assertEqual(body["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(
            body["messages"],
            [
                {"role": "user", "content": "hello"},
                {"role": "user", "content": "what time is it in Lima"},
            ],
        )
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual((body["max_tokens"], body["stream"]), (200, True))

    def test_an_error_event_breaks_the_stream(self):
        self.serve(sse(text("Half an"), {"type": "error", "error": {}}))
        with self.assertRaises(OSError):
            self.read()

    def test_a_refusal_has_no_text_so_hermes_gets_the_request(self):
        self.serve(sse({"type": "message_delta", "delta": {"stop_reason": "refusal"}}))
        self.assertEqual(self.read(), "")

    def test_a_key_others_can_read_is_refused_and_never_named(self):
        got = self.serve(sse(text("x")))
        self.key.chmod(0o640)
        with self.assertRaises(OSError) as caught:
            self.read()
        self.assertNotIn("test-key", str(caught.exception))
        self.assertEqual(got, [])

    def test_a_missing_or_empty_key_is_the_tier_failing(self):
        self.key.write_text("\n")
        with self.assertRaises(OSError):
            self.read()
        self.key.unlink()
        with self.assertRaises(OSError):
            self.read()

    def test_no_keepalive_is_paid_for(self):
        os.environ["FAST_KEEPALIVE_S"] = "240"
        self.assertEqual(m.fast_keepalive_s(), 0)
        os.environ["IRIS_FAST_MODEL"] = "qwen3.8-27b"
        self.assertEqual(m.fast_keepalive_s(), 240)

    def test_the_model_name_picks_the_endpoint_and_the_off_switches_hold(self):
        self.assertEqual(m.fast_url(), m.iris_claude.URL)
        with mock.patch.dict(os.environ, {"IRIS_FAST": "0"}):
            self.assertEqual(m.fast_url(), "")
        with mock.patch.dict(os.environ, {"IRIS_FAST_URL": ""}):
            self.assertEqual(m.fast_url(), "")
        os.environ["IRIS_FAST_MODEL"] = "qwen3.8-27b"
        self.assertEqual(m.fast_url(), LOCAL)


if __name__ == "__main__":
    unittest.main()
