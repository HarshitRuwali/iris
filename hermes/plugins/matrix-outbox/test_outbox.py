"""Run: python3 -I hermes/plugins/matrix-outbox/test_outbox.py (from the repo root).

Standard library only; no Hermes. The plugin's `send` is a fake, the sockets live in a
temporary directory, and `hermes` is never run.
"""

import importlib.util
import io
import json
import os
import pathlib
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HERE = pathlib.Path(__file__).parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_serve_forever = socketserver.BaseServer.serve_forever


def _quick_serve_forever(self, poll_interval=0.01):
    """`shutdown()` waits for the serving loop to look at its stop flag, which it does every
    poll_interval: the default 0.5 s made every server these tests stop cost half a second."""
    _serve_forever(self, poll_interval)


socketserver.BaseServer.serve_forever = _quick_serve_forever

plugin = load("matrix_outbox", "__init__.py")
client = load("iris_matrix_send", "iris_matrix_send.py")
CLIENT_FILE = HERE / "iris_matrix_send.py"
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-test-outbox-"))
ROOM = "matrix:!room:example.org:$thread"
failures = 0


def check(ok, what, detail=""):
    global failures
    if not ok:
        failures += 1  # nosafe: SAFE302
        print(f"FAIL: {what} {detail}")  # nosafe: SAFE303


class FakeSend:
    def __init__(self, reply=None, exc=None, delay=0.0):
        self.calls, self.reply, self.exc, self.delay = [], reply, exc, delay

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        time.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.reply if self.reply is not None else json.dumps({"success": True})


def LIVE():  # the gateway's Matrix adapter is connected
    return True


def req(**kw):
    return json.dumps(kw).encode()


def test_rejections_never_send():
    send = FakeSend()
    box = plugin.Outbox(send, live=LIVE)
    bad = {
        "no target": req(message="hi"),
        "other platform": req(target="telegram:1", message="hi"),
        "matrixish": req(target="matrixx", message="hi"),
        "target type": req(target=5, message="hi"),
        "empty": req(target="matrix", message=""),
        "blank": req(target="matrix", message="  \n"),
        "no message": req(target="matrix"),
        "message type": req(target="matrix", message=["x"]),
        "bad json": b"{nope",
        "not an object": b'["matrix"]',
        "not utf-8": b"\xff\xfe",
        "oversize": req(target="matrix", message="x" * plugin.MAX_REQUEST_BYTES),
    }
    for name, raw in bad.items():
        reply = box.handle(raw)
        check(
            reply.get("ok") is False and reply.get("error"), f"{name} is refused", reply
        )
    check(send.calls == [], "nothing was sent for a refused request", send.calls)


def test_dispatch_gets_the_exact_arguments():
    send = FakeSend(reply=json.dumps({"success": True, "message_id": "$e"}))
    box = plugin.Outbox(send, live=LIVE)
    text = "hello\nMEDIA:/tmp/a.wav"
    for target in ("matrix", ROOM):
        reply = box.handle(req(target=target, message=text))
        check(
            reply == {"ok": True, "result": {"success": True, "message_id": "$e"}},
            "ok reply",
            reply,
        )
    want = [
        ("send_message", {"action": "send", "target": t, "message": text})
        for t in ("matrix", ROOM)
    ]
    check(send.calls == want, "send_message arguments", send.calls)


def test_send_errors_give_ok_false():
    box = plugin.Outbox(
        FakeSend(reply=json.dumps({"error": "no such room"})), live=LIVE
    )
    reply = box.handle(req(target="matrix", message="hi"))
    check(reply == {"ok": False, "error": "no such room"}, "error json", reply)
    box = plugin.Outbox(FakeSend(exc=RuntimeError("adapter down")), live=LIVE)
    reply = box.handle(req(target="matrix", message="hi"))
    check(reply["ok"] is False and "adapter down" in reply["error"], "exception", reply)
    box = plugin.Outbox(FakeSend(reply="not json"), live=LIVE)
    check(
        box.handle(req(target="matrix", message="hi"))["ok"] is False, "non-json reply"
    )


