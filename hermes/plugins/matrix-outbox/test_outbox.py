"""Run: python3 -I hermes/plugins/matrix-outbox/test_outbox.py (from the repo root).

Standard library only; no Hermes. The plugin's `send` is a fake, the sockets live in a
temporary directory, and `hermes` is never run.
"""

import importlib.util
import json
import os
import pathlib
import re
import socket
import socketserver
import stat
import sys
import tempfile
import threading
import time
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


def request(path, target, message, timeout):
    """One request line to the plugin's socket, the reply line decoded."""
    body = json.dumps({"target": target, "message": message}).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)  # nosafe: SAFE401
        s.sendall(body)
        return json.loads(s.makefile("rb").readline())


def req(**kw):
    return json.dumps(kw).encode()


def test_rejections_never_send():
    send = FakeSend()
    box = plugin.Outbox(send, live=LIVE)
    bad = {
        "no target": req(message="hi"),
        "uppercase platform": req(target="Telegram:1", message="hi"),
        "blank chat": req(target="telegram:", message="hi"),
        "spaced chat": req(target="telegram:a b", message="hi"),
        "matrixish": req(target="Matrix", message="hi"),
        "long platform": req(target="a" * 33, message="hi"),
        "digit platform": req(target="1push", message="hi"),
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
        reply = request(path, "matrix", "over the wire", 5)
        check(reply["ok"] is True, "round trip", reply)
        check(
            send.calls[0][1]["message"] == "over the wire",
            "message arrived",
            send.calls,
        )
        reply = request(path, "Telegram:1", "x", 5)
        check(reply["ok"] is False, "refused over the wire", reply)
        # a client that sends garbage and one that sends nothing do not stop the server
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(path)  # nosafe: SAFE401
            s.sendall(b"garbage\n")
            check(json.loads(s.recv(4096))["ok"] is False, "garbage is answered")
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(path)  # nosafe: SAFE401
        check(
            request(path, "matrix", "still up", 5)["ok"] is True,
            "server survives",
        )
    finally:
        server.shutdown()
        server.server_close()


def test_slow_send_does_not_block_accept():
    send = FakeSend(delay=0.6)
    server, path = run_server(send, "slow.sock")
    try:
        t = threading.Thread(target=request, args=(path, "matrix", "slow", 10))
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
    check(request(path, "matrix", "hi", 5)["ok"] is True, "and answers")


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


# --- the retry queue ------------------------------------------------------------------

T0 = 1_700_000_000.0  # a fixed "now" for the queue tests (2023-11-14 22:13:20 UTC)
ERR_530 = "Matrix send failed: 530: <html><head><title>Error</title></head></html>"


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class Net:
    """A fake sender whose answers a test scripts: `down` rooms answer with `error`."""

    def __init__(self, error=ERR_530, down=True):
        self.error, self.down, self.calls = error, down, []

    def __call__(self, tool, args):
        self.calls.append(args)
        if self.down is True or (
            isinstance(self.down, set) and args["target"] in self.down
        ):
            return json.dumps({"error": self.error})
        return json.dumps({"success": True, "message_id": "$e"})


def make_box(net, name, clock=None, **kw):
    clock = clock or Clock()
    queue = plugin.Queue(TMP / name, clock=clock)
    box = plugin.Outbox(net, live=LIVE, queue=queue, clock=clock, **kw)
    box.rand = lambda: 0.0  # no jitter
    return box, queue, clock


def queued_messages(queue):
    return [queue.load(n)["message"] for n in queue.names()]


def test_transient_vs_permanent_table():
    table = {
        # the observed outage
        ERR_530: True,
        "Matrix send failed: 502: Bad Gateway": True,
        "Matrix send failed: 503: ": True,
        "Matrix send failed: 599: x": True,
        "Matrix send failed: 429: Too Many Requests": True,
        "Matrix send failed: 408: Request Timeout": True,
        "Matrix send_voice failed: 504: Gateway Time-out": True,
        "Matrix send failed: M_LIMIT_EXCEEDED: Too many requests": True,
        "Matrix send failed: ": True,  # asyncio.TimeoutError has an empty str
        "Matrix send failed: Cannot connect to host hs.example.org:443 ssl:default": True,
        "Matrix send failed: Connection reset by peer": True,
        "Matrix send failed: [Errno 111] Connection refused": True,
        "Matrix send failed: Server disconnected": True,
        "Matrix send failed: Temporary failure in name resolution": True,
        "Matrix send_image_file failed: timed out": True,
        # the homeserver's own 5xx texts arrive without their status
        "Matrix send failed: Internal server error": True,
        "Matrix send failed: Server is starting up": True,
        "Matrix send failed: M_UNKNOWN: Internal server error": True,
        "Matrix send failed: M_UNKNOWN": True,
        "Matrix send failed: Timeout": True,
        "Matrix send failed: asyncio.TimeoutError": True,
        "Matrix send failed: read timeout": True,
        # permanent
        "Matrix send failed: 403: M_FORBIDDEN: not in the room": False,
        "Matrix send failed: 404: Not Found": False,
        "Matrix send failed: 400: M_BAD_JSON": False,
        "Matrix send failed: 401: M_UNKNOWN_TOKEN": False,
        "Matrix send failed: 413: M_TOO_LARGE": False,
        "Matrix send failed: M_FORBIDDEN: You do not have permission": False,
        "Matrix send failed: 403: the proxy timed out talking to auth": False,
        "Matrix send failed: User @a:b not in room !x (timeout policy)": False,
        "Matrix send failed: M_FORBIDDEN: timeout": False,
        "Matrix send failed: M_UNKNOWN_TOKEN": False,
        "Matrix send failed: Not connected": False,
        "no such room": False,
        "nothing to send": False,
        "no Matrix home room is configured": False,
        "media file not found: /tmp/x.png": False,
        "media refused by Hermes's delivery filter: ['/etc/passwd']": False,
        "send still running after 60s": False,  # it may have gone out: never retried
        "the gateway's Matrix adapter is not connected": False,
        "Matrix is down: 530": False,
        "": False,
        None: False,
        530: False,
    }
    for error, want in table.items():
        check(plugin.is_transient(error) is want, f"is_transient({error!r})", want)


def test_a_transient_failure_is_queued_and_answered_queued():
    net = Net()
    box, queue, _clock = make_box(net, "q-basic")
    text = "report\nMEDIA:/tmp/a.png\nline"
    reply = box.handle(req(target=ROOM, message=text, text_only=True))
    check(
        reply.get("ok") is True
        and reply.get("queued") is True
        and reply["result"]["queued"] is True,
        "answered queued",
        reply,
    )
    names = queue.names()
    check(len(names) == 1 and reply["result"]["id"] == names[0], "one file", names)
    mode = stat.S_IMODE(os.stat(TMP / "q-basic" / names[0]).st_mode)
    check(mode == 0o600, "queue file is 0600", oct(mode))
    check(stat.S_IMODE(os.stat(TMP / "q-basic").st_mode) == 0o700, "queue dir is 0700")
    check(
        queue.load(names[0])
        == {"v": 1, "target": ROOM, "message": text, "text_only": True},
        "the request is kept byte for byte",
        queue.load(names[0]),
    )
    check(
        [p.name for p in (TMP / "q-basic").iterdir()] == names,
        "no temporary file is left",
    )
    check(len(net.calls) == 1, "tried once before queueing", net.calls)


def test_permanent_errors_are_refused_not_queued():
    for error in (
        "Matrix send failed: 403: M_FORBIDDEN",
        "Matrix send failed: 404: Not Found",
        "no such room",
        "send still running after 60s",
    ):
        box, queue, _ = make_box(Net(error), "q-perm")
        reply = box.handle(req(target="matrix", message="hi"))
        check(reply["ok"] is False and "queued" not in reply, "refused", reply)
        check(queue.names() == [], f"nothing queued for {error!r}", queue.names())
    box, queue, _ = make_box(FakeSend(exc=RuntimeError("boom")), "q-perm")
    check(box.handle(req(target="matrix", message="hi"))["ok"] is False, "raised")
    check(queue.names() == [], "a plain exception is not queued")
    box, queue, _ = make_box(FakeSend(exc=ConnectionResetError("reset")), "q-perm")
    check(
        box.handle(req(target="matrix", message="hi")).get("queued") is True,
        "a connection error raised is queued",
    )


def test_a_failure_after_part_went_out_is_not_retried():
    reply = json.dumps({"error": ERR_530.replace("send", "send_voice"), "posted": 1})
    box, queue, _ = make_box(FakeSend(reply=reply), "q-part")
    got = box.handle(req(target="matrix", message="text\nMEDIA:/tmp/a.ogg"))
    check(got["ok"] is False and queue.names() == [], "not queued", got)


def test_no_live_adapter_is_still_refused_not_queued():
    box, queue, _ = make_box(Net(), "q-nolive")
    box.live = lambda: False
    reply = box.handle(req(target="matrix", message="hi"))
    check(reply["ok"] is False and "queued" not in reply, "refused", reply)
    check(queue.names() == [], "nothing queued")


def test_later_sends_queue_behind_earlier_ones():
    net = Net()
    box, queue, clock = make_box(net, "q-order")
    check(box.handle(req(target="matrix:!a:x", message="a1")).get("queued"), "a1")
    net.down = False  # the homeserver is back, but a1 is still waiting
    reply = box.handle(req(target="matrix:!a:x", message="a2"))
    check(reply.get("queued") is True, "a2 goes behind a1", reply)
    check(len(net.calls) == 1, "a2 was not even tried", net.calls)
    reply = box.handle(req(target="matrix:!b:x", message="b1"))
    check(
        reply == {"ok": True, "result": {"success": True, "message_id": "$e"}},
        "b1",
        reply,
    )
    check(queued_messages(queue) == ["a1", "a2"], "queue order", queued_messages(queue))
    # the drain sends them oldest first once the room's backoff is over
    clock.now += 15
    box.drain_once()
    check(
        [c["message"] for c in net.calls[1:]] == ["b1", "a1", "a2"],
        "delivery order",
        net.calls,
    )
    check(queue.names() == [], "queue empty")
    # and a send after the queue is empty goes straight out again
    box.handle(req(target="matrix:!a:x", message="a3"))
    check(net.calls[-1]["message"] == "a3" and queue.names() == [], "direct again")


def test_backoff_schedule_doubles_to_five_minutes():
    want = [15, 30, 60, 120, 240, 300, 300, 300]
    check([plugin.backoff_base(n) for n in range(1, 9)] == want, "base", want)
    check(plugin.backoff_delay(1, lambda: 0.0) == 15, "no jitter at 0")
    check(abs(plugin.backoff_delay(1, lambda: 1.0) - 18.0) < 1e-9, "20 % at most")
    check(abs(plugin.backoff_delay(9, lambda: 1.0) - 360.0) < 1e-9, "jitter on the cap")
    net = Net()
    box, queue, clock = make_box(net, "q-backoff")
    box.handle(req(target="matrix", message="hi"))
    waits = []
    for _ in range(7):
        due = box.drain_once()
        waits.append(due)
        clock.now += due - 1  # one second early: nothing is tried
        calls = len(net.calls)
        box.drain_once()
        check(len(net.calls) == calls, "not retried before it is due")
        clock.now += 1
        box.drain_once()  # due: tried, fails, waits longer
    check(waits[:6] == [15, 30, 60, 120, 240, 300], "schedule seen by the drain", waits)
    check(queue.names() != [], "still queued while down")


def test_rooms_wait_separately():
    net = Net()
    net.down = {"matrix:!a:x"}
    box, queue, clock = make_box(net, "q-rooms")
    box.handle(req(target="matrix:!a:x", message="a1"))
    net.down = False
    box.handle(req(target="matrix:!b:x", message="b1"))  # b is fine, sent directly
    net.down = {"matrix:!a:x"}
    box.handle(req(target="matrix:!a:x", message="a2"))
    clock.now += 15
    box.drain_once()
    check(
        [c["message"] for c in net.calls[-1:]] == ["a1"],
        "a1 retried once, not a2",
        net.calls,
    )
    check(queued_messages(queue) == ["a1", "a2"], "a stays in order")


def test_max_age_drops_with_one_line_naming_room_and_age_not_text():
    net = Net()
    box, queue, clock = make_box(net, "q-age", max_age=3600.0)
    secret = "the-private-text-7731"
    box.handle(req(target="matrix:!room:example.org", message=secret))
    box.handle(req(target="matrix:!room:example.org", message="second"))
    clock.now += 3601
    with mock.patch.object(plugin, "_log") as log:
        box.drain_once()
    lines = [c.args[0] % c.args[1:] for c in log.warning.call_args_list]
    dropped = [ln for ln in lines if "dropped" in ln]
    check(len(dropped) == 2, "one line per dropped request", lines)
    check(
        "matrix:!room:example.org" in dropped[0] and "3601 s old" in dropped[0],
        "names room and age",
        dropped[0],
    )
    check(
        secret not in " ".join(lines) and "second" not in " ".join(lines),
        "no text in the log",
        lines,
    )
    check(queue.names() == [], "dropped files are removed")
    check(len(net.calls) == 1, "an expired request is not sent", net.calls)


def test_a_permanent_failure_in_the_queue_is_dropped_and_the_next_goes_on():
    net = Net()
    box, queue, clock = make_box(net, "q-dropperm")
    box.handle(req(target="matrix:!a:x", message="first"))
    box.handle(req(target="matrix:!a:x", message="second"))
    answers = iter(
        [
            json.dumps({"error": "Matrix send failed: 403: M_FORBIDDEN"}),
            json.dumps({"success": True}),
        ]
    )
    box.send = lambda tool, args: next(answers)
    clock.now += 15
    box.drain_once()
    check(queue.names() == [], "refused one dropped, next sent", queue.names())


def test_restart_resumes_the_queue_from_disk():
    net = Net()
    box, queue, clock = make_box(net, "q-resume")
    for i in range(3):
        box.handle(req(target="matrix:!a:x", message=f"m{i}"))
    on_disk = queue.names()
    check(len(on_disk) == 3, "three waiting", on_disk)
    # a new process: new Outbox, new Queue object on the same directory, empty backoff state
    clock.now += 600
    net2 = Net()
    net2.down = False
    queue2 = plugin.Queue(TMP / "q-resume", clock=clock)
    box2 = plugin.Outbox(net2, live=LIVE, queue=queue2, clock=clock)
    check(box2.drain_once() is None, "drained in one pass")
    check(
        [c["message"].split("\n")[0] for c in net2.calls] == ["m0", "m1", "m2"],
        "oldest first after a restart",
        net2.calls,
    )
    check(queue2.names() == [], "queue empty")


def test_the_drain_thread_resumes_and_stops():
    net = Net()
    box, queue, _ = make_box(net, "q-thread")
    box.handle(req(target="matrix:!a:x", message="late"))
    net.down = False
    thread_box = plugin.Outbox(
        net,
        live=LIVE,
        queue=plugin.Queue(TMP / "q-thread"),
        max_age=10**9,
    )
    thread_box.start_drain()
    for _ in range(100):
        if queue.names() == []:
            break
        time.sleep(0.05)
    thread_box.stop_drain()
    thread_box.thread.join(5)
    check(queue.names() == [], "the thread delivered the queue")
    check(not thread_box.thread.is_alive(), "the thread stopped")


def test_an_unavailable_gateway_keeps_the_queue():
    net = Net()
    box, queue, clock = make_box(net, "q-unavail")
    box.handle(req(target="matrix", message="hi"))
    alive = [False]
    box.live = lambda: alive[0]
    clock.now += 15
    box.drain_once()
    check(len(queue.names()) == 1, "not dropped while the adapter is down")
    check(len(net.calls) == 1, "nothing sent without the adapter")
    alive[0], net.down = True, False
    clock.now += 600
    box.drain_once()
    check(queue.names() == [], "sent when it is back")


def test_delay_note():
    on = plugin.with_delay_note
    t = T0
    check(on("hi", t, t + 120) == "hi", "2 minutes exactly: no note")
    check(on("hi", t, t + 119.9) == "hi", "under 2 minutes: no note")
    stamp = time.strftime("%H:%M", time.localtime(t))
    check(
        on("hi", t, t + 121) == f"hi\n\n_(queued at {stamp})_",
        "over 2 minutes: italic note on its own paragraph",
        on("hi", t, t + 121),
    )
    check(on("hi\n", t, t + 600).startswith("hi\n\n_("), "trailing newline folded")
    check(on("hi", t, t + 600, enabled=False) == "hi", "switched off")
    media = "MEDIA:/tmp/a.ogg"
    check(on(media, t, t + 600) == media, "media-only message is left alone")
    mixed = "text\nMEDIA:/tmp/a.ogg"
    check(
        on(mixed, t, t + 600).startswith(mixed + "\n\n_("), "text and media: note after"
    )
    other_day = on("hi", t, t + 2 * 86400)
    check(
        re.search(r"_\(queued at \d\d [A-Z][a-z]{2} \d\d:\d\d\)_$", other_day)
        is not None,
        "another day names the date",
        other_day,
    )


def test_the_delayed_message_gets_the_note_when_it_is_sent():
    net = Net()
    box, queue, clock = make_box(net, "q-note")
    box.handle(req(target="matrix", message="body text", text_only=True))
    net.down = False
    clock.now += 300
    box.drain_once()
    sent = net.calls[-1]
    stamp = time.strftime("%H:%M", time.localtime(T0))
    check(
        sent["message"] == f"body text\n\n_(queued at {stamp})_"
        and sent["text_only"] is True,
        "note appended, flags kept",
        sent,
    )
    # a quick retry changes nothing; so does the switch
    net2 = Net()
    box, queue, clock = make_box(net2, "q-note2")
    box.handle(req(target="matrix", message="quick"))
    net2.down = False
    clock.now += 100
    box.drain_once()
    check(net2.calls[-1]["message"] == "quick", "under 2 minutes", net2.calls)
    net3 = Net()
    box, queue, clock = make_box(net3, "q-note3", note=False)
    box.handle(req(target="matrix", message="quiet"))
    net3.down = False
    clock.now += 600
    box.drain_once()
    check(net3.calls[-1]["message"] == "quiet", "note switched off", net3.calls)
    check(queue.names() == [], "sent")


def test_queue_full_and_bad_files():
    with mock.patch.object(plugin, "MAX_QUEUED", 2):
        box, _queue, _ = make_box(Net(), "q-full")
        check(box.handle(req(target="matrix", message="1")).get("queued"), "1")
        check(box.handle(req(target="matrix", message="2")).get("queued"), "2")
        reply = box.handle(req(target="matrix", message="3"))
        check(
            reply["ok"] is False and "full" in reply["error"],
            "refused when full",
            reply,
        )
    box, _queue, clock = make_box(Net(), "q-bad")
    box.handle(req(target="matrix", message="ok"))
    (TMP / "q-bad" / f"{int(T0 * 1e9):020d}-000000-0123456789.json").write_text("{nope")
    (TMP / "q-bad" / ".tmp-leftover").write_text("half")
    clock.now += 15
    box.drain_once()
    left = sorted(p.name for p in (TMP / "q-bad").iterdir())
    check(any(n.endswith(".json.bad") for n in left), "bad file set aside", left)
    check(
        ".tmp-leftover" in left, "a temporary file is not touched while serving", left
    )
    old = time.time() - 3600
    os.utime(TMP / "q-bad" / ".tmp-leftover", (old, old))
    (TMP / "q-bad" / ".tmp-fresh").write_text("being written")
    box.start_drain()
    box.stop_drain()
    left = sorted(p.name for p in (TMP / "q-bad").iterdir())
    check(".tmp-leftover" not in left, "an old leftover is removed at start", left)
    check(".tmp-fresh" in left, "a fresh temporary file is kept", left)


def test_a_disk_failure_refuses_instead_of_losing_silently():
    box, queue, _ = make_box(Net(), "q-disk")
    with mock.patch.object(queue, "add", side_effect=OSError("disk full")):
        reply = box.handle(req(target="matrix", message="hi"))
    check(
        reply["ok"] is False and "could not be queued" in reply["error"],
        "refused",
        reply,
    )


def test_queued_reply_over_the_socket():
    net = Net()
    clock = Clock()
    queue = plugin.Queue(TMP / "q-wire", clock=clock)
    path = str(TMP / "q-wire.sock")
    server = plugin.serve(path, net, LIVE, queue=queue)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        reply = request(path, "matrix", "over the wire", 5)
        check(
            reply["ok"] is True and reply["queued"] is True and "id" in reply["result"],
            "queued reply on the wire",
            reply,
        )
    finally:
        server.shutdown()
        server.server_close()


def test_settings_from_the_environment():
    check(
        plugin.queue_dir({"HERMES_MATRIX_OUTBOX_QUEUE": "/q"}) == pathlib.Path("/q"),
        "queue dir override",
    )
    check(
        plugin.queue_dir({"XDG_STATE_HOME": "/s"})
        == pathlib.Path("/s/iris/matrix-outbox-queue"),
        "xdg state",
    )
    check(
        plugin.queue_dir({"HOME": "/h"})
        == pathlib.Path("/h/.local/state/iris/matrix-outbox-queue"),
        "home fallback",
    )
    check(plugin.max_age_s({}) == 43200.0, "default max age 12 h")
    check(plugin.max_age_s({"HERMES_MATRIX_OUTBOX_MAX_AGE": "600"}) == 600.0, "max age")
    for bad in ("0", "-5", "x", "nan", "inf", ""):
        check(
            plugin.max_age_s({"HERMES_MATRIX_OUTBOX_MAX_AGE": bad}) == 43200.0,
            f"bad max age {bad!r} falls back",
        )
    check(plugin.delay_note_enabled({}) is True, "note on by default")
    for off in ("0", "off", "False", "no"):
        check(
            plugin.delay_note_enabled({"HERMES_MATRIX_OUTBOX_DELAY_NOTE": off})
            is False,
            f"note off with {off!r}",
        )


def test_queue_names_sort_in_arrival_order_even_if_the_clock_steps_back():
    clock = Clock()
    queue = plugin.Queue(TMP / "q-sort", clock=clock)
    ids = []
    for step in (0, 5, -100, 0, 7):
        clock.now += step
        ids.append(queue.add("matrix:!a:x", f"m{len(ids)}", False))
    check(queue.names() == ids, "sorted names are arrival order", queue.names())


def test_names_never_takes_a_temp_file_from_an_add_in_progress():
    # Review #106 finding 1: another thread listing the queue between add()'s write and its
    # rename used to unlink the temp file, so the rename failed (159 of 400 adds, 2 threads).
    queue = plugin.Queue(TMP / "q-race")
    real_fsync = os.fsync
    seen = []

    def fsync(fd):
        t = threading.Thread(target=lambda: seen.append(queue.names()))
        t.start()
        t.join()
        return real_fsync(fd)

    with mock.patch.object(os, "fsync", fsync):
        try:
            name = queue.add("matrix", "hello", False)
        except OSError as e:
            name = None
            check(False, "add survives a concurrent names()", repr(e))
    check(name is not None and queue.names() == [name], "the add landed", queue.names())


def test_a_hanging_send_is_kept_at_the_head_not_dropped():
    # Review #106 finding 2: "send still running" was permanent, so the drain dropped the item.
    answers = [
        json.dumps({"error": "send still running after 60s", "timed_out": True}),
        json.dumps({"success": True, "message_id": "$e"}),
    ]
    calls = []

    def send(_tool, args):
        calls.append(args["message"])
        return answers[min(len(calls), 2) - 1]

    box, queue, clock = make_box(send, "q-hang")
    queue.add("matrix", "important", False)
    box.drain_once()
    check(queue.count() == 1, "kept after the send timed out", queue.names())
    check(queue.count() == 1 and box.rooms, "the room backs off", box.rooms)
    clock.now += 600
    box.drain_once()
    check(queue.names() == [] and len(calls) == 2, "sent on the retry", calls)
    # a first-try timeout is queued too (answered queued), not refused
    answers[:] = [
        json.dumps({"error": "send still running after 60s", "timed_out": True})
    ]
    calls.clear()
    box2, _q2, _ = make_box(send, "q-hang2")
    reply = box2.handle(req(target="matrix", message="x"))
    check(reply.get("queued") is True, "a timed out send is queued", reply)


def test_gateway_send_cancels_a_send_that_timed_out():
    import asyncio
    import types

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    state = {"cancelled": False, "posted": False}

    async def slow_deliver(*_a):
        try:
            await asyncio.sleep(0.6)
            state["posted"] = True
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return {"success": True}

    cfg = types.ModuleType("gateway.config")
    cfg.Platform = types.SimpleNamespace(MATRIX="matrix")
    runner = types.SimpleNamespace(
        _gateway_loop=loop,
        adapters={"matrix": types.SimpleNamespace(is_connected=True)},
    )
    try:
        with (
            mock.patch.dict(
                sys.modules,
                {"gateway": types.ModuleType("gateway"), "gateway.config": cfg},
            ),
            mock.patch.object(plugin, "_runner", lambda: runner),
            mock.patch.object(plugin, "deliver", slow_deliver),
        ):
            out = plugin.gateway_send(
                "send_message", {"target": "matrix:!r:x", "message": "m"}, timeout=0.1
            )
        time.sleep(0.8)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)
    check(out.get("timed_out") is True, "marked timed_out", out)
    check(
        state["cancelled"] and not state["posted"], "the coroutine was cancelled", state
    )


