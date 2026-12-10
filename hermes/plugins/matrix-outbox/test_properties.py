"""Properties of the matrix-outbox plugin.

Run: python3 -I hermes/plugins/matrix-outbox/test_properties.py (prop.py explains the seed).
In process only: a fake send, a fake clock, a fake socket exchange. Sockets that exist are
bound in a temporary directory.
"""

import importlib.util
import json
import os
import pathlib
import socket
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


plugin = load("matrix_outbox", "__init__.py")
LIMIT = 256 * 1024


# --- 022484a: a readiness failure never stops the polling ------------------------------

ERRORS = (
    lambda: AttributeError("no _gateway_runner_ref"),
    lambda: ImportError("half started"),
    lambda: RuntimeError("boom"),
    lambda: KeyError("x"),
    lambda: OSError("io"),
)


class FakeTime:
    """A clock that only moves when the code sleeps."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def gen_readiness(rng):
    wait = rng.randrange(0, 9)
    steps = []
    for _ in range(rng.randrange(1, 14)):
        steps.append(rng.choice((False, False, True, "error", "error", "same-error")))
    return wait, steps


def check_readiness(case):
    wait, steps = case
    clock, calls, raised = FakeTime(), [0], []

    def ready():
        index = min(calls[0], len(steps) - 1)
        calls[0] += 1
        step = steps[index]
        if step == "error":
            raised.append(ERRORS[index % len(ERRORS)]())
            raise raised[-1]
        if step == "same-error":
            raised.append(ERRORS[0]())
            raise raised[-1]
        return step

    log = mock.Mock()
    with (
        mock.patch.object(plugin, "time", clock),
        mock.patch.object(plugin, "_log", log),
    ):
        got = plugin._wait_for_runner(ready, float(wait), 1.0)
    outcome = lambda i: steps[min(i, len(steps) - 1)]
    want = any(outcome(i) is True for i in range(wait + 1))
    assert got == want, f"returned {got}, a ready check within the wait exists: {want}"
    if want:
        first = next(i for i in range(wait + 1) if outcome(i) is True)
        assert calls[0] == first + 1, "polling went on after the runner was ready"
    else:
        assert calls[0] == wait + 1, "polling stopped early"
    kinds = {(type(e).__name__, str(e)) for e in raised}
    failed = [
        c for c in log.warning.call_args_list if "readiness check failed" in c.args[0]
    ]
    assert len(failed) == len(kinds), "one log line per distinct error"
    assert all(isinstance(c.kwargs.get("exc_info"), BaseException) for c in failed)


class ReadinessTest(unittest.TestCase):
    def test_polling_runs_to_the_deadline_whatever_the_check_raises(self):
        """For every outcome script: true iff a check in time passed; errors logged once each."""
        forall(gen_readiness, check_readiness, cases=400)


# --- 95a5e09: posts go through the live gateway, nothing else --------------------------

TARGETS = (
    "matrix",
    "matrix:!room:example.org",
    "matrix:!room:example.org:$t1",
    "matrix:",
)
BAD_TARGETS = ("", "matrixx", "telegram:1", "Matrix", " matrix", 5, None, ["matrix"])
MESSAGES = ("hi", "MEDIA:/tmp/a.png\nhello", "-dash", "x" * 50, "é中" * 20)
BLANK = ("", " ", "\n\t ", 5, None, ["x"])
SEND_REPLIES = (
    json.dumps({"success": True, "message_id": "$e"}),
    {"success": True},
    json.dumps({"error": "refused"}),
    "not json",
    RuntimeError("adapter exploded"),
)


def gen_request(rng):
    kind = rng.choice(("send", "send", "send", "ping", "junk", "huge", "bad-fields"))
    if kind == "junk":
        raw = rng.choice((b"{nope", b"[1]", b"\xff\xfe", b"", b"null", b'"matrix"'))
    elif kind == "huge":
        body = {"target": "matrix", "message": "y" * (LIMIT + rng.randrange(0, 5))}
        raw = json.dumps(body).encode()
    else:
        body = {"target": rng.choice(TARGETS), "message": rng.choice(MESSAGES)}
        if kind == "bad-fields":
            body[rng.choice(("target", "message"))] = rng.choice(BAD_TARGETS + BLANK)
        if kind == "ping":
            body["type"] = "ping"
        elif rng.random() < 0.2:
            body["type"] = rng.choice((None, "send", 5))
        if rng.random() < 0.5:
            body["text_only"] = rng.choice((True, False, 1, "true", None))
        raw = json.dumps(body).encode()
    return raw, rng.choice(("live", "live", "down", "raises")), rng.choice(SEND_REPLIES)


def reference_send(raw):
    """The request as a small model reads it: None unless it is a sendable request."""
    if len(raw) > LIMIT:
        return None
    try:
        req = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(req, dict) or req.get("type") == "ping":
        return None
    target, message = req.get("target"), req.get("message")
    if not isinstance(target, str) or not (
        target == "matrix" or target.startswith("matrix:")
    ):
        return None
    if not isinstance(message, str) or not message.strip():
        return None
    args = {"action": "send", "target": target, "message": message}
    if req.get("text_only") is True:
        args["text_only"] = True
    return args


def check_outbox(case):
    raw, liveness, send_reply = case
    calls = []

    def send(tool, args):
        calls.append((tool, args))
        if isinstance(send_reply, Exception):
            raise send_reply
        return send_reply

    def live():
        if liveness == "raises":
            raise RuntimeError("cannot tell")
        return liveness == "live"

    outbox = plugin.Outbox(send, live=live)
    with mock.patch.object(plugin, "_log"):
        reply = outbox.handle(raw)
    assert isinstance(reply, dict) and isinstance(reply.get("ok"), bool), reply
    expected = reference_send(raw)
    is_ping = '"type": "ping"' in raw.decode("utf-8", "ignore") and expected is None
    if expected is None or liveness != "live":
        assert not calls, f"sent without a sendable request and a live adapter: {calls}"
        if is_ping and len(raw) <= LIMIT:
            assert reply["ok"] == (liveness == "live")
        elif expected is not None:
            assert reply["ok"] is False and "not connected" in reply["error"]
        return
    assert calls == [("send_message", expected)], calls
    good = not isinstance(send_reply, Exception) and send_reply != "not json"
    good = good and "error" not in (
        json.loads(send_reply) if isinstance(send_reply, str) and good else send_reply
    )
    assert reply["ok"] == good, (reply, send_reply)


class OutboxRequestTest(unittest.TestCase):
    def test_a_send_happens_only_for_a_sendable_request_on_a_live_adapter(self):
        """For every request bytes, liveness and sender reply: never raises, never sends else."""
        forall(gen_request, check_outbox, cases=500)


def gen_socket_state(rng):
    return rng.choice(("none", "file", "dead", "live")), rng.choice(
        ("s", "a b", "-x", "q.sock")
    )


def check_stale_socket(case):
    state, name = case
    with tempfile.TemporaryDirectory(prefix="mo") as tmp:
        path = os.path.join(tmp, name)
        holder = None
        if state == "file":
            pathlib.Path(path).write_text("not a socket")
        elif state in ("dead", "live"):
            holder = socket.socket(socket.AF_UNIX)  # nosafe: SAFE401
            holder.bind(path)
            if state == "live":
                holder.listen(1)
            else:
                holder.close()
        try:
            with mock.patch.object(plugin, "_log"):
                try:
                    plugin.clear_stale_socket(path)
                    raised = False
                except FileExistsError:
                    raised = True
            assert raised == (state in ("file", "live")), (state, raised)
            assert os.path.lexists(path) == (state in ("file", "live"))
        finally:
            if holder is not None and state == "live":
                holder.close()


class StaleSocketTest(unittest.TestCase):
    def test_only_a_dead_socket_is_replaced_never_a_file_or_a_live_server(self):
        """For every state of the socket path: a live server and a file are left alone."""
        forall(gen_socket_state, check_stale_socket, cases=80)

    def test_the_socket_is_owner_only_whatever_the_umask(self):
        def check(umask):
            with tempfile.TemporaryDirectory(prefix="mo") as tmp:
                path = os.path.join(tmp, "o.sock")
                old = os.umask(umask)
                try:
                    server = plugin.OutboxServer(path, plugin.Outbox(lambda *a: {}))
                finally:
                    os.umask(old)
                try:
                    assert os.stat(path).st_mode & 0o777 == 0o600, oct(umask)
                finally:
                    server.server_close()

        forall(
            lambda rng: rng.choice((0, 0o002, 0o022, 0o027, 0o077, 0o177, 0o7)),
            check,
            cases=30,
        )


if __name__ == "__main__":
    unittest.main()
