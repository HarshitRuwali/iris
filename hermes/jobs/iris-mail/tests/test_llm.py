"""The OpenAI-compatible client and the settings that drive it."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from unittest import mock

from iris_mail import llm
from iris_mail.common import (
    IrisMailError,
    llm_host_is_local,
    load_settings,
    parse_since,
)
from iris_mail.llm import LLMError, chat

from .helpers import JOB_DIR, FakeLLM, FakeServer, IsolatedCase, Reply, chat_reply


class SettingsTests(IsolatedCase):
    def test_defaults_point_at_the_local_model_with_thinking_off(self) -> None:
        settings = load_settings()
        self.assertEqual(settings.llm_base_url, "http://127.0.0.1:8099/v1")
        self.assertEqual(settings.llm_model, "qwen3.8-27b")
        self.assertEqual(settings.llm_extra_body, {"reasoning_effort": "none"})
        self.assertEqual(settings.llm_api_key, "")
        self.assertEqual(settings.matrix_target, "")
        self.assertEqual(settings.owner_target, "matrix")
        self.assertEqual(settings.reminders_list, "Iris")

    def test_precedence_is_flag_then_env_then_file_then_default(self) -> None:
        self.write_config_file(
            "config.json",
            json.dumps(
                {"llm": {"model": "from-file", "base_url": "http://file.local/v1"}}
            ),
        )
        self.assertEqual(load_settings().llm_model, "from-file")
        with mock.patch.dict(os.environ, {"IRIS_MAIL_LLM_MODEL": "from-env"}):
            self.assertEqual(load_settings().llm_model, "from-env")
            self.assertEqual(
                load_settings({"llm_model": "from-flag"}).llm_model, "from-flag"
            )
            self.assertEqual(load_settings().llm_base_url, "http://file.local/v1")

    def test_extra_body_is_configurable(self) -> None:
        self.write_config_file(
            "config.json",
            json.dumps(
                {"llm": {"extra_body": {"reasoning_effort": "low", "top_k": 20}}}
            ),
        )
        self.assertEqual(
            load_settings().llm_extra_body, {"reasoning_effort": "low", "top_k": 20}
        )

    def test_bad_settings_are_rejected(self) -> None:
        with self.assertRaises(IrisMailError):
            load_settings({"llm_base_url": "ftp://x"})
        self.write_config_file("config.json", "[1]")
        with self.assertRaises(IrisMailError):
            load_settings()

    def test_mail_content_only_goes_to_local_model_endpoints_by_default(self) -> None:
        local = [
            "http://100.64.0.2:8099/v1",
            "http://10.0.0.22:8080/v1",
            "http://127.0.0.1:8080/v1",
            "http://localhost:1234/v1",
            "http://deskbox.example.ts.net/v1",
            "http://aibox/v1",
            "http://aibox.local/v1",
            "http://[::1]:8080/v1",
        ]
        remote = [
            "https://api.openai.com/v1",
            "https://api.anthropic.com/v1",
            "http://8.8.8.8/v1",
            "https://example.com/v1",
            "https://models.example.ts.net.evil.example/v1",
        ]
        for url in local:
            with self.subTest(url=url):
                self.assertEqual(load_settings({"llm_base_url": url}).llm_base_url, url)
        for url in remote:
            with self.subTest(url=url), self.assertRaises(IrisMailError) as ctx:
                load_settings({"llm_base_url": url})
            self.assertIn("non-local", str(ctx.exception))

    def test_a_remote_endpoint_needs_an_explicit_opt_in(self) -> None:
        url = "https://api.example.com/v1"
        with mock.patch.dict(os.environ, {"IRIS_MAIL_ALLOW_REMOTE_LLM": "1"}):
            self.assertEqual(load_settings({"llm_base_url": url}).llm_base_url, url)
        self.write_config_file(
            "config.json", json.dumps({"llm": {"base_url": url, "allow_remote": True}})
        )
        self.assertTrue(load_settings().allow_remote_llm)
        self.write_config_file("config.json", json.dumps({"llm": {"base_url": url}}))
        with self.assertRaises(IrisMailError):
            load_settings()

    def test_legacy_numeric_hosts_are_judged_by_the_address_they_denote(self) -> None:
        public = (
            "http://134744072/v1",
            "http://0x08080808/v1",
            "http://8.8.2056/v1",
            "http://[2001:4860:4860::8888]/v1",
        )
        for url in public:
            with self.subTest(url=url):
                self.assert_refused(url)
        for url in (
            "http://2130706433/v1",
            "http://0x7f000001/v1",
            "http://10.1.2.3/v1",
        ):
            with self.subTest(url=url):
                self.assertTrue(llm_host_is_local(url))

    def assert_refused(self, url: str) -> None:
        self.assertFalse(llm_host_is_local(url))
        with self.assertRaises(IrisMailError):
            load_settings({"llm_base_url": url})

    def test_the_default_endpoint_is_local(self) -> None:
        self.assertTrue(llm_host_is_local(load_settings().llm_base_url))

    def test_api_key_never_appears_in_repr(self) -> None:
        self.assertNotIn("sekrit", repr(load_settings({"llm_api_key": "sekrit"})))

    def test_parse_since(self) -> None:
        self.assertEqual(parse_since("1d").total_seconds(), 86400)
        self.assertEqual(parse_since("6h").total_seconds(), 6 * 3600)
        self.assertEqual(parse_since("2w").days, 14)
        self.assertIsNone(parse_since("all"))
        for bad in ("", "0d", "d", "1y", "-1d", "1.5d"):
            with self.subTest(bad=bad), self.assertRaises(IrisMailError):
                parse_since(bad)


class ChatTests(IsolatedCase):
    def settings(self, server: FakeLLM, **overrides: object):
        return load_settings({"llm_base_url": server.url + "/v1", **overrides})

    def test_request_follows_the_hermes_auxiliary_convention(self) -> None:
        with FakeLLM(["hello"]) as server:
            reply = chat(self.settings(server), "SYSTEM", "USER", max_tokens=321)
            request = server.chat_calls()[0]
        body = request.json()
        self.assertEqual(request.path, "/v1/chat/completions")
        self.assertEqual(reply.text, "hello")
        self.assertEqual(body["model"], "qwen3.8-27b")
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(body["max_tokens"], 321)
        self.assertEqual(
            body["messages"],
            [
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "USER"},
            ],
        )
        self.assertNotIn("authorization", request.headers)

    def test_api_key_goes_in_the_header_only(self) -> None:
        with FakeLLM(["ok"]) as server:
            chat(self.settings(server, llm_api_key="sekrit"), "s", "u", 10)
            request = server.chat_calls()[0]
        self.assertEqual(request.headers["authorization"], "Bearer sekrit")
        self.assertNotIn(b"sekrit", request.body)

    def test_reasoning_blocks_are_stripped(self) -> None:
        with FakeLLM(["<think>private plan</think>\nAnswer"]) as server:
            self.assertEqual(chat(self.settings(server), "s", "u", 10).text, "Answer")

    def test_finish_reason_is_reported(self) -> None:
        with FakeLLM([chat_reply("cut", finish="length")]) as server:
            self.assertEqual(
                chat(self.settings(server), "s", "u", 10).finish_reason, "length"
            )

    def test_server_errors_are_retried_client_errors_are_not(self) -> None:
        with (
            mock.patch.object(llm, "_sleep"),
            FakeLLM([Reply(503, {}), "fine"]) as server,
        ):
            self.assertEqual(chat(self.settings(server), "s", "u", 10).text, "fine")
            self.assertEqual(len(server.requests), 2)
        with (
            mock.patch.object(llm, "_sleep"),
            FakeLLM([Reply(400, {"error": "bad"})]) as server,
        ):
            with self.assertRaises(LLMError):
                chat(self.settings(server), "s", "u", 10)
            self.assertEqual(len(server.requests), 1)

    def test_gives_up_after_the_retry_budget(self) -> None:
        with mock.patch.object(llm, "_sleep"), FakeLLM([Reply(502, {})]) as server:
            with self.assertRaises(LLMError):
                chat(self.settings(server), "s", "u", 10, retries=2)
            self.assertEqual(len(server.requests), 3)

    def test_unusable_replies_raise(self) -> None:
        bodies = [
            {},
            {"choices": []},
            {"choices": [{"message": {"content": ""}}]},
            {"choices": [{"message": {"content": None}}]},
            "not json at all",
        ]
        for body in bodies:
            with self.subTest(body=body):
                self.assert_unusable(body)

    def assert_unusable(self, body: object) -> None:
        server = self.serve(FakeLLM([Reply(200, body)]))
        with self.assertRaises(LLMError):
            chat(self.settings(server), "s", "u", 10)

    def test_a_local_looking_name_that_resolves_to_a_public_address_is_refused_before_sending(
        self,
    ) -> None:
        settings = load_settings({"llm_base_url": "http://aibox/v1"})
        settings.llm_timeout = (
            1  # if the guard were missing, the connection would simply time out
        )
        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 80))]
        with (
            mock.patch.object(socket, "getaddrinfo", return_value=public),
            self.assertRaises(LLMError) as ctx,
        ):
            chat(settings, "s", "u", 10, retries=0)
        self.assertIn("public address", str(ctx.exception))

    def test_the_allow_remote_opt_in_skips_the_resolution_check(self) -> None:
        settings = load_settings(
            {"llm_base_url": "http://aibox/v1", "allow_remote_llm": True}
        )
        with mock.patch.object(
            socket, "getaddrinfo", side_effect=AssertionError("resolved")
        ):
            llm.check_destination(settings)

    def test_environment_proxies_are_never_used_for_mail_content(self) -> None:
        proxy = self.serve(FakeServer(lambda r: Reply(200, {})))
        server = self.serve(FakeLLM(["direct"]))
        # A fresh interpreter, because the opener reads the environment when the module loads.
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from iris_mail.common import load_settings; from iris_mail import llm; "
            "print(llm.chat(load_settings({'llm_base_url': sys.argv[2]}), 's', 'u', 10).text)"
        )
        env = {
            **os.environ,
            "http_proxy": proxy.url,
            "HTTP_PROXY": proxy.url,
            "no_proxy": "",
            "NO_PROXY": "",
        }
        result = subprocess.run(
            [sys.executable, "-c", code, str(JOB_DIR), server.url + "/v1"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.stdout.strip(), "direct", result.stderr)
        self.assertEqual(proxy.requests, [], "the request went through the proxy")
        self.assertEqual(len(server.chat_calls()), 1)

    def test_unreachable_endpoint_raises_llm_error(self) -> None:
        with mock.patch.object(llm, "_sleep"), self.assertRaises(LLMError):
            chat(
                load_settings({"llm_base_url": "http://127.0.0.1:9/v1"}),
                "s",
                "u",
                10,
                retries=0,
            )