def test_a_concurrent_send_cannot_overtake_a_failing_one():
    # Review #106 finding 3: B, arriving while A's attempt was running, posted before A was queued.
    gate = threading.Event()
    posted = []
    count = [0]

    def send(_tool, args):
        count[0] += 1
        if count[0] == 1:
            gate.wait(5)
            return json.dumps({"error": ERR_530})
        posted.append(args["message"])
        return json.dumps({"success": True, "message_id": "$e"})

    box, queue, _clock = make_box(send, "q-inv")
    replies = {}
    ta = threading.Thread(
        target=lambda: replies.update(
            A=box.handle(req(target="matrix:!a:x", message="A"))
        )
    )
    ta.start()
    time.sleep(0.2)
    tb = threading.Thread(
        target=lambda: replies.update(
            B=box.handle(req(target="matrix:!a:x", message="B"))
        )
    )
    tb.start()
    time.sleep(0.2)
    gate.set()
    ta.join(5)
    tb.join(5)
    check(posted == [], "B was not posted ahead of A", posted)
    check(
        replies["A"].get("queued") and replies["B"].get("queued"),
        "both queued",
        replies,
    )
    check(
        queued_messages(queue) == ["A", "B"],
        "queued in arrival order",
        queued_messages(queue),
    )


def test_a_busy_adapter_queues_instead_of_refusing_when_there_is_a_queue():
    box, queue, _ = make_box(Net(down=False), "q-busy")
    box.lock.acquire()
    try:
        with mock.patch.object(plugin, "LOCK_WAIT_S", 0.05):
            reply = box.handle(req(target="matrix", message="hi"))
    finally:
        box.lock.release()
    check(reply.get("queued") is True, "queued, not refused", reply)
    check(queued_messages(queue) == ["hi"], "kept", queued_messages(queue))


