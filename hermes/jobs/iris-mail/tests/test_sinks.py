"""Reminders over ssh: quoting, retries, queue bookkeeping."""

from __future__ import annotations

import fcntl
import io
import json
import os
import shlex
import unittest
from contextlib import redirect_stderr
from typing import ClassVar
from unittest import mock

from iris_mail import cli
from iris_mail.common import IrisMailError, load_settings
from iris_mail.sinks import (
    SinkError,
    drain_queue,
    push_reminder,
    remindctl_args,
    settle,
    ssh_argv,
    validate_host,
)
from iris_mail.state import append_queue, delivered_path, queue_path, read_queue

from .helpers import IsolatedCase, write_stub

# Behaves like sshd: runs the single remote command string through a shell.
SSH_STUB = """\
n=0
for a in "$@"; do n=$((n+1)); printf '%s\\n' "$a"; done > "$STUB_DIR/ssh.argv.$$"
cat "$STUB_DIR/ssh.argv.$$" >> "$STUB_DIR/ssh.all"
echo "--" >> "$STUB_DIR/ssh.all"
if [ -n "$STUB_SSH_EXIT" ]; then echo "boom from ssh" >&2; exit "$STUB_SSH_EXIT"; fi
eval "remote=\\${$n}"
exec sh -c "$remote"
"""

REMINDCTL_STUB = """\
{ for a in "$@"; do printf '%s\\0' "$a"; done; printf '\\n'; } >> "$STUB_DIR/remindctl.calls"
"""


def calls(path):
    """remindctl calls recorded by the stub, as lists of arguments."""
    if not path.exists():
        return []
    rows = path.read_bytes().split(b"\n")
    return [[a.decode() for a in row.split(b"\0") if a] for row in rows if row]


class SinkCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.stubs = self.tmp / "stubs"
        write_stub(self.stubs, "ssh", SSH_STUB)
        write_stub(self.stubs, "remindctl", REMINDCTL_STUB)
        self.stub_path(self.stubs)
        patcher = mock.patch.dict(
            os.environ, {"STUB_DIR": str(self.stubs), "IRIS_MAIL_REMINDERS_HOST": "mac"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cwd = self.tmp / "cwd"
        self.cwd.mkdir()
        old = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, old)

    def settings(self):
        return load_settings()

    def received(self):
        return calls(self.stubs / "remindctl.calls")


class ArgvTests(SinkCase):
    def test_ssh_argv_is_a_list_ending_in_one_quoted_remote_command(self) -> None:
        argv = ssh_argv("mac", ["remindctl", "add", "--title", "Pay bill; rm -rf ~"])
        self.assertEqual(
            argv[:6], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "--"]
        )
        self.assertEqual(argv[6], "mac")
        self.assertEqual(len(argv), 8)
        self.assertEqual(
            shlex.split(argv[7]), ["remindctl", "add", "--title", "Pay bill; rm -rf ~"]
        )

    def test_remindctl_args_use_the_documented_flags(self) -> None:
        args = remindctl_args(
            {"title": "Pay bill", "due": "2026-10-20"}, self.settings()
        )
        self.assertEqual(
            args,
            [
                "remindctl",
                "add",
                "--title",
                "Pay bill",
                "--list",
                "Iris",
                "--due",
                "2026-10-20",
            ],
        )
        self.assertNotIn(
            "--due", remindctl_args({"title": "Pay bill", "due": None}, self.settings())
        )
        self.assertNotIn(
            "--due",
            remindctl_args(
                {"title": "Pay bill", "due": "tomorrow; ls"}, self.settings()
            ),
        )

    def test_list_and_command_are_configurable(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "IRIS_MAIL_REMINDERS_LIST": "Mail",
                "IRIS_MAIL_REMINDCTL": "/opt/homebrew/bin/remindctl",
            },
        ):
            args = remindctl_args({"title": "x"}, load_settings())
        self.assertEqual(args[0], "/opt/homebrew/bin/remindctl")
        self.assertEqual(args[args.index("--list") + 1], "Mail")

    def test_hosts_cannot_smuggle_ssh_options(self) -> None:
        for bad in (
            "-oProxyCommand=touch /tmp/pwn",
            "-J evil",
            "a b",
            "host;ls",
            "",
            "$(id)",
            "host\nname",
        ):
            with self.subTest(host=bad), self.assertRaises(IrisMailError):
                validate_host(bad)
        for good in (
            "mac",
            "mac.local",
            "harshit@100.64.0.9",
            "mac-mini.tail1234.ts.net",
            "user@host:22",
        ):
            self.assertEqual(validate_host(good), good)

    def test_an_empty_title_is_refused(self) -> None:
        with self.assertRaises(SinkError):
            remindctl_args({"title": "  --  "}, self.settings())


class InjectionTests(SinkCase):
    TITLES: ClassVar[list[str]] = [
        "x; touch PWNED",
        "$(touch PWNED)",
        "`touch PWNED`",
        "a' ; touch PWNED ; echo '",
        'say "hi" && touch PWNED',
        "back\\slash and *glob* ?",
        "multi\nline; touch PWNED",
        "--list Evil",
        "tab\tseparated | cat",
    ]

    def test_titles_reach_remindctl_as_one_literal_argument(self) -> None:
        for title in self.TITLES:
            with self.subTest(title=title):
                (self.stubs / "remindctl.calls").unlink(missing_ok=True)
                push_reminder({"title": title, "due": "2026-10-20"}, self.settings())
                expected = " ".join(title.split()).lstrip("-").strip()
                self.assertEqual(
                    self.received(),
                    [
                        [
                            "add",
                            "--title",
                            expected,
                            "--list",
                            "Iris",
                            "--due",
                            "2026-10-20",
                        ]
                    ],
                )
                self.assertFalse(
                    (self.cwd / "PWNED").exists(), "shell injection executed"
                )

    def test_ssh_itself_receives_the_expected_argv(self) -> None:
        push_reminder({"title": "Pay bill", "due": None}, self.settings())
        argv = (self.stubs / "ssh.all").read_text().splitlines()
        self.assertEqual(
            argv[:6], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "--", "mac"]
        )
        self.assertEqual(
            shlex.split(argv[6]),
            ["remindctl", "add", "--title", "Pay bill", "--list", "Iris"],
        )


