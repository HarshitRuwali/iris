"""Stand-ins for the tests: no real lamp, player, network or model is ever reached."""

import datetime
import pathlib
import subprocess
import tempfile

from loader import brain

NOW = datetime.datetime(2026, 11, 26, 21, 40, 15)  # noqa: DTZ001  # a Thursday, local time


class FakeRunner:
    """Replaces subprocess.run: records each command line and answers from `replies`
    (a CompletedProcess, or an exception to raise), the last one repeating."""

    def __init__(self, *replies):
        self.replies = list(replies) or [done()]
        self.cmds = []
        self.kwargs = []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(list(cmd))
        self.kwargs.append(kwargs)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply


def done(out="", err="", code=0):
    return subprocess.CompletedProcess([], code, out, err)


def make_ctx(runner=None, now=NOW, env=None, data_dir=None, **kw):
    """A Context with a fake runner, a fixed clock and a throwaway home."""
    home = pathlib.Path(tempfile.mkdtemp(prefix="iris-brain-test-"))
    return brain.Context(
        runner=runner or FakeRunner(),
        now=lambda: now,
        env=env if env is not None else {},
        home=home,
        data_dir=data_dir,
        **kw,
    )


class FakeClient:
    """A model client: answers with `replies` in turn (a str, or ModelError to raise)."""

    def __init__(self, *replies, name="fake-model", cap_s=None):
        self.replies, self.name, self.cap_s = list(replies), name, cap_s
        self.down_until = 0.0
        self.calls = []

    def complete(self, system, user, timeout):
        self.calls.append((system, user, timeout))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply


class Note:
    def __init__(self, description, body):
        self.description, self.body = description, body


class FakeMemory:
    def __init__(self, profile="", notes=(), boom=False, delay=0.0):
        self._profile, self._notes, self.boom, self.delay = profile, notes, boom, delay
        self.queries = []

    def profile(self):
        if self.boom:
            raise RuntimeError("memory down")
        return self._profile

    def recall(self, query, k):
        import time

        time.sleep(self.delay)
        self.queries.append((query, k))
        return list(self._notes)[:k]


class FakeIntents:
    """The relay's iris_intents.match, for the tests that need only the call."""

    def __init__(self, table=None):
        self.table = table or {}
        self.asked = []

    def match(self, text, origin="wake"):
        self.asked.append((text, origin))
        name = self.table.get(text)
        if name is None:
            return None
        return type("Intent", (), {"name": name, "args": {}, "text": text})()