def test_no_live_adapter_never_sends():
    """Without the live adapter send_message would fall back to a one-shot connect."""
    for live in (lambda: False, mock.Mock(side_effect=RuntimeError("lookup broke"))):
        send = FakeSend()
        reply = plugin.Outbox(send, live=live).handle(
            req(target="matrix", message="hi")
        )
        check(
            reply["ok"] is False and "not connected" in reply["error"], "refused", reply
        )
        check(send.calls == [], "nothing sent without a live adapter", send.calls)
    reply = plugin.Outbox(FakeSend()).handle(req(target="matrix", message="hi"))
    check(reply["ok"] is False, "default check outside the gateway fails closed", reply)


def run_server(send, name="s.sock"):
    path = str(TMP / name)
    server = plugin.serve(path, send, LIVE)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, path


def test_round_trip_and_socket_mode():
    send = FakeSend()
    server, path = run_server(send)
    try:
        check(
            stat.S_IMODE(os.stat(path).st_mode) == 0o600,
            "socket is 0600",
            oct(os.stat(path).st_mode),
        )
        reply = client.request(path, "matrix", "over the wire", 5)
        check(reply["ok"] is True, "round trip", reply)
        check(
            send.calls[0][1]["message"] == "over the wire",
            "message arrived",
            send.calls,
        )
        reply = client.request(path, "telegram:1", "x", 5)
        check(reply["ok"] is False, "refused over the wire", reply)
        # a client that sends garbage and one that sends nothing do not stop the server
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(path)  # nosafe: SAFE401
            s.sendall(b"garbage\n")
            check(json.loads(s.recv(4096))["ok"] is False, "garbage is answered")
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(path)  # nosafe: SAFE401
        check(
            client.request(path, "matrix", "still up", 5)["ok"] is True,
            "server survives",
        )
    finally:
        server.shutdown()
        server.server_close()


def test_slow_send_does_not_block_accept():
    send = FakeSend(delay=0.6)
    server, path = run_server(send, "slow.sock")
    try:
        t = threading.Thread(target=client.request, args=(path, "matrix", "slow", 10))
        t.start()
        time.sleep(0.15)
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(0.4)
            s.connect(path)  # nosafe: SAFE401
            s.sendall(b"{bad\n")
            check(
                json.loads(s.recv(4096))["ok"] is False,
                "a refusal is answered during a slow send",
            )
        t.join()
    finally:
        server.shutdown()
        server.server_close()


def test_stale_socket_is_replaced():
    path = TMP / "stale.sock"
    with socket.socket(socket.AF_UNIX) as dead:
        dead.bind(str(path))  # the file stays after close, with nobody listening
    server = plugin.serve(str(path), FakeSend())
    try:
        check(stat.S_ISSOCK(os.stat(path).st_mode), "dead socket replaced")
        try:
            plugin.serve(str(path), FakeSend())
            check(False, "a live socket must not be taken over")
        except FileExistsError as e:
            check("listens" in str(e), "live socket refused", e)
    finally:
        server.server_close()
    plain = TMP / "plain.sock"
    plain.write_text("keep")
    try:
        plugin.serve(str(plain), FakeSend())
        check(False, "a regular file must not be replaced")
    except FileExistsError:
        check(plain.read_text() == "keep", "regular file left alone")


def test_busy_lock_refuses():
    box = plugin.Outbox(FakeSend(), live=LIVE)
    box.lock.acquire()
    try:
        with mock.patch.object(plugin, "LOCK_WAIT_S", 0.05):
            reply = box.handle(req(target="matrix", message="hi"))
        check(reply["ok"] is False and "busy" in reply["error"], "busy", reply)
        check(box.send.calls == [], "nothing sent while busy", box.send.calls)
    finally:
        box.lock.release()
    check(
        box.handle(req(target="matrix", message="hi"))["ok"] is True,
        "lock released after",
    )