def test_a_text_too_long_to_chunk_safely_is_refused_not_queued():
    box, queue, _ = make_box(Net(), "q-long")
    reply = box.handle(
        req(target="matrix", message="x" * (plugin.MAX_QUEUED_BYTES + 1))
    )
    check(reply["ok"] is False and "queued" not in reply, "refused", reply)
    check(
        "too long to queue" in reply["error"] and queue.names() == [],
        "not queued",
        reply,
    )
    reply = box.handle(req(target="matrix", message="é" * 5000))  # 10000 bytes: fits
    check(reply.get("queued") is True, "under the byte limit is queued", reply)


def test_a_stray_json_file_is_set_aside_not_fatal():
    box, queue, clock = make_box(Net(down=False), "q-stray")
    queue.add("matrix", "m", False)
    (TMP / "q-stray" / "notes.json").write_text("{}")
    clock.now += 1
    try:
        box.drain_once()
        raised = None
    except Exception as e:  # noqa: BLE001
        raised = e
    check(raised is None, "drain_once does not raise", repr(raised))
    left = sorted(p.name for p in (TMP / "q-stray").iterdir())
    check(left == ["notes.json.bad"], "stray moved aside, request sent", left)
    check(
        box.handle(req(target="matrix:!o:x", message="hi"))["ok"] is True,
        "sends still work",
    )


