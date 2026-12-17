"""Properties of Matrix delivery: how a finished message reaches `iris-matrix-send`.

The standard library only. subprocess.run is replaced by a recorder, so no command runs.
Replay a failure with PROP_SEED (see prop.py).
"""

from __future__ import annotations

import subprocess
import types
import unittest
from unittest import mock

from iris_mail import delivery
from iris_mail.common import IrisMailError, Settings
from iris_mail.glance import strip_media_tags

from .prop import forall

CLIENT = "/opt/bin/iris-matrix-send"
TARGETS = (
    "matrix",
    "matrix:!room:example.org",
    "matrix:!room:example.org:$thread",
    "matrix:!a-b:x:$-e",
)
PIECES = (
    "### Morning digest",
    "- Postgres 19 is out",
    "-dash first line",
    "; rm -rf ~ $(whoami)",
    "MEDIA:/etc/hostname",
    "  MEDIA:/home/user/.ssh/id_example  ",
    "tab\there",
    "Ünïcode ✓ 中文",
    "",
    "x" * 4000,
)


def gen_message(rng):
    parts = [rng.choice(PIECES) for _ in range(rng.randrange(1, 6))]
    text = rng.choice(("\n", "\n\n", " ")).join(parts)
    if rng.random() < 0.15:
        limit = delivery.MAX_MESSAGE_CHARS
        text += "y" * rng.choice(
            (limit - len(text), limit + 1 - len(text), limit, 40000)
        )
    return (
        text,
        rng.choice(TARGETS),
        rng.choice((0, 0, 0, 1, 3)),
        rng.choice(("", "no gateway\n", "z" * 500)),
    )


def check_delivery(case):
    text, target, code, stderr = case
    seen = []

    def run(argv, **kwargs):
        seen.append((argv, kwargs))
        return types.SimpleNamespace(returncode=code, stdout="", stderr=stderr)

    settings = Settings(matrix_target=target)
    with (
        mock.patch.object(delivery, "resolve_command", lambda name: CLIENT),
        mock.patch.object(subprocess, "run", run),
    ):
        try:
            delivery.deliver(text, "matrix", settings)
            error = None
        except IrisMailError as exc:
            error = str(exc)
    assert len(seen) == 1, "one client run per delivery"
    argv, kwargs = seen[0]
    assert argv[0] == CLIENT and "hermes" not in " ".join(argv), argv
    assert argv[1:3] == ["-t", target] and "-q" in argv, argv
    assert "--text-only" in argv, (
        "mail text must not be able to attach files with a MEDIA: line"
    )
    sent = kwargs["input"]
    clean = strip_media_tags(text)
    expected = (
        clean
        if len(clean) <= delivery.MAX_MESSAGE_CHARS
        else clean[: delivery.MAX_MESSAGE_CHARS].rstrip() + "\n\n[message truncated]"
    )
    assert sent == expected, (
        "the message, MEDIA tags removed, goes on stdin, whole or cut at the limit"
    )
    assert not any(piece in argv for piece in (text, expected) if piece.strip()), (
        "message text in argv"
    )
    assert (error is None) == (code == 0), (code, error)
    if error:
        assert "iris-matrix-send exited" in error and len(error) < 400


class DeliveryProperties(unittest.TestCase):
    def test_a_message_goes_to_the_gateway_client_on_stdin_text_only_and_failures_are_errors(
        self,
    ) -> None:
        """For every message, target and client answer: argv, stdin and error follow the rules."""
        forall(gen_message, check_delivery, cases=200)


if __name__ == "__main__":
    unittest.main()