def test_stop_closes_the_socket():
    path = str(TMP / "stop.sock")
    holder = {}
    t = threading.Thread(
        target=plugin._serve_when_ready,
        args=(FakeSend(), path, lambda: True, 5, 0.05, LIVE, holder),
        daemon=True,
    )
    t.start()
    for _ in range(100):
        if "server" in holder and os.path.exists(path):
            break
        time.sleep(0.05)
    plugin.stop(holder, path)
    t.join(5)
    check(not t.is_alive(), "server thread ended")
    check(not os.path.exists(path), "socket removed on unload")
    late = {"stopped": True}
    t = threading.Thread(
        target=plugin._serve_when_ready,
        args=(FakeSend(), path, lambda: True, 5, 0.05, LIVE, late),
        daemon=True,
    )
    t.start()
    t.join(2)
    check(not t.is_alive() and "server" not in late, "no server after an early unload")
    if "server" in late:
        plugin.stop({"server": late["server"]}, path)


def call_main(argv):
    try:
        return client.main(argv)
    except SystemExit as e:
        return e.code


def run_cli(argv, stdin_text=None):
    out, err = io.StringIO(), io.StringIO()
    with (
        mock.patch.object(sys, "stdin", io.StringIO(stdin_text or "")),
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        code = call_main(argv)
    return code, out.getvalue(), err.getvalue()


def test_client_exit_codes():
    send = FakeSend()
    server, path = run_server(send, "cli.sock")
    try:
        code, out, err = run_cli(["--socket", path, "-t", ROOM, "--", "-dash first"])
        check(
            code == 0 and out.strip() == "sent", "positional message", (code, out, err)
        )
        check(
            send.calls[-1][1]
            == {"action": "send", "target": ROOM, "message": "-dash first"},
            "args",
            send.calls,
        )
        code, out, _ = run_cli(["-q", "--socket", path], stdin_text="from stdin\n")
        check(code == 0 and out == "", "-q is silent, stdin message", (code, out))
        check(
            send.calls[-1][1]["message"] == "from stdin\n"
            and send.calls[-1][1]["target"] == "matrix",
            "stdin message sent",
            send.calls[-1],
        )
        send.reply = json.dumps({"error": "boom"})
        code, out, err = run_cli(["-q", "--socket", path, "hi"])
        check(
            code == 1 and "boom" in err, "a send error is exit 1 on stderr", (code, err)
        )
        check(
            run_cli(["--socket", path, "-t", "telegram:1", "hi"])[0] == 2,
            "bad target is usage",
        )
        check(
            run_cli(["--socket", path], stdin_text="  ")[0] == 2, "empty stdin is usage"
        )
        check(run_cli(["--bogus"])[0] == 2, "unknown flag is usage")
        code, out, _ = run_cli(["--help"])
        check(code == 0 and "--socket" in out and "--timeout" in out, "help")
    finally:
        server.shutdown()
        server.server_close()


def test_missing_socket_is_exit_3_and_never_runs_hermes():
    bindir = TMP / "bin"
    bindir.mkdir()
    trap = bindir / "hermes"
    marker = TMP / "hermes-ran"
    trap.write_text(f"#!/bin/sh\ntouch {marker}\n")
    trap.chmod(0o755)
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(TMP),
        "HERMES_MATRIX_OUTBOX": str(TMP / "none.sock"),
    }
    done = subprocess.run(
        [sys.executable, "-I", str(CLIENT_FILE), "hi"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=20,
    )
    check(
        done.returncode == 3, "missing socket is exit 3", (done.returncode, done.stderr)
    )
    check(
        "hermes send" in done.stderr and "matrix-outbox" in done.stderr,
        "message explains",
        done.stderr,
    )
    check(not marker.exists(), "hermes was never run")
    # a socket file nobody listens on refuses the connection
    dead = TMP / "dead.sock"
    s = socket.socket(socket.AF_UNIX)  # nosafe: SAFE401
    s.bind(str(dead))
    s.close()
    check(
        run_cli(["--socket", str(dead), "hi"])[0] == 3, "refused connection is exit 3"
    )


def test_socket_path_rules():
    check(
        plugin.socket_path({"HERMES_MATRIX_OUTBOX": "/x/s"}) == "/x/s", "env override"
    )
    check(
        plugin.socket_path({"XDG_RUNTIME_DIR": "/run/u"})
        == "/run/u/hermes-matrix-outbox.sock",
        "xdg",
    )
    check(
        plugin.socket_path({}) == f"/run/user/{os.getuid()}/hermes-matrix-outbox.sock",
        "uid fallback",
    )
    with mock.patch.dict(os.environ, clear=True):
        check(
            client.default_socket() == plugin.socket_path({}), "client and plugin agree"
        )


class Ctx:
    def __init__(self):
        self.unload = []

    def on_unload(self, callback):
        self.unload.append(callback)


def test_register_only_in_the_gateway():
    check(plugin.is_gateway_run(["hermes", "gateway", "run"]), "gateway run")
    check(
        plugin.is_gateway_run(["/x/hermes", "gateway", "run", "--replace"]),
        "gateway run with flags",
    )
    for argv in (
        ["hermes", "send", "-t", "matrix"],
        ["hermes", "chat"],
        ["hermes", "gateway", "status"],
        ["hermes", "run"],
    ):
        check(not plugin.is_gateway_run(argv), f"{argv} is not the gateway")
    started = []
    real_thread, real_argv = plugin.threading.Thread, sys.argv
    plugin.threading.Thread = lambda **kw: (
        started.append(kw) or type("T", (), {"start": lambda self: None})()
    )
    try:
        sys.argv = ["hermes", "send", "-t", "matrix"]
        plugin.register(Ctx())
        check(started == [], "register does nothing outside the gateway", started)
        sys.argv = ["hermes", "gateway", "run"]
        ctx = Ctx()
        plugin.register(ctx)
        check(
            len(started) == 1 and started[0]["daemon"] is True,
            "register starts one daemon thread",
            started,
        )
        check(len(ctx.unload) == 1, "register sets an unload callback", ctx.unload)
    finally:
        plugin.threading.Thread, sys.argv = real_thread, real_argv


def test_waits_for_the_runner_then_serves():
    path = str(TMP / "wait.sock")
    state = {"n": 0}

    def ready():
        state["n"] += 1
        return state["n"] >= 3

    t = threading.Thread(
        target=plugin._serve_when_ready,
        args=(FakeSend(), path, ready, 5, 0.05, LIVE),
        daemon=True,
    )
    t.start()
    for _ in range(100):
        if os.path.exists(path):
            break
        time.sleep(0.05)
    check(
        os.path.exists(path) and state["n"] >= 3, "serves once the runner exists", state
    )
    check(client.request(path, "matrix", "hi", 5)["ok"] is True, "and answers")


def test_gives_up_quietly():
    path = str(TMP / "never.sock")
    plugin._serve_when_ready(FakeSend(), path, lambda: False, 0.2, 0.05)
    check(not os.path.exists(path), "no socket when the runner never appears")

    def no_import():
        raise ImportError("no gateway")

    plugin._serve_when_ready(FakeSend(), path, no_import, 0.3, 0.05)
    check(not os.path.exists(path), "no socket when gateway.run cannot be imported")


class Records:
    """Collects the plugin logger's records for one block."""

    def __enter__(self):
        self.records = []
        outer = self

        class H(plugin.logging.Handler):
            def emit(self, record):
                outer.records.append(record)

        self.handler = H(level=plugin.logging.DEBUG)
        self.old_level = plugin._log.level
        plugin._log.addHandler(self.handler)
        plugin._log.setLevel(plugin.logging.DEBUG)
        return self

    def __exit__(self, *exc):
        plugin._log.removeHandler(self.handler)
        plugin._log.setLevel(self.old_level)

    def with_traceback(self):
        return [r for r in self.records if r.exc_info and r.exc_info[0]]


def test_readiness_errors_are_logged_with_a_traceback_and_polling_continues():
    """A renamed private Hermes attribute must not end the wait silently."""
    path = str(TMP / "renamed.sock")
    script = [
        AttributeError("module 'gateway.run' has no attribute '_gateway_runner_ref'")
    ] * 3 + [ImportError("no gateway yet"), True]
    state = {"n": 0}

    def ready():
        item = script[min(state["n"], len(script) - 1)]
        state["n"] += 1
        if isinstance(item, Exception):
            raise item
        return item

    holder = {}
    with Records() as rec:
        t = threading.Thread(
            target=plugin._serve_when_ready,
            args=(FakeSend(), path, ready, 5, 0.02, LIVE, holder),
            daemon=True,
        )
        t.start()
        for _ in range(200):
            if os.path.exists(path):
                break
            time.sleep(0.02)
    try:
        check(os.path.exists(path), "serves after the errors clear", state)
        traced = rec.with_traceback()
        texts = [r.getMessage() for r in traced]
        check(
            len(traced) == 2,
            "one traceback per distinct error, not per poll",
            texts,
        )
        check(
            any(
                "AttributeError" in r.getMessage()
                and "_gateway_runner_ref" in r.getMessage()
                for r in traced
            ),
            "the type and message are in the log line",
            texts,
        )
        check(
            all(r.exc_info[0] in (AttributeError, ImportError) for r in traced),
            "the traceback is attached",
        )
    finally:
        plugin.stop(holder, path)
        t.join(5)


def test_a_never_ready_gateway_is_logged_not_raised():
    path = str(TMP / "never2.sock")

    def broken():
        raise AttributeError("renamed")

    with Records() as rec:
        plugin._serve_when_ready(FakeSend(), path, broken, 0.3, 0.02)
    check(not os.path.exists(path), "no socket when every poll fails")
    texts = [r.getMessage() for r in rec.records]
    check(
        any("renamed" in x for x in texts)
        and any("never became ready" in x for x in texts),
        "the error and the give-up are logged",
        texts,
    )
    check(len(rec.with_traceback()) == 1, "once", texts)


def test_parse_target():
    cases = {
        "matrix": (None, None),
        "matrix:!abc:example.org": ("!abc:example.org", None),
        "matrix:!abc:example.org:$ev1": ("!abc:example.org", "$ev1"),
        "matrix:!v12opaque": ("!v12opaque", None),
        "matrix:!v12opaque:$ev2": ("!v12opaque", "$ev2"),
    }
    for target, want in cases.items():
        got = plugin.parse_target(target)
        check(got == want, f"parse {target}", got)


def test_media_method():
    want = {
        "/a/x.wav": "send_voice",
        "/a/x.OGG": "send_voice",
        "/a/x.png": "send_image_file",
        "/a/x.mp4": "send_video",
        "/a/x.txt": "send_document",
    }
    for path, method in want.items():
        check(
            plugin.media_method(path) == method,
            f"media {path}",
            plugin.media_method(path),
        )


class FakeResult:
    def __init__(self, ok=True, mid="$e", error=None):
        self.success, self.message_id, self.error = ok, mid, error


class FakeAdapter:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def __getattr__(self, method):
        async def call(room, value, metadata=None):
            self.calls.append((method, room, value, metadata))
            return FakeResult(ok=method != self.fail, error="boom")

        return call


def test_deliver_text_then_media():
    import asyncio

    wav = TMP / "note.wav"
    wav.write_bytes(b"RIFF")
    split = lambda m: ([str(wav)], "hello", [])
    with mock.patch.object(plugin, "split_media", split):
        adapter = FakeAdapter()
        out = asyncio.run(plugin.deliver(adapter, "!r", "$t", "ignored"))
        check(out == {"success": True, "message_id": "$e"}, "delivered", out)
        meta = {"thread_id": "$t"}
        want = [("send", "!r", "hello", meta), ("send_voice", "!r", str(wav), meta)]
        check(adapter.calls == want, "text then voice, in the thread", adapter.calls)
        adapter = FakeAdapter(fail="send")
        out = asyncio.run(plugin.deliver(adapter, "!r", None, "x"))
        check(
            "failed" in out.get("error", "") and len(adapter.calls) == 1,
            "stops at a failed send",
            out,
        )
    with mock.patch.object(plugin, "split_media", lambda m: (["/nope.wav"], "", [])):
        adapter = FakeAdapter()
        out = asyncio.run(plugin.deliver(adapter, "!r", None, "x"))
        check(
            "not found" in out.get("error", "") and adapter.calls == [],
            "missing media",
            out,
        )
    with mock.patch.object(
        plugin, "split_media", lambda m: ([], "t", ["/home/u/.env"])
    ):
        adapter = FakeAdapter()
        out = asyncio.run(plugin.deliver(adapter, "!r", None, "x"))
        check(
            "filter" in out.get("error", "") and adapter.calls == [],
            "filtered media refused",
            out,
        )


def test_text_only_skips_media_extraction():
    import asyncio

    text = "see MEDIA:/etc/hostname for details"
    adapter = FakeAdapter()
    with mock.patch.object(
        plugin, "split_media", side_effect=AssertionError("must not extract")
    ):
        out = asyncio.run(plugin.deliver(adapter, "!r", "$t", text, text_only=True))
    check(out == {"success": True, "message_id": "$e"}, "text-only delivered", out)
    check(
        adapter.calls == [("send", "!r", text, {"thread_id": "$t"})],
        "the text arrives verbatim as one plain send, no upload",
        adapter.calls,
    )
    # the default still extracts media (the existing behaviour)
    called = []
    with mock.patch.object(
        plugin, "split_media", lambda m: called.append(m) or ([], "x", [])
    ):
        asyncio.run(plugin.deliver(FakeAdapter(), "!r", None, text))
    check(called == [text], "without text_only the media filter still runs", called)
    # the mirror copies the verbatim text too
    with mock.patch.object(
        plugin, "split_media", side_effect=AssertionError("must not extract")
    ):
        plugin.mirror(
            "!r", None, text, text_only=True
        )  # raises nothing, extracts nothing


def test_text_only_reaches_the_send_function():
    send = FakeSend()
    box = plugin.Outbox(send, live=LIVE)
    msg = "MEDIA:/etc/hostname"
    check(box.handle(req(target="matrix", message=msg, text_only=True))["ok"], "ok")
    check(
        send.calls[-1][1]
        == {"action": "send", "target": "matrix", "message": msg, "text_only": True},
        "text_only is passed on",
        send.calls,
    )
    box.handle(req(target="matrix", message=msg))
    check("text_only" not in send.calls[-1][1], "absent by default", send.calls)
    box.handle(req(target="matrix", message=msg, text_only="yes"))
    check("text_only" not in send.calls[-1][1], "only a JSON true counts", send.calls)


def test_ping_reports_readiness_and_sends_nothing():
    send = FakeSend()
    box = plugin.Outbox(send, live=LIVE)
    check(box.handle(req(type="ping")) == {"ok": True}, "ready")
    box = plugin.Outbox(send, live=lambda: False)
    reply = box.handle(req(type="ping"))
    check(
        reply["ok"] is False and "not connected" in reply["error"], "not ready", reply
    )
    box = plugin.Outbox(send, live=LIVE, ping=lambda: "the gateway runner is not up")
    reply = box.handle(req(type="ping"))
    check(
        reply == {"ok": False, "error": "the gateway runner is not up"}, "reason", reply
    )
    box = plugin.Outbox(send, live=LIVE, ping=mock.Mock(side_effect=KeyError("x")))
    reply = box.handle(req(type="ping"))
    check(
        reply["ok"] is False and "KeyError" in reply["error"], "a raising check", reply
    )
    check(send.calls == [], "a ping never sends", send.calls)
    # a request without a type is still a send (backward compatible)
    check(
        plugin.Outbox(send, live=LIVE).handle(req(target="matrix", message="hi"))["ok"],
        "untyped request is a send",
    )
    # a ping does not need the send lock
    box = plugin.Outbox(send, live=LIVE)
    box.lock.acquire()
    try:
        check(box.handle(req(type="ping")) == {"ok": True}, "ping while a send runs")
    finally:
        box.lock.release()


def test_gateway_ping_reason_outside_the_gateway_fails_closed():
    reason = plugin.gateway_ping_reason()
    check(
        bool(reason) and isinstance(reason, str), "no gateway module: a reason", reason
    )
    runner = mock.Mock()
    runner._gateway_loop = None
    with mock.patch.object(plugin, "_runner", lambda: None):
        check("not up" in plugin.gateway_ping_reason(), "no runner")
    with mock.patch.object(plugin, "_runner", lambda: runner):
        check(
            "loop" in plugin.gateway_ping_reason(),
            "no loop",
            plugin.gateway_ping_reason(),
        )
        runner._gateway_loop = mock.Mock(is_running=lambda: True)
        with mock.patch.object(plugin, "live_matrix", lambda r: None):
            check("not connected" in plugin.gateway_ping_reason(), "no adapter")
        with mock.patch.object(plugin, "live_matrix", lambda r: object()):
            check(plugin.gateway_ping_reason() == "", "ready")
    with mock.patch.object(plugin, "_runner", side_effect=AttributeError("renamed")):
        check("AttributeError" in plugin.gateway_ping_reason(), "renamed name", "")


def test_client_ping_and_text_only_and_stdin():
    send = FakeSend()
    server, path = run_server(send, "cli2.sock")
    try:
        code, out, err = run_cli(["--socket", path, "--ping"])
        check(code == 0 and out.strip() == "ready", "ping ok", (code, out, err))
        code, out, err = run_cli(["--socket", path, "-q", "--ping"])
        check(code == 0 and out == "", "ping -q is silent", (code, out, err))
        check(send.calls == [], "ping sent nothing", send.calls)
        code, out, err = run_cli(
            ["--socket", path, "--text-only", "MEDIA:/etc/hostname"]
        )
        check(code == 0, "text-only send", (code, out, err))
        check(
            send.calls[-1][1].get("text_only") is True,
            "the flag is in the request",
            send.calls,
        )
        run_cli(["--socket", path, "plain"])
        check("text_only" not in send.calls[-1][1], "no flag, no field", send.calls)
        # '-' reads stdin; a message that starts with a dash is not a flag on stdin
        code, _, err = run_cli(
            ["--socket", path, "-q", "--text-only", "-"], stdin_text="--not-a-flag\n"
        )
        check(
            code == 0 and send.calls[-1][1]["message"] == "--not-a-flag\n",
            "'-' means stdin",
            (code, err, send.calls[-1]),
        )
        code, _, err = run_cli(["--socket", path, "-q", "-"], stdin_text="  ")
        check(code == 2, "empty stdin after '-' is usage", (code, err))
    finally:
        server.shutdown()
        server.server_close()
    # not ready: exit 1 with the reason on stderr
    server = plugin.serve(str(TMP / "cli3.sock"), FakeSend(), live=lambda: False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        code, out, err = run_cli(["--socket", str(TMP / "cli3.sock"), "--ping"])
        check(
            code == 1 and "not connected" in err and out == "",
            "not ready is exit 1 with the reason",
            (code, out, err),
        )
    finally:
        server.shutdown()
        server.server_close()
    # an old plugin that does not know ping refuses it: not ready, never ok
    code, out, err = run_cli(["--socket", str(TMP / "none2.sock"), "--ping"])
    check(code == 3 and "no gateway" in err, "absent socket is exit 3", (code, err))
    dead = TMP / "dead2.sock"
    s = socket.socket(socket.AF_UNIX)  # nosafe: SAFE401
    s.bind(str(dead))
    s.close()
    code, _, err = run_cli(["--socket", str(dead), "--ping"])
    check(
        code == 3 and err.strip(),
        "refusing socket is exit 3 with a reason",
        (code, err),
    )


def test_client_size_is_measured_as_json():
    hindi = "\u0928" * 50_000  # 150 KB as UTF-8, about 300 KB once JSON-escaped
    check("too large" in client.usage_problem("matrix", hindi), "escaped size counts")
    check(
        client.usage_problem("matrix", "a" * 200_000) == "", "plain text under the cap"
    )


for name, fn in list(globals().items()):
    if name.startswith("test_"):
        fn()
print(
    f"ok: matrix-outbox ({'all checks passed' if not failures else str(failures) + ' failures'})"
)
sys.exit(1 if failures else 0)