def test_the_drain_stops_between_items_and_stop_joins_the_thread():
    box, queue, _ = make_box(Net(down=False), "q-stop")
    for i in range(3):
        queue.add("matrix", f"m{i}", False)
    net = box.send

    def stop_after_first(tool, args):
        out = net(tool, args)
        box.stopping.set()
        return out

    box.send = stop_after_first
    box.drain_once()
    check(len(net.calls) == 1 and queue.count() == 2, "one item then stop", net.calls)
    box2, _q2, _ = make_box(Net(down=False), "q-join")
    box2.start_drain()
    box2.stop_drain()
    check(box2.thread is not None and not box2.thread.is_alive(), "joined")


def test_rooms_survive_concurrent_updates():
    box, _queue, _ = make_box(Net(), "q-rooms")
    errors = []

    def hammer(n):
        try:
            for i in range(300):
                box._backoff(f"t{n}-{i % 7}")
                with box.state_lock:
                    box.rooms.pop(f"t{n}-{i % 5}", None)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=hammer, args=(n,)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    check(not errors, "no error", errors)


# --- the push target -----------------------------------------------------------------


class FakePush:
    """Stands in for `gateway_channel_send`: a reply dict, or an exception to raise."""

    def __init__(self, reply=None, exc=None):
        self.calls, self.reply, self.exc = [], reply, exc

    def __call__(self, message):
        self.calls.append(message)
        if self.exc:
            raise self.exc
        return self.reply if self.reply is not None else {"success": True}