class DrainTests(SinkCase):
    def items(self, count: int) -> list[dict]:
        return [
            {
                "title": f"Task {i}",
                "due": None,
                "notes": "",
                "source_id": "m",
                "priority": "high",
            }
            for i in range(count)
        ]

    def test_success_removes_entries_from_the_queue(self) -> None:
        append_queue(self.items(2))
        result = drain_queue(self.settings())
        self.assertEqual((result.delivered, result.failed, result.remaining), (2, 0, 0))
        self.assertEqual(read_queue(), [])
        self.assertEqual([c[2] for c in self.received()], ["Task 0", "Task 1"])

    def test_failure_keeps_items_queued_with_the_error(self) -> None:
        append_queue(self.items(2))
        with mock.patch.dict(os.environ, {"STUB_SSH_EXIT": "1"}):
            result = drain_queue(self.settings())
        self.assertEqual((result.delivered, result.failed, result.remaining), (0, 2, 2))
        entries = read_queue()
        self.assertEqual([e["attempts"] for e in entries], [1, 1])
        self.assertIn("exited 1", entries[0]["last_error"])
        self.assertIn("boom from ssh", entries[0]["last_error"])
        again = drain_queue(self.settings())
        self.assertEqual((again.delivered, again.remaining), (2, 0))

    def test_connection_failure_stops_the_run_early(self) -> None:
        append_queue(self.items(3))
        with mock.patch.dict(os.environ, {"STUB_SSH_EXIT": "255"}):
            result = drain_queue(self.settings())
        self.assertEqual((result.failed, result.remaining), (1, 3))
        self.assertEqual(
            [e["attempts"] for e in read_queue()],
            [1, 0, 0],
            "only the first entry was tried",
        )

    def test_entries_added_during_a_drain_are_not_lost(self) -> None:
        append_queue(self.items(1))
        original = push_reminder

        def push_and_append(item: dict, settings) -> None:
            original(item, settings)
            append_queue(
                [
                    {
                        "title": "late arrival",
                        "due": None,
                        "notes": "",
                        "source_id": "m",
                        "priority": "low",
                    }
                ]
            )

        with mock.patch("iris_mail.sinks.push_reminder", push_and_append):
            drain_queue(self.settings())
        self.assertEqual([e["title"] for e in read_queue()], ["late arrival"])

    def test_two_drains_cannot_run_at_once(self) -> None:
        append_queue(self.items(1))
        with (self.state_dir / "drain.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(IrisMailError):
                drain_queue(self.settings())
        self.assertEqual(self.received(), [])

    def test_drain_needs_a_host(self) -> None:
        append_queue(self.items(1))
        with (
            mock.patch.dict(os.environ, {"IRIS_MAIL_REMINDERS_HOST": ""}),
            self.assertRaises(IrisMailError),
        ):
            drain_queue(load_settings())
        self.assertEqual(len(read_queue()), 1)

    def test_queue_file_is_private_and_tolerates_a_bad_line(self) -> None:
        append_queue(self.items(1))
        self.assertEqual(self.mode(queue_path()), 0o600)
        with queue_path().open("a") as handle:
            handle.write("{not json\n")
        self.assertEqual(len(read_queue()), 1)

    def test_settle_reports_by_sink(self) -> None:
        none = settle("none", self.settings())
        self.assertEqual((none.delivered, none.failed, none.remaining), (0, 0, 0))
        append_queue(self.items(2))
        queued = settle("queue", self.settings())
        self.assertEqual((queued.delivered, queued.remaining), (0, 2))
        pushed = settle("remindctl-ssh", self.settings())
        self.assertEqual((pushed.delivered, pushed.failed, pushed.remaining), (2, 0, 0))

    def test_delivered_entries_move_to_the_delivered_file(self) -> None:
        append_queue(self.items(2))
        drain_queue(self.settings())
        delivered = [
            json.loads(line) for line in delivered_path().read_text().splitlines()
        ]
        self.assertEqual([d["title"] for d in delivered], ["Task 0", "Task 1"])
        self.assertEqual({d["delivered_via"] for d in delivered}, {"remindctl-ssh"})
        self.assertEqual(self.mode(delivered_path()), 0o600)

    def test_cli_drain_queue(self) -> None:
        append_queue(self.items(1))
        with mock.patch("builtins.print") as printed:
            self.assertEqual(
                cli.main(
                    ["drain-queue", "--sink", "remindctl-ssh", "--ssh-host", "mac"]
                ),
                0,
            )
        self.assertIn("1 added", printed.call_args[0][0])
        usage = io.StringIO()
        with redirect_stderr(usage), self.assertRaises(SystemExit):
            cli.main(["drain-queue", "--sink", "queue"])
        self.assertIn("invalid choice: 'queue'", usage.getvalue())

    def test_cli_drain_exit_code_reflects_failures(self) -> None:
        append_queue(self.items(1))
        with (
            mock.patch.dict(os.environ, {"STUB_SSH_EXIT": "1"}),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(cli.main(["drain-queue", "--sink", "remindctl-ssh"]), 1)
        self.assertEqual(
            json.loads(queue_path().read_text().splitlines()[0])["attempts"], 1
        )


if __name__ == "__main__":
    unittest.main()
