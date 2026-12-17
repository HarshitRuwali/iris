"""Matrix delivery goes through `iris-matrix-send` with the message on stdin."""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from unittest import mock

from iris_mail.common import IrisMailError, load_settings
from iris_mail.delivery import MAX_MESSAGE_CHARS, deliver, resolve_command

from .helpers import IsolatedCase, write_stub

RECORD_STUB = """\
printf '%s\\n' "$@" > "$STUB_LOG.argv"
cat > "$STUB_LOG.stdin"
exit ${STUB_EXIT:-0}
"""


class DeliveryTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.stubs = self.tmp / "stubs"
        write_stub(self.stubs, "iris-matrix-send", RECORD_STUB)
        self.stub_path(self.stubs)
        self.log = self.tmp / "hermes-log"
        patcher = mock.patch.dict(os.environ, {"STUB_LOG": str(self.log)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def argv(self) -> list[str]:
        return self.log.with_name("hermes-log.argv").read_text().splitlines()

    def stdin(self) -> str:
        return self.log.with_name("hermes-log.stdin").read_text()

    def test_matrix_uses_iris_matrix_send_with_the_message_on_stdin(self) -> None:
        message = "### Morning\n- Postgres 19 is out\n; rm -rf ~ $(whoami)"
        deliver(message, "matrix", load_settings())
        self.assertEqual(self.argv(), ["-t", "matrix", "--text-only", "-q"])
        self.assertEqual(self.stdin(), message)
        self.assertNotIn(
            "Postgres", " ".join(self.argv()), "message text must not be in argv"
        )

    def test_owner_defaults_to_the_home_room_and_push_is_its_alias(self) -> None:
        for mode in ("owner", "push"):
            deliver("hello", mode, load_settings())
            self.assertEqual(self.argv(), ["-t", "matrix", "--text-only", "-q"])
            self.assertEqual(self.stdin(), "hello")

    def test_owner_target_comes_from_the_environment_as_is(self) -> None:
        for target in ("push", "telegram", "telegram:123", "matrix:!r:x"):
            with mock.patch.dict(os.environ, {"IRIS_OWNER_TARGET": target}):
                deliver("hello", "owner", load_settings())
            self.assertEqual(self.argv(), ["-t", target, "--text-only", "-q"])

    def test_an_invalid_owner_target_is_matrix(self) -> None:
        for bad in ("Push", "a b", "-x", "9"):
            with mock.patch.dict(os.environ, {"IRIS_OWNER_TARGET": bad}):
                deliver("hello", "owner", load_settings())
            self.assertEqual(self.argv(), ["-t", "matrix", "--text-only", "-q"])

    def test_the_jobs_own_target_wins_over_the_owner_target(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"IRIS_OWNER_TARGET": "push", "IRIS_MAIL_MATRIX_TARGET": "matrix:!r:x"},
        ):
            deliver("hello", "owner", load_settings())
        self.assertEqual(self.argv(), ["-t", "matrix:!r:x", "--text-only", "-q"])

    def test_deliver_matrix_ignores_the_owner_target(self) -> None:
        with mock.patch.dict(os.environ, {"IRIS_OWNER_TARGET": "push"}):
            deliver("hello", "matrix", load_settings())
        self.assertEqual(self.argv(), ["-t", "matrix", "--text-only", "-q"])

    def test_target_is_configurable(self) -> None:
        with mock.patch.dict(
            os.environ, {"IRIS_MAIL_MATRIX_TARGET": "matrix:!room:example.org"}
        ):
            deliver("hi", "matrix", load_settings())
        self.assertEqual(
            self.argv(), ["-t", "matrix:!room:example.org", "--text-only", "-q"]
        )

    def test_client_failure_is_an_error_with_its_stderr(self) -> None:
        write_stub(
            self.stubs, "iris-matrix-send", 'echo "no home channel" >&2\nexit 1\n'
        )
        with self.assertRaises(IrisMailError) as ctx:
            deliver("hi", "matrix", load_settings())
        self.assertIn("exited 1", str(ctx.exception))
        self.assertIn("no home channel", str(ctx.exception))

    def test_missing_client_is_a_clear_error(self) -> None:
        with (
            mock.patch.dict(
                os.environ, {"PATH": "/nonexistent", "HOME": str(self.tmp)}
            ),
            self.assertRaises(IrisMailError) as ctx,
        ):
            deliver("hi", "matrix", load_settings())
        self.assertIn("IRIS_MAIL_MATRIX_SEND", str(ctx.exception))

    def test_falls_back_to_dot_local_bin_when_path_is_thin(self) -> None:
        home = self.tmp / "home"
        write_stub(home / ".local" / "bin", "iris-matrix-send", RECORD_STUB)
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent", "HOME": str(home)}):
            self.assertEqual(
                resolve_command("iris-matrix-send"),
                str(home / ".local" / "bin" / "iris-matrix-send"),
            )

    def test_stdout_mode_prints_and_never_runs_the_client(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            deliver("body text", "stdout", load_settings())
        self.assertEqual(out.getvalue(), "body text\n")
        self.assertFalse(self.log.with_name("hermes-log.argv").exists())

    def test_media_tags_never_reach_matrix(self) -> None:
        deliver(
            "Digest\n- file MEDIA:/home/user/Documents/passport-scan.pdf here\n"
            "- media: /etc/passwd\n- bare MEDIA:\nMEDIA:/x",
            "matrix",
            load_settings(),
        )
        sent = self.stdin()
        self.assertNotRegex(sent, r"(?i)media\s*:")
        self.assertIn("Digest", sent)
        self.assertIn("file", sent)

    def test_a_tag_built_by_truncation_free_nesting_is_removed_too(self) -> None:
        deliver("MEMEDIA:DIA:/home/user/x.pdf", "matrix", load_settings())
        self.assertNotRegex(self.stdin(), r"(?i)media\s*:")

    def test_media_tags_are_removed_from_stdout_mode_as_well(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            deliver("a MEDIA:/home/user/x.pdf b", "stdout", load_settings())
        self.assertNotIn("MEDIA", out.getvalue())
        self.assertIn("a", out.getvalue())

    def test_very_long_messages_are_truncated(self) -> None:
        deliver("x" * (MAX_MESSAGE_CHARS + 5000), "matrix", load_settings())
        sent = self.stdin()
        self.assertLessEqual(len(sent), MAX_MESSAGE_CHARS + 40)
        self.assertTrue(sent.endswith("[message truncated]"))
        json.dumps(sent)