def set_push(box, push, ping):
    """Install fakes taking only the message: `push(message)` and `ping()`."""
    box.channel_send = lambda target, message: push(message)
    box.channel_ping = lambda target: ping()


def push_box(send, push, reason="", live=LIVE, push_ping=None):
    box = plugin.Outbox(send, live=live)
    set_push(box, push, push_ping or (lambda: reason))
    return box


def test_channel_targets_and_the_grammar():
    good = (
        "push",
        "pushx",
        "telegram",
        "telegram:12345",
        "telegram:-100123:topic9",
        "discord:abc",
        "a",
        "a" + "b" * 31,
        "matrixx",
        "matrix",
        "matrix:!r:x",
        "matrix:",
    )
    for target in good:
        check(plugin.valid_target(target), f"{target!r} is valid")
    bad = (
        "Push",
        "TELEGRAM",
        "push:",
        "push ",
        " push",
        "push:a b",
        "push:\n",
        "1push",
        "_push",
        "a" * 33,
        "tele-gram",
        "tele.gram",
        "",
        5,
        None,
    )
    for target in bad:
        check(not plugin.valid_target(target), f"{target!r} is refused")
    check(plugin.parse_channel("push") == ("push", None), "push")
    check(plugin.parse_channel("telegram:12:3") == ("telegram", "12:3"), "chat")
    check(plugin.parse_channel("matrix") is None, "matrix is not a channel")
    check(plugin.parse_channel("matrix:!r:x") is None, "matrix:room is not a channel")
    send, push = FakeSend(), FakePush()
    reply = push_box(send, push).handle(req(target="Push", message="hi"))
    check(reply.get("ok") is False, "Push is refused", reply)
    check(send.calls == [] and push.calls == [], "a refused target sends nothing")


def test_push_goes_to_the_push_adapter_and_not_to_matrix():
    send, push = FakeSend(), FakePush({"success": True, "platform": "push"})
    reply = push_box(send, push).handle(req(target="push", message="hello"))
    check(
        reply == {"ok": True, "result": {"success": True, "platform": "push"}},
        "push success reply",
        reply,
    )
    check(
        push.calls == ["hello"] and send.calls == [], "only push was used", push.calls
    )


def test_push_falls_back_to_matrix_when_the_adapter_is_missing():
    send, push = (
        FakeSend(reply=json.dumps({"success": True, "message_id": "$e"})),
        FakePush(),
    )
    box = push_box(send, push, reason="the gateway's push adapter is missing")
    reply = box.handle(req(target="push", message="hello"))
    want = {
        "success": True,
        "message_id": "$e",
        "fallback": "matrix",
        "reason": "the gateway's push adapter is missing",
    }
    check(reply == {"ok": True, "result": want}, "fallback reply", reply)
    check(push.calls == [], "the adapter was not tried", push.calls)
    check(
        send.calls
        == [
            (
                "send_message",
                {
                    "action": "send",
                    "target": "matrix",
                    "message": "hello",
                    "text_only": True,
                },
            )
        ],
        "the same text went to the home room, text only",
        send.calls,
    )


