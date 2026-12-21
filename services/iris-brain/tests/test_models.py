"""Run: python3 -I services/iris-brain/tests/test_models.py (from the repo root).

The model clients and their settings: the request each sends (url, model, reasoning off for
the local one, the cache marker and key header for Anthropic), that a key never appears in an
error, that a key file others can read is refused, the order and the missing-key rule.
A fake opener: no network."""

import io
import json
import pathlib
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from loader import brain

models = brain.models
SECRET = "sk-ant-test-0123456789"


class FakeReply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Opener:
    def __init__(self, payload=None, error=None):
        self.payload, self.error, self.requests = payload, error, []

    def __call__(self, request, timeout):
        self.requests.append((request, timeout))
        if self.error:
            raise self.error
        return FakeReply(json.dumps(self.payload).encode())


def key_file(mode=0o600, text=SECRET):
    path = pathlib.Path(tempfile.mkdtemp()) / "anthropic.key"
    path.write_text(text + "\n")
    path.chmod(mode)
    return str(path)


LOCAL_OK = {"choices": [{"message": {"content": '{"agent": "x"}'}}]}
ANTH_OK = {"content": [{"type": "text", "text": '{"agent": "x"}'}]}


class Local(unittest.TestCase):
    def test_the_request(self):
        opener = Opener(LOCAL_OK)
        client = models.LocalClient(opener=opener)
        self.assertEqual(client.complete("SYS", "USER", 0.9), '{"agent": "x"}')
        request, timeout = opener.requests[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8099/v1/chat/completions")
        self.assertEqual(timeout, 0.9)
        body = json.loads(request.data)
        self.assertEqual(body["model"], "qwen3.8-27b")
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertIs(body["stream"], False)
        self.assertEqual(
            body["messages"],
            [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USER"}],
        )

    def test_failures_are_model_errors(self):
        for error in (
            urllib.error.URLError("refused"),
            TimeoutError(),
            urllib.error.HTTPError("u", 503, "x", {}, None),
        ):
            with self.assertRaises(models.ModelError):
                models.LocalClient(opener=Opener(error=error)).complete("s", "u", 1)
        for payload in (
            {},
            {"choices": []},
            {"choices": [{"message": {"content": 5}}]},
        ):
            with self.assertRaises(models.ModelError):
                models.LocalClient(opener=Opener(payload)).complete("s", "u", 1)


class Anthropic(unittest.TestCase):
    def test_the_request(self):
        opener = Opener(ANTH_OK)
        client = models.AnthropicClient(key_file(), opener=opener)
        self.assertEqual(client.complete("SYS", "USER", 1.2), '{"agent": "x"}')
        request, _ = opener.requests[0]
        self.assertEqual(request.full_url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(request.get_header("X-api-key"), SECRET)
        self.assertEqual(request.get_header("Anthropic-version"), "2023-06-01")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "claude-haiku-5-5")
        self.assertEqual(body["system"][0]["text"], "SYS")
        self.assertEqual(body["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(body["messages"], [{"role": "user", "content": "USER"}])
        self.assertNotIn(SECRET, request.data.decode(), "the key went into the body")

    def test_a_key_never_appears_in_an_error(self):
        for error in (
            urllib.error.HTTPError("https://x", 401, f"bad key {SECRET}", {}, None),
            urllib.error.URLError(f"failed with {SECRET}"),
        ):
            client = models.AnthropicClient(key_file(), opener=Opener(error=error))
            with self.assertRaises(models.ModelError) as caught:
                client.complete("s", "u", 1)
            self.assertNotIn(SECRET, str(caught.exception))
            self.assertNotIn(SECRET, repr(caught.exception))

    def test_a_key_file_others_can_read_is_refused(self):
        for mode in (0o644, 0o640, 0o604):
            client = models.AnthropicClient(key_file(mode), opener=Opener(ANTH_OK))
            with self.assertRaises(models.ModelError) as caught:
                client.complete("s", "u", 1)
            self.assertEqual(str(caught.exception), "key file is not private")

    def test_a_missing_or_empty_key_file(self):
        missing = models.AnthropicClient("/nonexistent/key", opener=Opener(ANTH_OK))
        with self.assertRaises(models.ModelError):
            missing.complete("s", "u", 1)
        empty = models.AnthropicClient(key_file(text=""), opener=Opener(ANTH_OK))
        with self.assertRaises(models.ModelError):
            empty.complete("s", "u", 1)

    def test_bad_replies(self):
        for payload in (
            {},
            {"content": []},
            {"content": [{"type": "tool_use"}]},
            {"content": 5},
        ):
            with self.assertRaises(models.ModelError):
                models.AnthropicClient(key_file(), opener=Opener(payload)).complete(
                    "s", "u", 1
                )


class Settings(unittest.TestCase):
    def test_defaults(self):
        s = models.Settings({"HOME": "/h"})
        self.assertEqual(s.models, ["local", "anthropic"])
        self.assertEqual((s.budget_s, s.local_s, s.break_s), (1.5, 1.0, 60.0))
        self.assertEqual(s.key_file, "/h/.config/iris/anthropic.key")
        self.assertEqual(
            (s.local_model, s.anthropic_model), ("qwen3.8-27b", "claude-haiku-5-5")
        )

    def test_overrides_and_bad_numbers(self):
        s = models.Settings(
            {
                "IRIS_BRAIN_MODELS": " anthropic , local ",
                "IRIS_BRAIN_BUDGET_S": "2.5",
                "IRIS_BRAIN_LOCAL_S": "nope",
                "IRIS_BRAIN_BREAK_S": "-3",
                "IRIS_BRAIN_KEY_FILE": "/k",
            }
        )
        self.assertEqual(s.models, ["anthropic", "local"])
        self.assertEqual((s.budget_s, s.local_s, s.break_s), (2.5, 1.0, 60.0))
        self.assertEqual(s.key_file, "/k")

    def test_local_url_follows_the_fast_tier_unless_set(self):
        fast = "http://fast.example:1/v1/chat/completions"
        own = "http://brain.example:2/v1/chat/completions"
        self.assertEqual(models.Settings({}).local_url, models.LOCAL_URL)
        self.assertEqual(models.Settings({"IRIS_FAST_URL": fast}).local_url, fast)
        self.assertEqual(
            models.Settings(
                {"IRIS_FAST_URL": fast, "IRIS_BRAIN_LOCAL_URL": own}
            ).local_url,
            own,
        )

    def test_clients_follow_the_order_and_skip_anthropic_without_a_key(self):
        have = key_file()
        names = lambda env: [c.name for c in models.build_clients(models.Settings(env))]
        self.assertEqual(
            names({"IRIS_BRAIN_KEY_FILE": have}), ["qwen3.8-27b", "claude-haiku-5-5"]
        )
        self.assertEqual(
            names(
                {"IRIS_BRAIN_KEY_FILE": have, "IRIS_BRAIN_MODELS": "anthropic,local"}
            ),
            ["claude-haiku-5-5", "qwen3.8-27b"],
        )
        self.assertEqual(
            names({"IRIS_BRAIN_KEY_FILE": "/nonexistent"}), ["qwen3.8-27b"]
        )
        self.assertEqual(names({"IRIS_BRAIN_MODELS": "bogus"}), [])
        local = models.build_clients(models.Settings({"IRIS_BRAIN_LOCAL_S": "0.7"}))[0]
        self.assertEqual(local.cap_s, 0.7)


if __name__ == "__main__":
    unittest.main()