def test_push_falls_back_to_matrix_when_the_send_fails_or_raises():
    for name, push in (
        ("error", FakePush({"error": "push failed: HTTP 500"})),
        ("no success", FakePush({})),
        ("raise", FakePush(exc=RuntimeError("relay down"))),
    ):
        send = FakeSend()
        reply = push_box(send, push).handle(req(target="push", message="secret text"))
        result = reply.get("result", {})
        check(
            reply.get("ok") is True
            and result.get("fallback") == "matrix"
            and result.get("reason"),
            f"{name}: falls back with a reason",
            reply,
        )
        check(len(send.calls) == 1, f"{name}: one Matrix send", send.calls)
        check(
            "secret text" not in result.get("reason", ""), f"{name}: no text in reason"
        )
    check(
        "relay down"
        in push_box(FakeSend(), FakePush(exc=RuntimeError("relay down"))).handle(
            req(target="push", message="x")
        )["result"]["reason"],
        "the exception is the reason",
    )


def test_a_media_line_in_a_push_is_never_uploaded():
    text = "report\nMEDIA:/home/u/.env"
    # through the adapter: the text goes verbatim, split_media is never consulted
    import types

    sent = []

    class Adapter:
        is_connected = True

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            sent.append((chat_id, content))
            return types.SimpleNamespace(success=True, error=None)

    out = run_push_send(Adapter(), text)
    check(out == {"success": True, "platform": "push"}, "push sent", out)
    check(sent == [("device", text)], "verbatim text to the home channel", sent)
    # the Matrix fallback is text only, whatever the client asked
    send = FakeSend()
    box = push_box(send, FakePush(), reason="down")
    box.handle(req(target="push", message=text, text_only=False))
    check(
        send.calls[0][1].get("text_only") is True, "fallback is text only", send.calls
    )
    check(send.calls[0][1]["message"] == text, "fallback text is verbatim")


def run_channel(
    adapters,
    target,
    message,
    homes=None,
    env_home=None,
    timeout=2,
    known=None,
):
    """`gateway_channel_send` against a fake runner on a real loop: adapters maps a platform
    name to a fake adapter, homes a name to its home chat id, `known` the names `Platform()`
    accepts (others raise ValueError, as Hermes's enum does). Returns the reply with the
    ping reason added as "ping"."""
    import asyncio
    import types

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    def platform(value):
        if known is not None and value not in known:
            raise ValueError(f"{value!r} is not a valid Platform")
        return value

    cfg = types.ModuleType("gateway.config")
    cfg.Platform = platform
    homes = homes or {}
    runner = types.SimpleNamespace(
        _gateway_loop=loop,
        adapters=dict(adapters),
        config=types.SimpleNamespace(
            get_home_channel=lambda name: (
                types.SimpleNamespace(chat_id=homes[name]) if name in homes else None
            )
        ),
    )
    env = {"HERMES_MOBILE_PUSH_HOME_CHANNEL": env_home} if env_home else {}
    try:
        with (
            mock.patch.dict(
                sys.modules,
                {"gateway": types.ModuleType("gateway"), "gateway.config": cfg},
            ),
            mock.patch.object(plugin, "_runner", lambda: runner),
            mock.patch.dict(os.environ, env),
        ):
            if env_home is None:
                os.environ.pop("HERMES_MOBILE_PUSH_HOME_CHANNEL", None)
            reason = plugin.gateway_channel_reason(target)
            out = plugin.gateway_channel_send(target, message, timeout=timeout)
            return {**out, "ping": reason} if "error" in out else out
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)


def run_push_send(adapter, message, config_home=None, env_home=None, timeout=2):
    """`run_channel` for the push platform."""
    return run_channel(
        {"push": adapter} if adapter is not None else {},
        "push",
        message,
        homes={"push": config_home} if config_home else None,
        env_home=env_home,
        timeout=timeout,
    )


def test_gateway_push_send_reads_the_adapter_result_and_the_home_channel():
    import types

    class Adapter:
        is_connected = True

        def __init__(self, result):
            self.result, self.chats = result, []

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            self.chats.append(chat_id)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    ok = types.SimpleNamespace(success=True, error=None)
    bad = types.SimpleNamespace(success=False, error="HTTP 502")
    adapter = Adapter(ok)
    check(run_push_send(adapter, "m")["success"] is True, "success")
    check(adapter.chats == ["device"], "default home channel", adapter.chats)
    adapter = Adapter(ok)
    run_push_send(adapter, "m", env_home="phone")
    check(adapter.chats == ["phone"], "env home channel", adapter.chats)
    adapter = Adapter(ok)
    run_push_send(adapter, "m", config_home="cfg", env_home="phone")
    check(adapter.chats == ["cfg"], "configured home channel wins", adapter.chats)
    out = run_push_send(Adapter(bad), "m")
    check(
        out.get("error") == "push failed: HTTP 502", "a failed result is an error", out
    )
    out = run_push_send(None, "m")
    check(
        "error" in out and "missing or not connected" in out["ping"],
        "no adapter",
        out,
    )
    disconnected = Adapter(ok)
    disconnected.is_connected = False
    check("error" in run_push_send(disconnected, "m"), "not connected is an error")
    try:
        out = run_push_send(Adapter(RuntimeError("boom")), "m")
    except Exception as e:  # noqa: BLE001
        out = {"raised": str(e)}
    check(
        "error" in out or "raised" in out, "an adapter exception is not a success", out
    )


def test_a_push_exception_in_the_adapter_falls_back_through_the_outbox():

    class Adapter:
        is_connected = True

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            raise RuntimeError("boom")

    send = FakeSend()
    box = push_box(send, lambda m: run_push_send(Adapter(), m))
    reply = box.handle(req(target="push", message="hi"))
    check(
        reply.get("ok") is True and reply["result"].get("fallback") == "matrix",
        "adapter exception falls back",
        reply,
    )


def test_push_and_matrix_both_failing_is_the_normal_refusal():
    send = FakeSend(reply=json.dumps({"error": "Matrix send failed: 403 forbidden"}))
    box = push_box(send, FakePush({"error": "relay down"}))
    reply = box.handle(req(target="push", message="hi"))
    check(
        reply.get("ok") is False and "403" in reply.get("error", ""),
        "both fail: refusal with the Matrix reason",
        reply,
    )
    box = push_box(FakeSend(), FakePush({"error": "x"}), live=lambda: False)
    reply = box.handle(req(target="push", message="hi"))
    check(
        reply.get("ok") is False and "not connected" in reply["error"],
        "no adapter either",
        reply,
    )


def test_a_push_is_never_queued_but_its_fallback_follows_the_queue_rules():
    send = FakeSend(reply=json.dumps({"error": ERR_530}))
    box, queue, _clock = make_box(send, "q-push")
    set_push(box, FakePush({"error": "relay down"}), lambda: "")
    reply = box.handle(req(target="push", message="hi"))
    check(send.calls == [], "no synchronous Matrix send for a failed push", send.calls)
    check(reply.get("queued") is True, "the Matrix fallback was queued", reply)
    check(
        reply["result"].get("fallback") == "matrix" and reply["result"].get("reason"),
        "queued shape carries the fallback keys",
        reply,
    )
    check(queue.count() == 1, "one file in the queue", queue.count())
    body = queue.load(queue.names()[0])
    check(
        body["target"] == "matrix" and body["text_only"] is True,
        "queued as matrix",
        body,
    )
    set_push(box, FakePush(), lambda: "")
    reply = box.handle(req(target="push", message="again"))
    check(
        reply.get("ok") is True and "fallback" not in reply["result"],
        "push works",
        reply,
    )
    check(queue.count() == 1, "a push is not put in the queue", queue.count())


def test_a_push_that_times_out_is_uncertain_and_never_falls_back():
    for with_queue in (False, True):
        send = FakeSend()
        push = FakePush(
            {"error": "push send still running after 20s", "timed_out": True}
        )
        if with_queue:
            box, queue, _clock = make_box(send, "q-push-timeout")
            set_push(box, push, lambda: "")
        else:
            box, queue = push_box(send, push), None
        reply = box.handle(req(target="push", message="hi"))
        result = reply.get("result", {})
        check(
            reply.get("ok") is True
            and result.get("success") is True
            and result.get("uncertain") is True
            and "20s" in result.get("reason", "")
            and "fallback" not in result
            and "queued" not in reply,
            f"timeout is an uncertain success (queue={with_queue})",
            reply,
        )
        check(send.calls == [], "no Matrix post after a push timeout", send.calls)
        check(queue is None or queue.count() == 0, "nothing queued after a timeout")


def test_a_failed_push_is_queued_for_the_home_room_and_posts_once():
    send = FakeSend()
    box, queue, _clock = make_box(send, "q-push-fail")
    set_push(box, FakePush({"error": "push failed: HTTP 502"}), lambda: "")
    reply = box.handle(req(target="push", message="hello"))
    check(
        reply.get("ok") is True
        and reply.get("queued") is True
        and reply["result"].get("fallback") == "matrix"
        and "HTTP 502" in reply["result"].get("reason", ""),
        "queued shape plus fallback and reason",
        reply,
    )
    check(send.calls == [], "answered without a synchronous Matrix send", send.calls)
    check(queue.count() == 1, "one queued post")
    item = queue.load(queue.names()[0])
    check(
        item["target"] == "matrix"
        and item["text_only"] is True
        and item["message"] == "hello",
        "queued as a text-only home room post",
        item,
    )
    # the drain sends it exactly once
    box.rooms.clear()
    while queue.count():
        if box.drain_once() is None:
            break
    check(len(send.calls) == 1, "the queue posts it once", send.calls)


def test_push_timeout_setting_and_the_adapter_timeout_flag():
    check(plugin.channel_timeout_s({}) == plugin.CHANNEL_SEND_TIMEOUT_S, "default")
    check(
        plugin.CHANNEL_SEND_TIMEOUT_S < plugin.SEND_TIMEOUT_S,
        "shorter than a Matrix send",
    )
    for raw, want in (
        ("5", 5.0),
        ("0", 20.0),
        ("-1", 20.0),
        ("x", 20.0),
        ("inf", 20.0),
    ):
        got = plugin.channel_timeout_s({"HERMES_MATRIX_OUTBOX_PUSH_TIMEOUT": raw})
        check(got == want, f"push timeout {raw!r}", got)
    import asyncio
    import types

    class Slow:
        is_connected = True

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            await asyncio.sleep(2)
            return types.SimpleNamespace(success=True, error=None)

    start = time.monotonic()
    with mock.patch.dict(os.environ, {"HERMES_MATRIX_OUTBOX_PUSH_TIMEOUT": "0.2"}):
        out = run_push_send(Slow(), "m", timeout=None)
    check(
        out.get("timed_out") is True and "error" in out,
        "slow adapter is timed_out",
        out,
    )
    check(time.monotonic() - start < 1.5, "returned at the push budget")


class TgAdapter:
    """A fake `telegram` adapter: records (chat, text), answers a SendResult-like object."""

    is_connected = True

    def __init__(self, ok=True, exc=None):
        self.sent, self.ok, self.exc = [], ok, exc

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        import types

        self.sent.append((chat_id, content))
        if self.exc:
            raise self.exc
        return types.SimpleNamespace(
            success=self.ok, error=None if self.ok else "blocked"
        )


def test_another_platform_with_an_explicit_chat():
    tg = TgAdapter()
    out = run_channel({"telegram": tg}, "telegram:-100123", "hello\nMEDIA:/etc/passwd")
    check(out == {"success": True, "platform": "telegram"}, "sent", out)
    check(
        tg.sent == [("-100123", "hello\nMEDIA:/etc/passwd")],
        "explicit chat, verbatim text",
        tg.sent,
    )
    # the explicit chat beats the home channel
    tg = TgAdapter()
    run_channel({"telegram": tg}, "telegram:77", "m", homes={"telegram": "home"})
    check(tg.sent == [("77", "m")], "explicit beats home", tg.sent)


def test_another_platform_uses_its_home_channel():
    tg = TgAdapter()
    out = run_channel({"telegram": tg}, "telegram", "m", homes={"telegram": "999"})
    check(
        out.get("success") is True and tg.sent == [("999", "m")],
        "home channel",
        tg.sent,
    )
    # the push-only default does not apply to another platform
    tg = TgAdapter()
    out = run_channel({"telegram": tg}, "telegram", "m", env_home="phone")
    check(
        "error" in out and "telegram" in out["error"] and "chat id" in out["error"],
        "no home channel is a definite failure naming the platform",
        out,
    )
    check(tg.sent == [], "nothing was sent without a chat id", tg.sent)
    check("chat id" in out["ping"], "the ping says so too", out)


def test_another_platform_failures_name_the_platform():
    out = run_channel({}, "telegram:1", "m")
    check(
        "telegram" in out["error"] and "not connected" in out["error"], "missing", out
    )
    tg = TgAdapter()
    tg.is_connected = False
    out = run_channel({"telegram": tg}, "telegram:1", "m")
    check("telegram" in out["error"] and tg.sent == [], "not connected", out)
    out = run_channel({}, "nosuch:1", "m", known={"push", "telegram"})
    check(
        "nosuch" in out["error"] and "missing or not connected" in out["error"],
        "an unknown platform name is a failure, not an exception",
        out,
    )
    out = run_channel({"telegram": TgAdapter()}, "telegram:1", "m", known=())
    check("error" in out, "Platform() raising is a failure", out)
    out = run_channel({"telegram": TgAdapter(ok=False)}, "telegram:1", "m")
    check(out.get("error") == "telegram failed: blocked", "adapter failure", out)


def test_another_platform_through_the_outbox_falls_back_or_is_uncertain():
    send = FakeSend()
    box, queue, _clock = make_box(send, "q-telegram")
    box.channel_send = lambda t, m: run_channel({"telegram": TgAdapter()}, t, m)
    box.channel_ping = lambda t: gateway_reason_for(t, {"telegram": TgAdapter()})
    reply = box.handle(req(target="telegram:5", message="hello"))
    check(
        reply == {"ok": True, "result": {"success": True, "platform": "telegram"}},
        "sent",
        reply,
    )
    # a platform that is not connected: queued Matrix fallback naming the platform
    box.channel_ping = lambda t: gateway_reason_for(t, {})
    reply = box.handle(req(target="telegram:5", message="hello"))
    check(
        reply.get("queued") is True
        and reply["result"].get("fallback") == "matrix"
        and "telegram" in reply["result"].get("reason", ""),
        "queued fallback names the platform",
        reply,
    )
    check(send.calls == [] and queue.count() == 1, "queued, not sent", send.calls)
    # Platform() raising inside the real check is a fallback too, never an exception
    box.channel_ping = lambda t: gateway_reason_for(
        t, {"telegram": TgAdapter()}, raises=True
    )
    reply = box.handle(req(target="telegram", message="again"))
    check(
        reply.get("ok") is True and reply["result"].get("fallback") == "matrix",
        "raises",
        reply,
    )
    # a timeout is uncertain and names the platform
    box.channel_ping = lambda t: ""
    box.channel_send = lambda t, m: {
        "error": "telegram send still running after 20s",
        "timed_out": True,
    }
    reply = box.handle(req(target="telegram:5", message="x"))
    check(
        reply["result"].get("uncertain") is True
        and reply["result"].get("platform") == "telegram",
        "uncertain",
        reply,
    )
    check(queue.count() == 2, "nothing more queued by a timeout", queue.count())


def gateway_reason_for(target, adapters, raises=False):
    """`gateway_channel_reason` against the same kind of fake runner as `run_channel`."""
    import asyncio
    import types

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    cfg = types.ModuleType("gateway.config")

    def platform(value):
        if raises:
            raise ValueError("bad platform")
        return value

    cfg.Platform = platform
    runner = types.SimpleNamespace(
        _gateway_loop=loop,
        adapters=dict(adapters),
        config=types.SimpleNamespace(get_home_channel=lambda name: None),
    )
    try:
        with (
            mock.patch.dict(
                sys.modules,
                {"gateway": types.ModuleType("gateway"), "gateway.config": cfg},
            ),
            mock.patch.object(plugin, "_runner", lambda: runner),
        ):
            return plugin.gateway_channel_reason(target)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)


def test_ping_for_another_platform():
    box = plugin.Outbox(FakeSend(), live=LIVE)
    box.channel_ping = lambda t: "" if t == "telegram:1" else f"{t} is down"
    check(box.handle(req(type="ping", target="telegram:1")) == {"ok": True}, "ready")
    reply = box.handle(req(type="ping", target="discord"))
    check(
        reply == {"ok": True, "fallback": "matrix", "reason": "discord is down"},
        "down, Matrix up",
        reply,
    )
    check(gateway_reason_for("telegram", {}) != "", "real check: missing adapter")
    check(
        "telegram" in gateway_reason_for("telegram", {}),
        "the reason names the platform",
    )
    check(
        gateway_reason_for("telegram:1", {"telegram": TgAdapter()}) == "",
        "real check: ready",
    )


def test_the_older_push_timeout_name_is_an_alias():
    env = {"HERMES_MATRIX_OUTBOX_PUSH_TIMEOUT": "7"}
    check(plugin.channel_timeout_s(env) == 7.0, "old name works")
    env["HERMES_MATRIX_OUTBOX_CHANNEL_TIMEOUT"] = "3"
    check(plugin.channel_timeout_s(env) == 3.0, "new name wins")
    env["HERMES_MATRIX_OUTBOX_CHANNEL_TIMEOUT"] = "bad"
    check(plugin.channel_timeout_s(env) == 7.0, "a bad new value falls to the old one")


def test_ping_with_target_push():
    box = push_box(FakeSend(), FakePush(), reason="")
    check(box.handle(req(type="ping", target="push")) == {"ok": True}, "push ready")
    box = push_box(
        FakeSend(),
        FakePush(),
        reason="the gateway's push adapter is missing or not connected",
    )
    reply = box.handle(req(type="ping", target="push"))
    check(
        reply
        == {
            "ok": True,
            "fallback": "matrix",
            "reason": "the gateway's push adapter is missing or not connected",
        },
        "push down, Matrix up: says it would fall back",
        reply,
    )
    check(box.handle(req(type="ping")) == {"ok": True}, "a plain ping ignores push")
    box = push_box(FakeSend(), FakePush(), reason="push down", live=lambda: False)
    reply = box.handle(req(type="ping", target="push"))
    check(
        reply.get("ok") is False and "not connected" in reply["error"],
        "neither ready",
        reply,
    )
    check(
        box.handle(req(type="ping", target="matrix")).get("ok") is False,
        "a matrix ping is the plain one",
    )
    box = push_box(
        FakeSend(), FakePush(), push_ping=mock.Mock(side_effect=KeyError("x"))
    )
    reply = box.handle(req(type="ping", target="push"))
    check(
        reply.get("fallback") == "matrix" and "KeyError" in reply["reason"],
        "a raising check falls back",
        reply,
    )


for name, fn in list(globals().items()):
    if name.startswith("test_"):
        fn()
print(
    f"ok: matrix-outbox ({'all checks passed' if not failures else str(failures) + ' failures'})"
)
sys.exit(1 if failures else 0)
