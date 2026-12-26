#!/usr/bin/env python3
"""The phone endpoint: device tokens and the iris-phone command, WAV input, the warm
transcriber child, the brain that runs one request through the local commands, the fast
tier and Hermes, the HTTP server, and start().
Run: python3 -I services/iris-voice-relay/tests/test_phone.py (from the repo root)."""

import base64
import contextlib
import http.client
import http.server
import importlib.util
import io
import itertools
import json
import os
import pathlib
import socket
import stat
import sys
import tempfile
import threading
import time
import wave

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker

HERE = pathlib.Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE.parent / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # the relay's start_phone passes sys.modules[__name__]
    spec.loader.exec_module(mod)
    return mod


m = load("iris_voice_relay")
p = load("iris_phone")
_serve_forever = http.server.ThreadingHTTPServer.serve_forever


def _quick_serve_forever(self, poll_interval=0.01):
    """`shutdown()` waits for the serving loop to look at its stop flag, which it does every
    poll_interval: the default 0.5 s made every server these tests close cost half a second."""
    _serve_forever(self, poll_interval)


http.server.ThreadingHTTPServer.serve_forever = _quick_serve_forever
LOGS = []
m.log = LOGS.append
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-phone-test-"))
REAL_UNIT_CANDIDATES = p.unit_candidates
NO_UNIT = TMP / "no-such-dir" / "iris-listen.service"
p.unit_candidates = lambda: [NO_UNIT]  # no test reads the machine's own listener unit
REAL_TOKENS = pathlib.Path.home() / ".config/iris/phone-tokens"
REAL_TOKENS_BEFORE = REAL_TOKENS.stat().st_mtime_ns if REAL_TOKENS.exists() else None


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def raised(kind, fn, *args, **kw):
    """The exception of type `kind` that fn(*args, **kw) raises, None if it returns."""
    try:
        fn(*args, **kw)
    except kind as e:
        return e
    return None


@contextlib.contextmanager
def saved_env():
    """The environment as it is now is restored on exit."""
    saved = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def tmp_file(name="tokens"):
    """A token file path inside a fresh directory that does not exist yet."""
    return TMP / tempfile.mkdtemp(dir=TMP) / "config" / name


def run_cli(*argv):
    """(exit status, stdout, stderr) of the iris-phone command."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = p.main(list(argv))
    return code, out.getvalue(), err.getvalue()


# ---- tokens ---------------------------------------------------------------------------------


def test_a_token_is_stored_only_as_a_hash():
    path = tmp_file()
    token = p.add_token(path, "pixel")
    check(len(token) >= 32, f"token {len(token)} chars")
    text = path.read_text()
    check(token not in text, "the token itself is in the file")
    check(text == f"{p.hash_token(token)} pixel\n", f"file: {text!r}")
    check(len(p.hash_token(token)) == 64, "not a sha256 hex digest")
    check(stat.S_IMODE(path.stat().st_mode) == 0o600, "file mode")
    check(stat.S_IMODE(path.parent.stat().st_mode) == 0o700, "directory mode")
    check(not [f for f in path.parent.iterdir() if f != path], "temp file left behind")


def test_names_are_unique_and_plain():
    path = tmp_file()
    p.add_token(path, "watch")
    for name, why in (
        ("watch", "duplicate"),
        ("a b", "space"),
        ("", "empty"),
        ("x" * 33, "long"),
    ):
        check(raised(p.TokenError, p.add_token, path, name), f"accepted a {why} name")
    check(p.list_tokens(path) == ["watch"], f"{p.list_tokens(path)}")


def test_check_token_finds_the_device_and_a_revoke_needs_no_restart():
    path = tmp_file()
    a, b = p.add_token(path, "pixel"), p.add_token(path, "watch")
    check(p.check_token(path, a) == "pixel", "right token a")
    check(p.check_token(path, b) == "watch", "right token b")
    for wrong in ("", None, "nope", a + "x", a[:-1]):
        check(p.check_token(path, wrong) is None, f"accepted {wrong!r}")
    check(p.revoke_token(path, "pixel") is True, "revoke")
    check(p.check_token(path, a) is None, "a revoked token still works")
    check(p.check_token(path, b) == "watch", "the other device was affected")
    check(p.revoke_token(path, "pixel") is False, "revoking twice")
    check(p.check_token(tmp_file(), a) is None, "a missing file accepted a token")


def test_a_token_is_compared_in_constant_time_against_every_entry():
    path = tmp_file()
    first, second = p.add_token(path, "one"), p.add_token(path, "two")
    calls = []
    real = p.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    p.hmac.compare_digest = spy
    try:
        check(p.check_token(path, first) == "one", "the first device")
        check(len(calls) == 2, f"a match stopped the comparing early: {len(calls)}")
        del calls[:]
        check(p.check_token(path, "nope") is None and len(calls) == 2, "a miss")
        check(all(len(h) == 64 for pair in calls for h in pair), "hashes are compared")
        check(p.check_token(path, second) == "two", "the second device")
    finally:
        p.hmac.compare_digest = real


def test_malformed_lines_are_skipped():
    path = tmp_file()
    token = p.add_token(path, "good")
    with open(path, "a") as f:
        f.write(
            "not a hash line\n\n" + "zz" * 32 + " nothex\n" + "a" * 64 + " bad name!\n"
        )
        f.write("b" * 64 + "\n" + "c" * 64 + " a b\n")
    check(p.list_tokens(path) == ["good"], f"{p.list_tokens(path)}")
    check(p.check_token(path, token) == "good", "the good line was lost")


def test_the_command_exit_codes():
    path = str(tmp_file())
    code, out, err = run_cli("--tokens", path, "add", "pixel")
    token = out.strip()
    check(code == 0 and p.check_token(path, token) == "pixel", f"add: {code} {out!r}")
    check(out.strip() == token and "\n" not in out.strip(), "stdout is the token alone")
    check("hash" in err and token not in err, f"note: {err!r}")
    code, _, err = run_cli("--tokens", path, "add", "pixel")
    check(code == 1 and "already" in err, f"duplicate add: {code} {err!r}")
    check(run_cli("--tokens", path, "add", "bad name")[0] == 1, "bad name")
    code, out, _ = run_cli("--tokens", path, "list")
    check(code == 0 and out.split() == ["pixel"], f"list: {code} {out!r}")
    check(token not in out, "list shows the token")
    check(run_cli("--tokens", path, "revoke", "nobody")[0] == 1, "unknown revoke")
    check(run_cli("--tokens", path, "revoke", "pixel")[0] == 0, "revoke")
    check(p.check_token(path, token) is None, "revoked via the command, still works")
    check(run_cli("--tokens", path, "list")[1] == "", "list after revoke")
    check(run_cli()[0] == 2, "no subcommand is a usage error")
    check(run_cli("frobnicate")[0] == 2, "unknown subcommand")
    check(run_cli("--help")[0] == 0, "--help")


def test_the_port_setting():
    with saved_env():
        os.environ.pop("IRIS_PHONE_PORT", None)
        check(p.port_setting() == 8651, "default port")
        for off in ("0", "", "  "):
            os.environ["IRIS_PHONE_PORT"] = off
            check(p.port_setting() is None, f"{off!r} should turn it off")
        os.environ["IRIS_PHONE_PORT"] = "9000"
        check(p.port_setting() == 9000, "port 9000")
        for bad in ("abc", "70000", "-1"):
            os.environ["IRIS_PHONE_PORT"] = bad
            check(raised(ValueError, p.port_setting), f"port {bad} accepted")


FIXTURE_UNIT = """[Unit]
Description=Iris voice listener
# Environment=HOTWORDS_FILE=/comment/is/not/read

[Service]
Environment=M=%h/models
Environment=HOTWORDS_FILE=%h/.local/share/iris/hotwords-iris.txt
# a comment between the settings
Environment="HOTWORDS_SCORE=4.0"
Environment=BPE_VOCAB=%h/.local/share/iris/unified.bpe.vocab
Environment=SRC=alsa_input.usb-EMEET
ExecStart=/bin/bash -c 'set -o pipefail; pw-record --target "$SRC" --raw - | exec %h/.local/bin/iris-listen "$M/kws-model" %h/.local/share/iris/keywords-iris.txt "$M/parakeet-unified-int8"'
# ExecStart=/bin/bash -c 'exec iris-listen "/a" /b "/comment/model"'
Restart=on-failure
"""


def write_unit(text, name="iris-listen.service", dropins=()):
    """A unit file in a fresh directory, with `dropins` {file name: text} in <unit>.d."""
    unit = TMP / tempfile.mkdtemp(dir=TMP) / name
    unit.write_text(text)
    if dropins:
        (unit.parent / (name + ".d")).mkdir()
        for conf, body in dropins.items():
            (unit.parent / (name + ".d") / conf).write_text(body)
    return unit


def test_the_listener_unit_gives_the_recogniser_settings():
    home = str(pathlib.Path.home())
    model, settings = p.parse_unit(FIXTURE_UNIT)
    check(model == f"{home}/models/parakeet-unified-int8", f"{model}")
    check(
        settings
        == {
            "HOTWORDS_FILE": f"{home}/.local/share/iris/hotwords-iris.txt",
            "HOTWORDS_SCORE": "4.0",
            "BPE_VOCAB": f"{home}/.local/share/iris/unified.bpe.vocab",
        },
        f"{settings}",
    )
    check(
        "SRC" not in settings and "M" not in settings, "a setting the unit does not own"
    )
    # odd text never raises, and a unit with no iris-listen command names no model
    for odd in ("", "garbage \x00 \n=\n", "[Service]\nExecStart=/bin/true\n"):
        check(p.parse_unit(odd) == (None, {}), f"{odd!r}")
    # braces, a later assignment over an earlier one, an unknown variable left as written
    model, _ = p.parse_unit(
        "Environment=M=/old\nEnvironment=M=/new\n"
        "ExecStart=/bin/sh -c 'iris-listen /k /w \"${M}/dir\"'\n"
    )
    check(model == "/new/dir", f"{model}")
    model, _ = p.parse_unit("ExecStart=iris-listen /k /w $UNSET/dir\n")
    check(model == "$UNSET/dir", f"{model}")
    check(p.expand("%h/x%%y", {}) == f"{home}/x%y", "specifiers")


def test_the_unit_named_by_the_override_comes_before_the_installed_one():
    installed = pathlib.Path.home() / ".config/systemd/user/iris-listen.service"
    with saved_env():
        os.environ.pop("IRIS_LISTEN_UNIT", None)
        check(REAL_UNIT_CANDIDATES() == [installed], f"{REAL_UNIT_CANDIDATES()}")
        os.environ["IRIS_LISTEN_UNIT"] = "/some/checkout/iris-listen.service"
        found = REAL_UNIT_CANDIDATES()
        check(
            found == [pathlib.Path(os.environ["IRIS_LISTEN_UNIT"]), installed],
            f"{found}",
        )
        os.environ.pop("IRIS_PHONE_PARAKEET", None)
        a = write_unit(FIXTURE_UNIT)
        b = write_unit(FIXTURE_UNIT.replace("parakeet-unified-int8", "other"))
        check(
            p.recogniser_settings([a, b])[0].endswith("parakeet-unified-int8"), "first"
        )
        check(p.recogniser_settings([TMP / "gone", b])[0].endswith("/other"), "second")
        check(
            p.recogniser_settings([TMP / "gone", TMP / "gone2"]) == (None, {}), "none"
        )
        d = write_unit(
            FIXTURE_UNIT, dropins={"10-a.conf": "[Service]\nEnvironment=M=/o1\n"}
        )
        (d.parent / "iris-listen.service.d" / "20-b.conf").write_text(
            "[Service]\nEnvironment=M=/o2\nEnvironment=HOTWORDS_SCORE=5.5\n"
        )
        model, settings = p.recogniser_settings([d])
        check(
            model == "/o2/parakeet-unified-int8", f"a drop-in did not override: {model}"
        )
        check(settings["HOTWORDS_SCORE"] == "5.5", f"{settings}")


def test_the_transcriber_settings():
    with saved_env():
        os.environ.pop("IRIS_PHONE_PARAKEET", None)
        unit = write_unit(FIXTURE_UNIT)
        model, settings = p.recogniser_settings([unit])
        check(model.endswith("/models/parakeet-unified-int8"), f"{model}")
        # IRIS_PHONE_PARAKEET wins over the unit
        os.environ["IRIS_PHONE_PARAKEET"] = "/x/parakeet"
        check(p.recogniser_settings([unit])[0] == "/x/parakeet", "the override lost")
        # the relay's own environment wins over the unit, which fills in the rest
        os.environ.pop("HOTWORDS_FILE", None)
        os.environ.pop("HOTWORDS_SCORE", None)
        os.environ["BPE_VOCAB"] = "/set/by/the/caller"
        env = p.transcriber_env(settings)
        check(env["HOTWORDS_FILE"].endswith("/hotwords-iris.txt"), f"{env}")
        check(env["HOTWORDS_SCORE"] == "4.0", "the unit's score")
        check(env["BPE_VOCAB"] == "/set/by/the/caller", "the caller's vocabulary lost")
        os.environ["IRIS_LISTEN_BIN"] = "/x/iris-listen"
        expected = ["nice", "-n", "10", "/x/iris-listen", "--transcribe", "/x/parakeet"]
        check(
            p.transcriber_cmd("/x/parakeet") == expected,
            f"{p.transcriber_cmd('/x/parakeet')}",
        )
        check(
            p.transcriber_cmd(None) is None and p.transcriber_cmd("") is None, "no dir"
        )
        # below the desk loop: iris-listen and iris-tts run at Nice=5 in their units
        check(int(expected[2]) > 5, "the transcriber must be niced below the desk loop")


def test_a_transcriber_without_a_recogniser_fails_and_starts_nothing():
    started = []
    t = p.Transcriber(None, {}, popen=lambda *a, **k: started.append(a))
    e = raised(p.TranscribeError, t.start)
    check(e is not None and "no recogniser" in str(e), f"{e!r}")
    check(
        raised(p.TranscribeError, t.transcribe, b"\x00\x00") is not None, "transcribe"
    )
    check(not started, "a process was started with no command")
    with saved_env():
        os.environ.pop("IRIS_PHONE_PARAKEET", None)
        del LOGS[:]
        made = p.make_transcriber(m)  # the patched unit_candidates finds no unit
        check(made.cmd is None, f"{made.cmd}")
        check(any("no recogniser settings" in line for line in LOGS), f"{LOGS}")


# ---- WAV in -----------------------------------------------------------------------------------


def make_wav(rate=16000, channels=1, width=2, frames=800):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\x01" * (frames * channels * width))
    return buf.getvalue()


def test_pcm_from_wav():
    pcm = p.pcm_from_wav(make_wav(frames=800))
    check(pcm == b"\x01" * 1600, f"{len(pcm)} bytes")
    refused = {
        "stereo": make_wav(channels=2),
        "8-bit": make_wav(width=1),
        "44.1 kHz": make_wav(rate=44100),
        "garbage": b"hello, this is not a wav file",
        "empty": b"",
        "no audio": make_wav(frames=0),
        "truncated header": make_wav()[:20],
    }
    for why, data in refused.items():
        err = raised(ValueError, p.pcm_from_wav, data)
        check(err is not None, f"pcm_from_wav accepted {why}")
        check(0 < len(str(err)) < 80, f"{why}: reason {err!s}")


# ---- the transcriber -------------------------------------------------------------------------

FAKE_CHILD = r"""
import os, sys, time
mode, counter = sys.argv[1], sys.argv[2]
n = 1 + (int(open(counter).read()) if os.path.exists(counter) else 0)
open(counter, "w").write(str(n))
if mode == "noready":
    print("hello", flush=True)
    time.sleep(30)
print("READY hotwords", flush=True)
if mode == "deaf":  # never reads its stdin
    time.sleep(30)
while True:
    header = sys.stdin.buffer.readline()
    if not header:
        break
    size = int(header)
    data = sys.stdin.buffer.read(size)
    if mode == "die_first" and n == 1:
        sys.exit(3)
    if mode == "hang":
        time.sleep(30)
    if mode == "bad":
        print("garbage", flush=True)
    elif mode == "empty":
        print("TEXT", flush=True)
    else:
        print(f"TEXT got {len(data)} run {n}", flush=True)
"""


def fake_transcriber(mode="ok", idle_s=0, **kw):
    d = pathlib.Path(tempfile.mkdtemp(dir=TMP))
    script, counter = d / "child.py", d / "count"
    script.write_text(FAKE_CHILD)
    cmd = [sys.executable, "-I", str(script), mode, str(counter)]
    t = p.Transcriber(cmd, dict(os.environ), log=LOGS.append, **kw)
    t.counter, t.idle_s = counter, idle_s
    return t


def launches(t):
    return int(t.counter.read_text()) if t.counter.exists() else 0


def test_the_transcriber_answers_requests_in_order_with_one_child():
    t = fake_transcriber()
    try:
        check(t.transcribe(b"\x00" * 4) == "got 4 run 1", "first request")
        check(t.transcribe(b"\x00" * 6) == "got 6 run 1", "second request, same child")
        check(launches(t) == 1, f"{launches(t)} launches")
    finally:
        t.close()
    check(t.child is None, "close left a child")


def test_a_child_that_dies_is_restarted_by_the_next_request():
    t = fake_transcriber("die_first")
    try:
        check(
            raised(p.TranscribeError, t.transcribe, b"\x00" * 4),
            "a dead child did not raise TranscribeError",
        )
        check(t.child is None, "the dead child was kept")
        check(t.transcribe(b"\x00" * 4) == "got 4 run 2", "the next request restarts")
    finally:
        t.close()


def test_a_bad_reply_a_silent_child_and_a_missing_ready_fail_the_request():
    for mode, kw in (
        ("bad", {}),
        ("hang", {"reply_s": 0.5}),
        ("noready", {"ready_s": 0.5}),
    ):
        t = fake_transcriber(mode, **kw)
        started = time.monotonic()
        failed = raised(p.TranscribeError, t.transcribe, b"\x00" * 4)
        t.close()
        check(failed, f"{mode} did not raise TranscribeError")
        check(t.child is None, f"{mode}: child kept")
        check(time.monotonic() - started < 10, f"{mode}: took too long")
    t = fake_transcriber("empty")
    try:
        check(t.transcribe(b"\x00" * 4) == "", "a bare TEXT line is no words")
    finally:
        t.close()
    t = p.Transcriber(["/nonexistent/iris-listen"], {}, log=LOGS.append)
    check(
        raised(p.TranscribeError, t.transcribe, b"\x00" * 4),
        "a missing binary did not raise TranscribeError",
    )


def wait_for(condition, what, seconds=10):
    end = time.monotonic() + seconds
    while not condition():
        check(time.monotonic() < end, what)
        time.sleep(0.01)


def test_an_idle_transcriber_is_unloaded_and_the_next_request_loads_it_again():
    t = fake_transcriber(idle_s=0.3)
    try:
        check(not t.loaded(), "loaded before anything was asked")
        check(t.transcribe(b"\x00" * 4) == "got 4 run 1", "first request")
        child = t.child
        check(t.loaded(), "not loaded after a request")
        wait_for(lambda: t.child is None, "an idle child was kept")
        wait_for(lambda: child.poll() is not None, "the child still runs")
        check(launches(t) == 1, "it was started again with nothing to do")
        check(t.transcribe(b"\x00" * 6) == "got 6 run 2", "the request after it")
    finally:
        t.close()


def test_a_transcriber_in_use_is_not_unloaded():
    t = fake_transcriber(idle_s=0.5)
    try:
        end = time.monotonic() + 1.5
        while time.monotonic() < end:  # three times the idle time, never idle for it
            check(
                t.transcribe(b"\x00" * 4) == "got 4 run 1", "unloaded between requests"
            )
            time.sleep(0.05)
    finally:
        t.close()


def test_an_idle_time_of_zero_keeps_the_transcriber():
    t = fake_transcriber()
    before = threading.active_count()
    try:
        t.start()
        time.sleep(0.2)
        check(t.loaded(), "unloaded with no idle time set")
        check(threading.active_count() <= before + 1, "a thread waits for nothing")
    finally:
        t.close()


def test_a_child_that_took_the_place_of_another_is_unloaded_when_idle():
    t = fake_transcriber(idle_s=0.4)
    try:
        t.start()
        other = fake_transcriber()
        t.replace((other.cmd, other.env))
        check(launches(other) == 1 and t.loaded(), "the other child did not take over")
        wait_for(lambda: t.child is None, "the child that took over was kept")
        check(t.transcribe(b"\x00" * 4) == "got 4 run 2", "the settings it came with")
        check(launches(t) == 1, "the old settings were loaded again")
    finally:
        t.close()


def test_the_idle_setting():
    with saved_env():
        for raw, want in (
            (None, 0),  # off unless it is asked for
            ("", 0),
            ("90", 90),
            ("0", 0),
            ("-5", 0),
            ("nan", 0),
            ("inf", 0),
            ("soon", 0),
        ):
            os.environ.pop("IRIS_PHONE_IDLE_S", None)
            if raw is not None:
                os.environ["IRIS_PHONE_IDLE_S"] = raw
            check(p.idle_setting() == want, f"{raw!r}: {p.idle_setting()}")
            check(p.make_transcriber(m).idle_s == want, f"{raw!r} is not used")


def test_audio_the_protocol_refuses_is_refused_before_anything_starts():
    t = fake_transcriber()
    for pcm in (b"", b"\x00" * 3, b"\x00" * (p.PCM_MAX + 2)):
        check(raised(ValueError, t.transcribe, pcm), f"{len(pcm)} bytes accepted")
    check(launches(t) == 0 and t.child is None, "a child was started for refused audio")


# ---- the brain: a real Relay with its outside world faked -----------------------------------

API_CALLS = []  # (method, path, body)
SCRIPT = []  # one dict per run Hermes will be asked for: output, status, events, gate
RUNS = {}  # run id -> that dict
POSTS = []  # what the room was sent
ROOMS = []  # the room of each post, in step with POSTS
START_ERRORS = []
DEFAULT_EVENTS = [{"event": "message.delta", "delta": "x"}, {"event": "run.completed"}]


def fake_api(method, path, body=None, timeout=30):
    API_CALLS.append((method, path, body))
    if method == "GET":
        run = RUNS[path.rsplit("/", 1)[1]]
        return {
            "status": run.get("status", "completed"),
            "output": run.get("output", ""),
        }
    if path == "/v1/runs":
        if START_ERRORS:
            raise START_ERRORS.pop(0)
        rid = f"r{len(RUNS) + 1}"
        RUNS[rid] = SCRIPT.pop(0) if SCRIPT else {"output": "Fine."}
        return {"run_id": rid}
    return {}


def fake_read_events(rid, events):
    run = RUNS[rid]
    if "gate" in run:
        run["gate"].wait(10)
    for ev in run.get("events", DEFAULT_EVENTS):
        events.put(ev)
    events.put({"event": "relay.stream_closed"})


m.api, m.read_events = fake_api, fake_read_events


class FakeStream:
    def __init__(self, chunks, status=200):
        self.status = status
        self.lines = [
            f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n".encode()
            for c in chunks
        ] + [b"\n", b"data: [DONE]\n"]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def readline(self):
        return self.lines.pop(0) if self.lines else b""


class FakePost:
    def __init__(self, *streams, error=None):
        self.streams, self.error, self.calls = list(streams), error, []

    def __call__(self, url, body, timeout):
        self.calls.append((url, body, timeout))
        if self.error is not None:
            raise self.error
        return self.streams.pop(0)


def forbidden(*args, **kwargs):
    raise SystemExit(f"FAIL real subprocess started: {args}")


def sandbox(fast=None):
    """A Relay and a brain with every outside call faked. `fast` is a FakePost; None
    leaves the fast tier off."""
    os.environ["IRIS_FAST_URL"] = "http://fast.test/v1/chat/completions"
    os.environ.pop("IRIS_FAST", None)
    os.environ["IRIS_VOICE_REASONING"] = ""
    del API_CALLS[:], SCRIPT[:], POSTS[:], ROOMS[:], START_ERRORS[:], LOGS[:]
    RUNS.clear()
    r = m.Relay()
    r.voice.post = lambda text, media=None, room=m.NOTES_ROOM: (
        POSTS.append(text),
        ROOMS.append(room),
    )
    r.fast.weather = lambda: ""
    r.local.runner = forbidden
    if fast is None:
        r.fast.off_until = time.time() + 10_000
    else:
        r.fast.post = fast
    return r, p.PhoneBrain(r, m, None, sleep=lambda s: None)


def hermes_bodies():
    return [c[2] for c in API_CALLS if c[:2] == ("POST", "/v1/runs")]


def not_logged(*words):
    journal = "\n".join(LOGS).lower()
    for word in words:
        check(word.lower() not in journal, f"{word!r} was logged: {LOGS}")


def test_a_local_intent_runs_in_the_request_thread():
    r, brain = sandbox(FakePost())
    calls = []
    r.local.do_time = lambda intent: calls.append(intent.name) or "It is noon."
    out = brain.ask("pixel", "what time is it")
    check(out["path"] == "local" and out["reply"] == "It is noon.", f"{out}")
    check(
        out["spoken"] == "It is noon." and out["transcript"] == "what time is it",
        f"{out}",
    )
    check(calls == ["time"], f"handler calls {calls}")
    check(r.history[-1][1:] == ("what time is it", "It is noon."), f"{r.history}")
    check(
        POSTS == ["You (phone, pixel): what time is it", "Iris: It is noon."],
        f"{POSTS}",
    )
    check(
        API_CALLS == [] and r.fast.post.calls == [], "Hermes or the fast tier was asked"
    )
    check(r.runs == {}, "a phone request is in relay.runs")


def test_a_handler_that_returns_nothing_says_done_and_one_that_raises_is_answered():
    r, brain = sandbox()
    r.local.do_time = lambda intent: None
    check(brain.ask("pixel", "what time is it")["reply"] == "Done.", "None is Done.")

    def boom(intent):
        raise FileNotFoundError("playerctl")

    r.local.do_time = boom
    out = brain.ask("pixel", "what time is it")
    check(
        out["reply"] == "playerctl isn't installed." and out["path"] == "local",
        f"{out}",
    )


def test_a_local_handler_that_declines_falls_through():
    r, brain = sandbox()
    r.local.do_time = lambda intent: m.DECLINE
    SCRIPT.append({"output": "Half past two."})
    out = brain.ask("pixel", "what time is it")
    check(out["path"] == "hermes" and out["reply"] == "Half past two.", f"{out}")
    check(hermes_bodies()[0]["input"] == "what time is it", f"{hermes_bodies()}")


def test_the_fast_tier_answers_with_an_answer_header():
    post = FakePost(
        FakeStream(
            [
                "=> answer\n",
                "The capital of Australia",
                " is Canberra. ",
                "It is inland.",
            ]
        )
    )
    r, brain = sandbox(post)
    r.add_exchange("hello", "Hi there.")
    out = brain.ask("pixel", "what is the capital of Australia")
    check(out["path"] == "fast", f"{out}")
    check(
        out["reply"] == "The capital of Australia is Canberra. It is inland.", f"{out}"
    )
    url, body, timeout = post.calls[0]
    check(url == m.fast_url() and timeout == m.FAST_FIRST_S, f"{url} {timeout}")
    check(
        body["messages"][-1]["role"] == "user"
        and body["messages"][-1]["content"].startswith("[Now: ")
        and body["messages"][-1]["content"].endswith(
            "]\n\nwhat is the capital of Australia"
        ),
        "last message",
    )
    check(
        {"role": "assistant", "content": "Hi there."} in body["messages"],
        "history missing",
    )
    check(API_CALLS == [] and r.runs == {}, "Hermes was asked or a run was registered")
    check("=>" not in out["reply"] + out["spoken"] + "".join(POSTS), "header leaked")
    check(
        r.history[-1][1:] == ("what is the capital of Australia", out["reply"]),
        "history",
    )
    check(r.fast.last_request > 0, "last_request not set")


def test_a_quoted_header_and_a_stall_only_answer():
    _, brain = sandbox(FakePost(FakeStream(['"=> answer"\n', "Paris."])))
    check(brain.ask("pixel", "capital of france")["reply"] == "Paris.", "quoted header")
    _, brain = sandbox(FakePost(FakeStream(["=> answer\n", "One moment."])))
    SCRIPT.append({"output": "Handled."})
    out = brain.ask("pixel", "capital of france")
    check(
        out["path"] == "hermes" and hermes_bodies()[0]["input"] == "capital of france",
        f"{out}",
    )
    _r, brain = sandbox(FakePost(FakeStream(["Let me check. ", "It is Paris."])))
    check(
        brain.ask("pixel", "capital of france")["reply"] == "It is Paris.",
        "stall dropped",
    )


def test_a_hermes_route_passes_the_repair_to_hermes():
    post = FakePost(FakeStream(["=> hermes: check the Argus alerts"]))
    _r, brain = sandbox(post)
    SCRIPT.append({"output": "No alerts."})
    out = brain.ask("pixel", "check the arguss alerts")
    check(out["path"] == "hermes" and out["reply"] == "No alerts.", f"{out}")
    body = hermes_bodies()[0]
    check(
        body["input"] == "check the Argus alerts (heard as: check the arguss alerts)",
        f"{body['input']}",
    )
    check("model" not in body, "a hermes route named a model")


def test_a_lookup_route_runs_on_the_lookup_model():
    os.environ.pop("IRIS_LOOKUP_MODEL", None)
    os.environ.pop("IRIS_LOOKUP_PROVIDER", None)
    _r, brain = sandbox(FakePost(FakeStream(["=> lookup: what is the news today"])))
    SCRIPT.append({"output": "Nothing much."})
    brain.ask("pixel", "what is the news today")
    body = hermes_bodies()[0]
    check(
        body["model"] == m.lookup_model() and body["provider"] == m.lookup_provider(),
        f"{body}",
    )
    check(
        body["input"] == "what is the news today", "unrepaired lookup changed the input"
    )


def test_a_drop_or_an_unknown_route_still_goes_to_hermes_with_his_words():
    for header in ("=> drop", "=> banana: whatever"):
        _, brain = sandbox(FakePost(FakeStream([header])))
        SCRIPT.append({"output": "Okay."})
        out = brain.ask("pixel", "turn it up a bit now")
        check(
            out["path"] == "hermes"
            and hermes_bodies()[0]["input"] == "turn it up a bit now",
            f"{header}: {out}",
        )
    _r, brain = sandbox(FakePost(FakeStream(["ESCALATE"])))
    SCRIPT.append({"output": "Okay."})
    check(brain.ask("pixel", "read my mail")["path"] == "hermes", "ESCALATE")


def test_a_repair_that_is_a_local_command_runs_locally():
    r, brain = sandbox(
        FakePost(FakeStream(["=> hermes: set a timer for five minutes"]))
    )
    calls = []
    r.local.do_timer_set = lambda intent: calls.append(intent.args["n"]) or "Timer set."
    out = brain.ask("pixel", "send a name up for five minutes")
    check(
        out["path"] == "local" and out["reply"] == "Timer set." and calls == ["five"],
        f"{out} {calls}",
    )
    check(API_CALLS == [], "Hermes was asked")
    r, brain = sandbox(
        FakePost(FakeStream(["=> hermes: set a timer for five minutes"]))
    )
    r.local.do_timer_set = lambda intent: m.DECLINE
    SCRIPT.append({"output": "Done."})
    check(
        brain.ask("pixel", "send a name up for five minutes")["path"] == "hermes",
        "decline",
    )
    check(
        "(heard as:" in hermes_bodies()[0]["input"], "the repair was lost on a decline"
    )


def test_a_failing_fast_tier_trips_and_goes_to_hermes():
    for post in (
        FakePost(error=OSError("down")),
        FakePost(error=ValueError("bad")),
        FakePost(FakeStream([], status=503)),
    ):
        r, brain = sandbox(post)
        SCRIPT.append({"output": "From Hermes."})
        out = brain.ask("pixel", "who wrote hamlet")
        check(out["path"] == "hermes" and out["reply"] == "From Hermes.", f"{out}")
        check(not r.fast.available(), "the breaker did not trip")
        check(hermes_bodies()[0]["input"] == "who wrote hamlet", "his words")


def test_hermes_path_collects_the_output_and_never_enters_runs():
    r, brain = sandbox()
    os.environ["IRIS_VOICE_REASONING"] = "low"
    r.add_exchange("earlier", "Earlier reply.")
    SCRIPT.append({"output": "  It is raining.  "})
    out = brain.ask("pixel", "how is the weather")
    check(out["path"] == "hermes" and out["reply"] == "It is raining.", f"{out}")
    body = hermes_bodies()[0]
    check(body["session_id"].startswith("iris-voice-phone-"), f"{body['session_id']}")
    check(
        body["conversation_history"]
        == [
            {"role": "user", "content": "earlier"},
            {"role": "assistant", "content": "Earlier reply."},
        ],
        f"{body['conversation_history']}",
    )
    check(body["model_options"] == {"reasoning": {"effort": "low"}}, "reasoning")
    check(
        "bg_task.py" in body["instructions"] and "[IGNORE]" not in body["instructions"],
        "instructions",
    )
    check("It is now" in body["instructions"], "the time note is missing")
    check(r.runs == {} and r.waiting == [], "a phone run is in relay.runs")
    check(r.history[-1][1:] == ("how is the weather", "It is raining."), "history")
    check(
        POSTS == ["You (phone, pixel): how is the weather", "Iris: It is raining."],
        f"{POSTS}",
    )
    os.environ["IRIS_VOICE_REASONING"] = ""
    SCRIPT.append({"output": "Again."})
    brain.ask("pixel", "and tomorrow")
    check(
        "model_options" not in hermes_bodies()[1], "model_options with no reasoning set"
    )
    check(
        hermes_bodies()[0]["session_id"] != hermes_bodies()[1]["session_id"],
        "session reused",
    )


def test_ignore_is_the_not_caught_line_and_failures_are_spoken():
    _r, brain = sandbox()
    SCRIPT.append({"output": "[IGNORE]"})
    out = brain.ask("pixel", "something about a TV show")
    check(out["reply"] == m.NOT_CAUGHT and out["path"] == "hermes", f"{out}")
    SCRIPT.append({"output": "", "status": "failed"})
    check(brain.ask("pixel", "do a thing")["reply"] == p.HERMES_DOWN, "failed run")
    START_ERRORS.append(OSError("refused"))
    check(
        brain.ask("pixel", "do another thing")["reply"] == p.HERMES_DOWN,
        "run not started",
    )
    SCRIPT.append({"output": "", "status": "cancelled"})
    check(
        "cancelled" in brain.ask("pixel", "and one more")["reply"],
        "empty cancelled output",
    )


def test_an_approval_request_is_denied_and_reported():
    _r, brain = sandbox()
    SCRIPT.append(
        {
            "output": "I stopped.",
            "events": [
                {"event": "approval.request", "description": "restart nginx"},
                {"event": "run.completed"},
            ],
        }
    )
    out = brain.ask("pixel", "restart the proxy")
    check(
        out["reply"]
        == "That was refused from the phone, so ask again at the desk: restart nginx.",
        f"{out}",
    )
    check("approv" not in out["reply"], "the reply says something waits for approval")
    denies = [c for c in API_CALLS if c[1].endswith("/approval")]
    check(denies == [("POST", "/v1/runs/r1/approval", {"choice": "deny"})], f"{denies}")


def test_a_yes_or_no_question_is_answered_in_the_same_session():
    _r, brain = sandbox()
    SCRIPT.extend(
        [{"output": "I would restart the proxy. Yes or no?"}, {"output": "Restarted."}]
    )
    out = brain.ask("pixel", "restart the proxy")
    check(out["reply"].endswith("Yes or no?"), f"{out}")
    first = hermes_bodies()[0]["session_id"]
    out = brain.ask("pixel", "yes", press=True)
    check(out["path"] == "hermes" and out["reply"] == "Restarted.", f"{out}")
    second = hermes_bodies()[1]
    check(second["session_id"] == first and second["input"] == "yes", f"{second}")
    check("conversation_history" not in second, "the answer carried a history")
    check(brain.pending == {}, "the question stayed open")
    SCRIPT.append({"output": "Hello."})
    brain.ask("pixel", "yes", press=True)
    check(hermes_bodies()[2]["session_id"] != first, "a second yes reused the session")


def test_a_question_lapses_and_belongs_to_its_device():
    _r, brain = sandbox()
    SCRIPT.extend(
        [{"output": "Delete it? Yes or no?"}, {"output": "Ok."}, {"output": "Ok."}]
    )
    brain.ask("pixel", "delete the logs")
    first = hermes_bodies()[0]["session_id"]
    brain.ask("watch", "yes", press=True)
    check(
        hermes_bodies()[1]["session_id"] != first,
        "another device answered the question",
    )
    brain.pending["pixel"]["at"] -= m.YESNO_LAPSE_S + 5
    brain.ask("pixel", "yes", press=True)
    check(hermes_bodies()[2]["session_id"] != first, "a lapsed question was answered")


def test_a_yes_without_a_press_starts_nothing_and_a_press_still_answers():
    _r, brain = sandbox()
    SCRIPT.extend(
        [{"output": "I would restart the proxy. Yes or no?"}, {"output": "Restarted."}]
    )
    out = brain.ask("pixel", "restart the proxy", press=True)
    check(out["asks_yes_no"] is True, f"the reply did not say it waits: {out}")
    first = hermes_bodies()[0]["session_id"]
    for words in ("yes", "do it", "okay sounds good", "you may"):
        out = brain.ask("pixel", words)  # a recording the app started by itself
        check(out["reply"] == p.NEEDS_PRESS and out["path"] == "local", f"{out}")
        check(out["asks_yes_no"] is True, f"{words}: the question was cleared")
    check(len(hermes_bodies()) == 1, "a yes without a press started a run")
    brain.ask("pixel", "yes", press=True)
    check(hermes_bodies()[1]["session_id"] == first, "the press did not answer")


def test_a_no_without_a_press_cancels_and_starts_nothing():
    for words in ("no", "yes, but don't touch the proxy", "wait"):
        _r, brain = sandbox()
        SCRIPT.append({"output": "I would restart the proxy. Yes or no?"})
        brain.ask("pixel", "restart the proxy", press=True)
        out = brain.ask("pixel", words)
        check(out["reply"] == p.NOT_DONE and out["asks_yes_no"] is False, f"{out}")
        check(len(hermes_bodies()) == 1 and brain.pending == {}, f"{words}: a run")


def test_a_reply_that_is_not_a_yes_or_no_question_does_not_wait():
    _r, brain = sandbox()
    SCRIPT.append({"output": "Which one do you mean?"})
    out = brain.ask("pixel", "tell me about the moon")
    check(out["asks_yes_no"] is False and brain.pending == {}, f"{out}")


def test_nothing_heard_is_the_not_caught_line_and_nothing_is_kept():
    for text in ("", "   ", "uh", "okay um so", None):
        r, brain = sandbox(FakePost())
        out = brain.ask("pixel", text)
        check(
            out["path"] == "none" and out["reply"] == m.NOT_CAUGHT, f"{text!r}: {out}"
        )
        check(out["spoken"] == m.NOT_CAUGHT, "spoken")
        check(
            POSTS == [] and r.history == [] and API_CALLS == [],
            f"{text!r} kept something",
        )
        check(r.fast.post.calls == [], "the fast tier was asked about nothing")


def test_a_slow_run_is_answered_at_once_and_its_reply_goes_to_the_room():
    r, brain = sandbox()
    gate = threading.Event()
    SCRIPT.append({"output": "Here is the late answer.", "gate": gate})
    brain.run_s = 0.2
    started = time.monotonic()
    out = brain.ask("pixel", "investigate the thing")
    check(time.monotonic() - started < 5, "the request waited for the run")
    check(out["reply"] == p.STILL_WORKING and out["path"] == "hermes", f"{out}")
    check("Iris: Here is the late answer." not in POSTS, "posted too early")
    gate.set()
    deadline = time.monotonic() + 10
    while "Iris: Here is the late answer." not in POSTS and time.monotonic() < deadline:
        time.sleep(0.05)
    check(
        "Iris: Here is the late answer." in POSTS,
        f"the late reply was never posted: {POSTS}",
    )
    check(r.runs == {}, "a slow phone run is in relay.runs")


def test_what_is_read_out():
    _r, brain = sandbox()
    long_reply = "One. Two. Three. Four. Five."
    check(
        brain.spoken_part(long_reply) == "One. Two. Three.",
        f"{brain.spoken_part(long_reply)}",
    )
    check(brain.spoken_part("done!") == "Done.", "done")
    check(
        brain.spoken_part("**Bold** `code`") == "Bold code",
        f"{brain.spoken_part('**Bold** `code`')}",
    )
    check(
        brain.spoken_part("Friday is open.") == "On Friday is open.",
        "a sentence starting with Friday",
    )


def test_the_journal_never_holds_what_was_said_or_answered():
    r, brain = sandbox(FakePost(FakeStream(["=> hermes: zebra quokka marmalade"])))
    SCRIPT.append({"output": "The xylophone answer."})
    brain.ask("pixel", "zebra quokka marmalade")
    r, brain2 = sandbox(FakePost(FakeStream(["=> answer\n", "A xylophone fact."])))
    brain2.ask("pixel", "zebra quokka marmalade")
    r, brain3 = sandbox()
    r.local.do_time = lambda intent: "A xylophone time."
    brain3.ask("pixel", "what time is it")
    check(
        any("phone: pixel local" in line for line in LOGS), f"no request line: {LOGS}"
    )
    not_logged("quokka", "marmalade", "xylophone", "what time is it")


def test_phone_instructions():
    text = p.phone_instructions(m)
    for needed in (
        "Yes or no?",
        "bg_task.py",
        "iris-background",
        "Spotify Connect device",
        "heard as:",
        "You are Iris",
    ):
        check(needed in text, f"{needed!r} missing from the phone instructions")
    for banned in (
        "[IGNORE]",
        "TV",
        "merged",
        "your own voice could wake you",
        "{device}",
        "{device_id}",
    ):
        check(banned not in text, f"{banned!r} is in the phone instructions")
    check(text != m.instructions() and "phone or watch" in text, "not the phone text")
    check("Friday is another name he calls you." in text, "the Friday sentence")


# ---- speech out -------------------------------------------------------------------------------


def test_synthesize_uses_a_private_directory_and_removes_it():
    seen = []

    def socket_ok(text, wav):
        seen.append(os.path.dirname(wav))
        pathlib.Path(wav).write_bytes(b"RIFFwav:" + text.encode())
        return True

    m.tts_via_socket, m.tts_via_spawn = socket_ok, forbidden
    check(p.synthesize(m, "hello") == b"RIFFwav:hello", "audio")
    check(not os.path.exists(seen[0]), "the temporary directory stayed")
    spawned = []

    def spawn_ok(text, wav):
        spawned.append(os.path.dirname(wav))
        pathlib.Path(wav).write_bytes(b"RIFFspawn")
        return True

    m.tts_via_socket, m.tts_via_spawn = (lambda t, w: False), spawn_ok
    check(
        p.synthesize(m, "hello") == b"RIFFspawn" and not os.path.exists(spawned[0]),
        "spawn",
    )
    m.tts_via_socket, m.tts_via_spawn = (lambda t, w: False), (lambda t, w: False)
    check(p.synthesize(m, "hello") is None, "failure")
    m.tts_via_socket, m.tts_via_spawn = (lambda t, w: True), (lambda t, w: False)
    check(p.synthesize(m, "hello") is None, "a socket that wrote nothing")


# ---- the HTTP server -------------------------------------------------------------------------


class FakeBrain:
    def __init__(self):
        self.calls, self.presses, self.fail = [], [], False
        self.gate = None  # an Event: ask() waits for it when set
        self.entered = threading.Semaphore(0)  # nosafe: SAFE401

    def ask(self, device, text, press=False):
        self.calls.append((device, text))
        self.presses.append(press)
        if self.gate is not None:
            self.entered.release()
            self.gate.wait(15)
        if self.fail:
            raise RuntimeError("boom")
        return {
            "transcript": text,
            "reply": "Hi. " + text,
            "spoken": "Hi.",
            "path": "hermes",
        }


class FakeTranscriber:
    def __init__(self):
        self.pcm, self.fail = [], False
        self.is_loaded, self.starts, self.idle_s = True, [], 600

    def loaded(self):
        return self.is_loaded

    def start(self):
        self.starts.append(len(self.pcm))

    def transcribe(self, pcm):
        self.pcm.append(pcm)
        if self.fail:
            raise p.TranscribeError("down")
        return "hello world"

    def close(self):
        pass


class Http:
    """A running PhoneServer on an ephemeral port with fakes, and a token for "pixel"."""

    def __init__(self, synth=lambda text: b"RIFFaudio"):
        self.tokens = tmp_file()
        self.token = p.add_token(self.tokens, "pixel")
        self.brain, self.transcriber = FakeBrain(), FakeTranscriber()
        self.server = p.PhoneServer(
            0,
            self.tokens,
            self.brain,
            self.transcriber,
            synth,
            LOGS.append,
        )
        self.server.serve()

    def call(self, method, path, body=None, token="", headers=None):
        """(status, headers, decoded JSON) of one request; `token` "" means the right one,
        None none."""
        head = dict(headers or {})
        token = self.token if token == "" else token
        if token is not None:
            head["Authorization"] = f"Bearer {token}"
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=head)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, resp, json.loads(data) if data else None
        finally:
            conn.close()

    def ask_json(self, obj, **kw):
        return self.call(
            "POST",
            "/v1/ask",
            json.dumps(obj).encode(),
            headers={"Content-Type": "application/json"},
            **kw,
        )

    def ask_wav(self, wav, path="/v1/ask", ctype="audio/wav", **kw):
        return self.call("POST", path, wav, headers={"Content-Type": ctype}, **kw)

    def close(self):
        self.server.close()


@contextlib.contextmanager
def http_server(**kw):
    del LOGS[:]
    h = Http(**kw)
    try:
        yield h
    finally:
        h.close()


def test_http_needs_a_valid_token_everywhere():
    with http_server() as h:
        routes = (
            ("GET", "/v1/ping"),
            ("POST", "/v1/ask"),
            ("GET", "/v1/nope"),
            ("GET", "/iris/v1/ping"),
        )
        for (method, path), token in itertools.product(
            routes, (None, "wrong", h.token + "x")
        ):
            status, resp, body = h.call(method, path, token=token)
            check(
                status == 401 and body == {"error": "unauthorized"},
                f"{method} {path} {token!r}: {status}",
            )
            check(resp.getheader("WWW-Authenticate") == "Bearer", "WWW-Authenticate")
        status, _, _ = h.call(
            "GET", "/v1/ping", token=None, headers={"Authorization": "Basic abc"}
        )
        check(status == 401, "a Basic scheme")
        check(
            h.brain.calls == [] and h.transcriber.pcm == [],
            "an unauthorised request reached the brain",
        )


def test_http_ping_and_the_iris_prefix():
    with http_server() as h:
        for path in ("/v1/ping", "/iris/v1/ping", "/v1/ping?x=1"):
            status, _, body = h.call("GET", path)
            check(
                status == 200 and body == {"ok": True, "device": "pixel"},
                f"{path}: {status} {body}",
            )
        status2, _, _ = h.call(
            "POST",
            "/iris/v1/ask",
            json.dumps({"text": "hi"}).encode(),
            headers={"Content-Type": "application/json"},
        )
        check(status2 == 200, f"/iris/v1/ask: {status2}")
        status3, _, _ = h.ask_wav(make_wav(), path="/iris/v1/ask")
        check(status3 == 200, f"/iris/v1/ask with a WAV: {status3}")
        for method, path in (
            ("GET", "/v1/nope"),
            ("GET", "/iris"),
            ("GET", "/irisx/v1/ping"),
            ("POST", "/v1/ping"),
            ("GET", "/v1/ask"),
            ("GET", "/"),
        ):
            status, _, body = h.call(method, path)
            check(status == 404, f"{method} {path}: {status}")
        p.revoke_token(h.tokens, "pixel")
        status, _, _ = h.call("GET", "/v1/ping")
        check(status == 401, "a revoked token still works on a running server")


def test_http_json_ask():
    with http_server() as h:
        status, resp, body = h.ask_json({"text": "what is up"})
        check(status == 200, f"{status} {body}")
        check(h.brain.calls == [("pixel", "what is up")], f"{h.brain.calls}")
        check(
            body["transcript"] == "what is up" and body["reply"] == "Hi. what is up",
            f"{body}",
        )
        check(body["spoken"] == "Hi." and body["path"] == "hermes", f"{body}")
        check(base64.b64decode(body["audio"]) == b"RIFFaudio", "audio")
        check(isinstance(body["ms"], int) and body["ms"] >= 0, f"ms {body['ms']!r}")
        check(resp.getheader("Content-Type") == "application/json", "content type")
        check(resp.getheader("Cache-Control") == "no-store", "cache control")
        check(
            h.ask_json({"text": "quiet", "audio": False})[2]["audio"] is None,
            "audio false",
        )
        for bad in (
            {},
            {"text": ""},
            {"text": "  "},
            {"text": 5},
            {"text": "x" * 2001},
            {"text": "x", "audio": "yes"},
            {"text": "x", "press": "yes"},
            [1],
        ):
            status = h.ask_json(bad)[0]
            check(status == 400, f"{bad!r}: {status}")
        status, _, _ = h.call(
            "POST",
            "/v1/ask",
            b"{not json",
            headers={"Content-Type": "application/json"},
        )
        check(status == 400, "invalid JSON")
        check(h.ask_json({"text": "x" * 2000})[0] == 200, "2000 characters is allowed")


def test_http_press_reaches_the_brain_only_when_the_client_says_so():
    with http_server() as h:
        h.ask_json({"text": "yes"})
        h.ask_json({"text": "yes", "press": False})
        h.ask_json({"text": "yes", "press": True})
        wav = make_wav(frames=400)
        h.ask_wav(wav)
        h.ask_wav(wav, path="/v1/ask?press=1")
        h.ask_wav(wav, path="/v1/ask?press=0")
        h.ask_wav(wav, path="/v1/ask?press=true")
        check(
            h.brain.presses == [False, False, True, False, True, False, False],
            f"{h.brain.presses}",
        )


def test_http_wav_ask():
    with http_server() as h:
        wav = make_wav(frames=400)
        for ctype in (
            "audio/wav",
            "audio/x-wav",
            "audio/wave",
            "application/octet-stream",
        ):
            status, _, body = h.ask_wav(wav, ctype=ctype)
            check(
                status == 200 and body["transcript"] == "hello world",
                f"{ctype}: {status} {body}",
            )
        check(h.transcriber.pcm[0] == b"\x01" * 800, "the transcriber got other audio")
        check(h.brain.calls[0] == ("pixel", "hello world"), f"{h.brain.calls}")
        check(base64.b64decode(h.ask_wav(wav)[2]["audio"]) == b"RIFFaudio", "audio")
        check(h.ask_wav(wav, path="/v1/ask?audio=0")[2]["audio"] is None, "?audio=0")
        check(
            h.ask_wav(wav, path="/v1/ask?audio=1")[2]["audio"] is not None, "?audio=1"
        )


def test_http_refusals():
    with http_server() as h:
        for why, wav in (
            ("stereo", make_wav(channels=2)),
            ("44.1k", make_wav(rate=44100)),
            ("garbage", b"not a wav"),
        ):
            status, _, body = h.ask_wav(wav)
            check(status == 415 and body["error"], f"{why}: {status} {body}")
        check(h.transcriber.pcm == [], "refused audio reached the transcriber")
        check(
            h.call("POST", "/v1/ask", b"hi", headers={"Content-Type": "text/plain"})[0]
            == 415,
            "text/plain",
        )
        h.transcriber.fail = True
        status, _, body = h.ask_wav(make_wav())
        check(
            status == 503 and body == {"error": "speech to text unavailable"},
            f"{status} {body}",
        )
        h.transcriber.fail = False
        h.brain.fail = True
        status, _, body = h.ask_json({"text": "hi"})
        check(status == 500 and body == {"error": "internal"}, f"{status} {body}")
        check(
            any("RuntimeError" in line for line in LOGS),
            "the 500 was not logged by type",
        )
        h.brain.fail = False
        check(h.ask_json({"text": "hi"})[0] == 200, "the server died after a 500")


def raw_request(h, lines):
    """The status line of a request written by hand (headers only, no body)."""
    with socket.create_connection(("127.0.0.1", h.server.port), timeout=10) as s:
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return s.recv(4096).split(b"\r\n")[0].decode()


def test_a_recording_that_comes_in_loads_an_unloaded_transcriber_meanwhile():
    with http_server() as h:
        wav = make_wav(frames=400)
        check(h.ask_wav(wav)[0] == 200, "with a loaded transcriber")
        check(h.transcriber.starts == [], "a loaded transcriber was started again")
        h.transcriber.is_loaded = False
        check(h.ask_json({"text": "hi"})[0] == 200, "a text request")
        check(h.transcriber.starts == [], "a text request loaded the transcriber")
        head = (
            f"POST /v1/ask HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {h.token}\r\n"
            f"Content-Type: audio/wav\r\nContent-Length: {len(wav)}\r\n\r\n"
        )
        with socket.create_connection(("127.0.0.1", h.server.port), timeout=10) as s:
            s.sendall(head.encode() + wav[:10])
            wait_for(lambda: h.transcriber.starts, "nothing loads during the upload")
            check(h.transcriber.starts == [1], "it was heard before it was all there")
            s.sendall(wav[10:])
            check(b" 200 " in s.recv(4096).split(b"\r\n")[0], "the answer")
        check(len(h.transcriber.pcm) == 2, "the recording was not heard once")
        raw_request(h, ["POST /v1/ask HTTP/1.1", "Host: x", "Content-Type: audio/wav"])
        check(len(h.transcriber.starts) == 1, "a request without a token loaded it")
        h.transcriber.idle_s = 0  # the setting is off
        check(h.ask_wav(wav)[0] == 200, "with the setting off")
        check(len(h.transcriber.starts) == 1, "loaded ahead with the setting off")


def test_http_length_rules():
    with http_server() as h:
        auth = f"Authorization: Bearer {h.token}"
        big = p.BODY_MAX + 1
        line = raw_request(
            h,
            [
                "POST /v1/ask HTTP/1.1",
                "Host: x",
                auth,
                "Content-Type: audio/wav",
                f"Content-Length: {big}",
            ],
        )
        check(" 413 " in line, f"oversized: {line}")
        line = raw_request(
            h, ["POST /v1/ask HTTP/1.1", "Host: x", auth, "Content-Type: audio/wav"]
        )
        check(" 411 " in line, f"no length: {line}")
        line = raw_request(
            h,
            [
                "POST /v1/ask HTTP/1.1",
                "Host: x",
                auth,
                "Content-Type: audio/wav",
                "Content-Length: abc",
            ],
        )
        check(" 411 " in line, f"bad length: {line}")
        check(
            h.transcriber.pcm == [] and h.brain.calls == [],
            "a refused length reached the brain",
        )


def test_http_audio_is_null_when_speech_fails_and_logs_hold_no_secrets():
    with http_server(synth=lambda text: None) as h:
        status, _, body = h.ask_json({"text": "hi"})
        check(
            status == 200 and body["audio"] is None and body["reply"],
            f"{status} {body}",
        )
        h.ask_wav(make_wav(), path="/v1/ask?audio=0&secret=1")
        h.call("GET", "/v1/ping", token="wrongtoken")
        journal = "\n".join(LOGS)
        for secret in (
            h.token,
            "wrongtoken",
            "secret=1",
            "audio=0",
            "hello world",
            "Hi. hi",
        ):
            check(secret not in journal, f"{secret!r} in the journal: {LOGS}")
        check(
            any("POST /v1/ask 200 device pixel" in line for line in LOGS),
            f"no request line: {LOGS}",
        )
        check(any("401" in line for line in LOGS), "no 401 line")


# ---- review fixes: lock, declines, retries, WAV length, bounded writes -----------------------


def test_the_background_note_is_read_with_the_relay_lock_held():
    r, brain = sandbox()
    seen = []
    r.background_text = lambda: seen.append(r.lock.locked()) or ("", [])
    SCRIPT.append({"output": "Fine."})
    brain.ask("pixel", "how is the weather")
    check(seen == [True], f"background_text ran with the lock held? {seen}")
    check(not r.lock.locked(), "the lock was left held")
    # a yes or no answer (a session given) reads the note too, and also under the lock
    seen.clear()
    brain.built_run("yes", None, "iris-voice-phone-1")
    check(seen == [True], f"with a session: {seen}")


def test_a_finished_job_is_marked_mentioned_only_when_the_run_has_started():
    r, brain = sandbox()
    job = ("path", {"id": "job1"})
    r.background_text = lambda: ("[job1 finished]", [job])
    marked = []
    m.mark_mentioned, real = marked.extend, m.mark_mentioned
    try:
        START_ERRORS.append(OSError("refused"))
        brain.ask("pixel", "do a thing")
        check(marked == [], f"a run that never started marked {marked}")
        SCRIPT.append({"output": "Done."})
        brain.ask("pixel", "do a thing")
        check(marked == [job], f"a started run marked {marked}")
        check(
            "[job1 finished]" in hermes_bodies()[-1]["instructions"],
            "the note was not sent",
        )
    finally:
        m.mark_mentioned = real


def test_a_declined_command_goes_straight_to_hermes_with_his_words():
    post = FakePost(FakeStream(["=> answer\n", "From the fast tier."]))
    r, brain = sandbox(post)
    r.local.do_time = lambda intent: m.DECLINE
    SCRIPT.append({"output": "Half past two."})
    out = brain.ask("pixel", "what time is it")
    check(out["path"] == "hermes" and out["reply"] == "Half past two.", f"{out}")
    check(post.calls == [], "a declined command was offered to the fast tier")
    body = hermes_bodies()[0]
    check(body["input"] == "what time is it" and "model" not in body, f"{body}")
    # a repaired command that declines is Hermes's too, with the repair
    post = FakePost(FakeStream(["=> hermes: set a timer for five minutes"]))
    r, brain = sandbox(post)
    r.local.do_timer_set = lambda intent: m.DECLINE
    SCRIPT.append({"output": "Done."})
    brain.ask("pixel", "send a name up for five minutes")
    check(len(post.calls) == 1 and len(hermes_bodies()) == 1, "one fast call, one run")
    check("set a timer for five minutes" in hermes_bodies()[0]["input"], "the repair")


def lookup_brain():
    os.environ.pop("IRIS_LOOKUP_MODEL", None)
    os.environ.pop("IRIS_LOOKUP_PROVIDER", None)
    return sandbox(FakePost(FakeStream(["=> lookup: what is the news today"])))


def test_a_lookup_that_cannot_start_is_retried_once_on_the_default_model():
    r, brain = lookup_brain()
    r.add_exchange("earlier", "Earlier reply.")
    START_ERRORS.append(OSError("model unavailable"))
    SCRIPT.append({"output": "Nothing much."})
    out = brain.ask("pixel", "what is the news today")
    check(out["path"] == "hermes" and out["reply"] == "Nothing much.", f"{out}")
    first, second = hermes_bodies()
    check(first["model"] == m.lookup_model(), f"first run: {first}")
    check("model" not in second and "provider" not in second, f"retry: {second}")
    check(second["session_id"] != first["session_id"], "the retry reused the session")
    check(second["session_id"].startswith("iris-voice-phone-"), "session name")
    check(second["conversation_history"] == first["conversation_history"], "history")
    check(second["input"] == first["input"], "the retry asked something else")
    # a second failure is the answer, and there is no third try
    r, brain = lookup_brain()
    START_ERRORS.extend([OSError("one"), OSError("two")])
    check(
        brain.ask("pixel", "what is the news today")["reply"] == p.HERMES_DOWN, "twice"
    )
    check(len(hermes_bodies()) == 2, f"{len(hermes_bodies())} start attempts")
    # no override, no retry
    _r, brain = sandbox()
    START_ERRORS.extend([OSError("one"), OSError("two")])
    brain.ask("pixel", "do a thing")
    check(len(hermes_bodies()) == 1, "a run with no model override was retried")


def test_a_lookup_run_that_fails_is_retried_once_on_the_default_model():
    r, brain = lookup_brain()
    SCRIPT.extend([{"output": "", "status": "failed"}, {"output": "Nothing much."}])
    out = brain.ask("pixel", "what is the news today")
    check(out["path"] == "hermes" and out["reply"] == "Nothing much.", f"{out}")
    first, second = hermes_bodies()
    check(first["model"] == m.lookup_model() and "model" not in second, f"{second}")
    check(second["session_id"] != first["session_id"], "the retry reused the session")
    check(
        r.history[-1][1:] == ("what is the news today", "Nothing much."),
        f"only the retry is remembered: {r.history}",
    )
    # failing again on the default model ends there
    _r, brain = lookup_brain()
    SCRIPT.extend(
        [{"output": "", "status": "failed"}, {"output": "", "status": "failed"}]
    )
    check(
        brain.ask("pixel", "what is the news today")["reply"] == p.HERMES_DOWN, "twice"
    )
    check(len(hermes_bodies()) == 2, f"{len(hermes_bodies())} runs")
    # a run that was never on a lookup model is not retried
    _r, brain = sandbox()
    SCRIPT.extend([{"output": "", "status": "failed"}, {"output": "Unused."}])
    check(brain.ask("pixel", "do a thing")["reply"] == p.HERMES_DOWN, "plain failure")
    check(len(hermes_bodies()) == 1, "a plain run was retried")
    # a retry that cannot be started leaves the first failure as the answer
    _r, brain = lookup_brain()
    SCRIPT.append({"output": "The cheap model broke.", "status": "failed"})
    real = m.api

    def api_then_down(method, path, body=None, timeout=30):
        if method == "POST" and path == "/v1/runs" and RUNS:
            API_CALLS.append((method, path, body))
            raise OSError("down")
        return real(method, path, body, timeout)

    m.api = api_then_down
    try:
        out = brain.ask("pixel", "what is the news today")
    finally:
        m.api = real
    check(out["reply"] == "The cheap model broke.", f"{out}")


def apple_wav(seconds, header=4096):
    """A 16 kHz mono s16 WAV as AVAudioRecorder writes it: `header` bytes of RIFF, fmt and
    FLLR padding chunks ahead of the data."""
    pcm = b"\x01\x00" * int(16000 * seconds)
    fmt = b"fmt " + (16).to_bytes(4, "little")
    fmt += (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
    fmt += (16000).to_bytes(4, "little") + (32000).to_bytes(4, "little")
    fmt += (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    pad = header - 12 - len(fmt) - 8 - 8
    fllr = b"FLLR" + pad.to_bytes(4, "little") + b"\x00" * pad
    data = b"data" + len(pcm).to_bytes(4, "little") + pcm
    body = b"WAVE" + fmt + fllr + data
    wav = b"RIFF" + len(body).to_bytes(4, "little") + body
    assert wav.index(b"data") == header - 8, "the fixture has the wrong header size"
    return wav


def test_an_apple_wav_of_a_full_minute_is_accepted_and_a_little_over_is_trimmed():
    exact = apple_wav(60)
    check(len(exact) >= p.PCM_MAX + 4096 and len(exact) <= p.BODY_MAX, "BODY_MAX room")
    check(len(p.pcm_from_wav(exact)) == p.PCM_MAX, "60 s")
    pcm = p.pcm_from_wav(apple_wav(60.5))
    check(len(pcm) == p.PCM_MAX and len(pcm) % 2 == 0, f"60.5 s: {len(pcm)}")
    check(len(p.pcm_from_wav(apple_wav(61))) == p.PCM_MAX, "61 s is the edge")
    for seconds in (61.5, 62):
        check(raised(ValueError, p.pcm_from_wav, apple_wav(seconds)), f"{seconds} s")
    with http_server() as h:
        for seconds in (60, 60.5):
            status, _, body = h.ask_wav(apple_wav(seconds))
            check(
                status == 200 and body["transcript"], f"{seconds} s over HTTP: {status}"
            )
            check(len(h.transcriber.pcm[-1]) == p.PCM_MAX, "trimmed audio")
        status, _, body = h.ask_wav(apple_wav(61.5))
        check(status == 415, f"61.5 s over HTTP: {status}")
        status, _, body = h.ask_wav(apple_wav(62))
        check(status == 413, f"62 s over HTTP: {status}")
        check(len(h.transcriber.pcm) == 2, "refused audio reached the transcriber")
    check(p.PCM_MAX == 1_920_000, "iris-listen refuses audio over 1_920_000 bytes")


def test_a_child_that_never_reads_its_input_fails_the_request_in_time():
    t = fake_transcriber("deaf", write_s=0.5)
    try:
        started = time.monotonic()
        failed = raised(p.TranscribeError, t.transcribe, b"\x00" * 600_000)
        took = time.monotonic() - started
        check(failed, "a child that never reads did not raise TranscribeError")
        check(took < 8, f"the write was not bounded: {took:.1f} s")
        check(t.child is None, "the stuck child was kept")
        check(t.lock.acquire(timeout=5), "the transcriber stayed locked")
        t.lock.release()
    finally:
        t.close()


def post_head(h, length_header, token=None):
    """The head of a hand-written POST /v1/ask with the Content-Length header text given."""
    return (
        f"POST /v1/ask HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token or h.token}\r\n"
        f"Content-Type: audio/wav\r\nContent-Length: {length_header}\r\n\r\n"
    )


def status_line(h, raw):
    """The status line the server answers to the bytes `raw`."""
    with socket.create_connection(("127.0.0.1", h.server.port), timeout=10) as c:
        c.sendall(raw)
        return c.recv(4096).split(b"\r\n")[0].decode()


def test_http_a_non_ascii_content_length_is_answered_cleanly():
    with http_server() as h:
        for value in ("\xb2", "\u0663", "1\xb2", "-5", " ", "1" * 40):
            line = status_line(h, post_head(h, value).encode("latin-1", "replace"))
            check(" 411 " in line, f"Content-Length {value!r}: {line!r}")
        check(
            h.ask_json({"text": "still up"})[0] == 200, "the server stopped answering"
        )
        check(
            not any("Traceback" in line for line in LOGS),
            "an unhandled error was logged",
        )


def read_all(c):
    """Everything the server sends on `c` until it closes."""
    data = b""
    part = c.recv(4096)
    while part:
        data += part
        part = c.recv(4096)
    return data


def upload(h, length, token=None):
    """(status line, bytes sent) of a request that really sends `length` body bytes while
    the server may answer early. The client does not read until it has sent everything, as
    a phone uploading does."""
    with socket.create_connection(("127.0.0.1", h.server.port), timeout=15) as c:
        c.sendall(post_head(h, length, token).encode())
        sent, chunk = 0, b"\x00" * 65536
        while sent < length:
            c.sendall(chunk[: min(len(chunk), length - sent)])
            sent += min(len(chunk), length - sent)
        c.shutdown(socket.SHUT_WR)
        data = read_all(c)
    return data.split(b"\r\n")[0].decode(), sent


def test_http_a_client_that_uploads_too_much_can_read_the_413():
    with http_server() as h:
        length = p.BODY_MAX + 500_000
        line, sent = upload(h, length)
        check(" 413 " in line and sent == length, f"{line!r} after {sent} bytes")
        line, sent = upload(h, 300_000, token="wrong")
        check(" 401 " in line and sent == 300_000, f"401 with a body: {line!r} {sent}")
        check(
            h.transcriber.pcm == [] and h.brain.calls == [],
            "refused body reached the brain",
        )
        check(
            h.ask_json({"text": "still up"})[0] == 200, "the server stopped answering"
        )


def test_http_a_stalled_upload_is_answered_408_and_does_not_hold_the_thread():
    saved = p.Handler.timeout
    p.Handler.timeout = 0.5
    try:
        with http_server() as h:
            started = time.monotonic()
            line = status_line(h, post_head(h, 5000).encode() + b"abc")
            check(" 408 " in line, f"{line!r}")
            check(time.monotonic() - started < 8, "the stalled upload held the thread")
            check(h.brain.calls == [], "a partial body reached the brain")
    finally:
        p.Handler.timeout = saved


def test_http_at_most_three_asks_run_at_once():
    with http_server() as h:
        h.brain.gate = threading.Event()
        results = []

        def one():
            results.append(h.ask_json({"text": "hold"})[0])

        threads = [threading.Thread(target=one) for _ in range(p.PHONE_MAX_INFLIGHT)]
        for t in threads:
            t.start()
        for _ in threads:
            check(h.brain.entered.acquire(timeout=10), "an ask never reached the brain")
        started = time.monotonic()
        status, _, body = h.ask_json({"text": "one too many"})
        check(status == 503 and body == {"error": "busy"}, f"{status} {body}")
        check(time.monotonic() - started < 3, "the busy answer was slow")
        status, _, _ = h.call("GET", "/v1/ping")
        check(status == 200, "a ping was refused while the asks were busy")
        h.brain.gate.set()
        for t in threads:
            t.join(15)
        check(results == [200] * p.PHONE_MAX_INFLIGHT, f"{results}")
        check(
            len(h.brain.calls) == p.PHONE_MAX_INFLIGHT,
            "the refused ask reached the brain",
        )
        h.brain.gate = None
        check(h.ask_json({"text": "after"})[0] == 200, "the slots were not released")


def test_a_broken_hermes_exchange_is_the_sorry_reply_and_is_remembered():
    broken = http.client.RemoteDisconnected("closed")
    r, brain = sandbox()
    START_ERRORS.append(broken)
    out = brain.ask("pixel", "do a thing")
    check(out["reply"] == p.HERMES_DOWN and out["path"] == "hermes", f"{out}")
    check(r.history[-1][1:] == ("do a thing", p.HERMES_DOWN), f"{r.history}")
    check(POSTS[-1] == f"Iris: {p.HERMES_DOWN}", f"{POSTS}")
    real = m.api

    def api_breaks(method, path, body=None, timeout=30):
        if method == "GET" or path.endswith("/approval"):
            API_CALLS.append((method, path, body))
            raise http.client.IncompleteRead(b"")
        return real(method, path, body, timeout)

    m.api = api_breaks
    try:
        _r, brain = sandbox()
        SCRIPT.append({"output": "x"})
        out = brain.ask("pixel", "do a thing")  # every status poll fails
        polls = len([c for c in API_CALLS if c[0] == "GET"])
        _r, brain = sandbox()
        SCRIPT.append(
            {
                "output": "x",
                "events": [
                    {"event": "approval.request", "description": "restart nginx"},
                    {"event": "run.completed"},
                ],
            }
        )
        denied = brain.ask("pixel", "restart the proxy")  # the denial itself fails too
    finally:
        m.api = real
    check(out["reply"] == m.LOST_REPLY, f"{out}")
    check(polls == p.POLLS, f"{polls} polls")
    check("restart nginx" in denied["reply"] and "desk" in denied["reply"], f"{denied}")
    check(
        p.POLLS * p.POLL_S >= 60,
        f"the status wait is {p.POLLS * p.POLL_S} s, the desk's is 60",
    )


# ---- start() and the relay's hook ------------------------------------------------------------


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_start_is_off_with_port_zero_and_survives_a_busy_port():
    saved = dict(os.environ)
    r, _ = sandbox()
    try:
        os.environ["IRIS_PHONE_PORT"] = "0"
        check(p.start(r, m) is None, "port 0 started a server")
        check(LOGS[-1] == "phone endpoint off", f"{LOGS[-1]!r}")
        os.environ["IRIS_PHONE_PORT"] = "junk"
        check(p.start(r, m) is None and "off" in LOGS[-1], "junk port")
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            os.environ["IRIS_PHONE_PORT"] = str(busy.getsockname()[1])
            check(
                p.start(r, m) is None and "cannot listen" in LOGS[-1], f"{LOGS[-1]!r}"
            )
        port = free_port()
        os.environ["IRIS_PHONE_PORT"] = str(port)
        os.environ["IRIS_PHONE_TOKENS"] = str(
            tmp_file()
        )  # no device: no transcriber is started
        os.environ["IRIS_LISTEN_BIN"] = "/nonexistent/iris-listen"
        server = p.start(r, m)
        check(server is not None and server.port == port, "no server on a free port")
        try:
            check(f"phone endpoint on 127.0.0.1:{port}" in LOGS, f"{LOGS}")
            token = p.add_token(os.environ["IRIS_PHONE_TOKENS"], "pixel")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(
                "GET", "/v1/ping", headers={"Authorization": f"Bearer {token}"}
            )
            check(conn.getresponse().status == 200, "ping on a started server")
            conn.close()
        finally:
            server.close()
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_the_relay_hook_never_keeps_the_relay_from_starting():
    r, _ = sandbox()
    real = m.load_sibling
    saved = os.environ.get("IRIS_PHONE_PORT")
    try:
        os.environ["IRIS_PHONE_PORT"] = "0"
        m.start_phone(r)
        check("phone endpoint off" in LOGS, f"the hook did not load iris_phone: {LOGS}")

        def broken(name):
            raise RuntimeError("no such module")

        m.load_sibling = broken
        m.start_phone(r)
        check(
            any(
                "phone endpoint failed to start: RuntimeError" in line for line in LOGS
            ),
            f"{LOGS}",
        )
    finally:
        m.load_sibling = real
        if saved is None:
            os.environ.pop("IRIS_PHONE_PORT", None)
        else:
            os.environ["IRIS_PHONE_PORT"] = saved


def test_a_work_reply_goes_to_the_work_room_without_its_header():
    r, brain = sandbox()
    SCRIPT.append({"output": "=> work\nThe deploy thread is green."})
    out = brain.ask("pixel", "how is the deploy thread")
    check(out["reply"] == "The deploy thread is green.", f"{out}")
    check(out["spoken"] == "The deploy thread is green.", f"the header was read: {out}")
    check(
        POSTS
        == ["You (phone, pixel): how is the deploy thread", f"Iris: {out['reply']}"]
        and ROOMS == [m.WORK_ROOM, m.WORK_ROOM],
        f"{POSTS} {ROOMS}",
    )
    check(r.history[-1][2] == out["reply"], f"{r.history}")
    check(r.history[-1][0] in r.work_at, "the exchange is not marked as work")
    check(r.recent_history(fast=True) == [], "the fast tier would see work content")
    # an ordinary reply, and a local one, stay in the voice notes room
    del POSTS[:], ROOMS[:]
    SCRIPT.append({"output": "It is raining."})
    brain.ask("pixel", "how is the weather")
    brain.ask("pixel", "what time is it")
    check(set(ROOMS) == {m.NOTES_ROOM} and len(ROOMS) == 4, f"{ROOMS}")


def test_a_work_marker_sends_the_reply_to_the_work_room_and_is_consumed():
    _r, brain = sandbox()
    session_ids = []
    real_post = m.api

    def spy(method, path, body=None, timeout=30):
        if path == "/v1/runs":
            session_ids.append(body["session_id"])
        return real_post(method, path, body, timeout)

    m.api = spy
    try:
        m.WORK_RUNS.mkdir(parents=True, exist_ok=True)

        def write_marker(sid):
            m.marker_path(sid).write_text("")

        SCRIPT.append({"output": "Plain words."})
        real_start = brain.post_run

        def marking_post(body):
            write_marker(body["session_id"])  # the work-mark plugin saw a work tool
            return real_start(body)

        brain.post_run = marking_post
        out = brain.ask("pixel", "check my mail")
        check(ROOMS and set(ROOMS) == {m.WORK_ROOM}, f"marker ignored: {ROOMS}")
        check(not m.marker_path(session_ids[0]).exists(), "the marker was not consumed")
        check(out["reply"] == "Plain words.", f"{out}")
    finally:
        m.api = real_post


def test_a_late_work_reply_is_posted_to_the_work_room():
    _r, brain = sandbox()
    gate = threading.Event()
    SCRIPT.append({"output": "=> work\nLate work news.", "gate": gate})
    brain.run_s = 0.2
    brain.ask("pixel", "investigate the thing")
    del POSTS[:], ROOMS[:]
    gate.set()
    deadline = time.monotonic() + 10
    while not POSTS and time.monotonic() < deadline:
        time.sleep(0.05)
    check(POSTS == ["Iris: Late work news."], f"{POSTS}")
    check(ROOMS == [m.WORK_ROOM], f"{ROOMS}")


def raw_bytes(port, data):
    """The bytes the server answers to `data` sent as it is."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        conn.sendall(data)
        conn.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)


def test_the_endpoint_listens_on_loopback_and_nothing_widens_it():
    import inspect

    check(
        "bind" not in inspect.signature(p.PhoneServer.__init__).parameters, "bind param"
    )
    check(not hasattr(p, "bind_setting"), "a bind setting exists")
    check(p.BIND == "127.0.0.1", f"{p.BIND}")
    with saved_env():
        os.environ["IRIS_PHONE_BIND"] = "0.0.0.0"  # the old setting is not read
        with http_server() as h:
            check(h.server.httpd.server_address[0] == "127.0.0.1", "not loopback")
    check(
        "IRIS_PHONE_BIND" not in pathlib.Path(p.__file__).read_text(), "a bind setting"
    )


def test_the_journal_holds_nothing_a_stranger_can_forge_and_the_server_header_is_bare():
    with http_server() as h:
        answer = raw_bytes(
            h.server.port, b"GET /v1/\x1b[31mping\x01 HTTP/1.1\r\nHost: x\r\n\r\n"
        )
        check(b" 401 " in answer.split(b"\r\n")[0], f"{answer[:80]!r}")
        head = answer.split(b"\r\n\r\n")[0].lower()
        check(b"python" not in head and b"basehttp" not in head, f"{head!r}")
        journal = "\n".join(LOGS)
        check("\x1b" not in journal and "\x01" not in journal, f"{journal!r}")
        check("phone: http GET /v1/?[31mping? 401 device -" in journal, f"{journal!r}")
        # a request line that is not HTTP at all
        raw_bytes(h.server.port, b"\x1b[2J\x00junk\r\n\r\n")
        check(all(len(line) <= p.LOG_LINE_MAX for line in LOGS), "a long line")
        http_lines = [line for line in LOGS if line.startswith("phone: http")]
        check(
            http_lines
            and all(line.isascii() and line.isprintable() for line in http_lines),
            f"{LOGS}",
        )


def test_every_route_and_method_needs_a_token_before_anything_runs():
    with http_server() as h:
        for method in ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            for path in (
                "/v1/ping",
                "/v1/ask",
                "/iris/v1/ask",
                "/",
                "/v1/other",
                "/../x",
            ):
                status, _, body = h.call(method, path, token=None)
                check(
                    status == 401 and body == {"error": "unauthorized"},
                    f"{method} {path}: {status} {body}",
                )
        status, _, _ = h.call("HEAD", "/v1/ping", token=None)
        check(status == 401, f"HEAD: {status}")
        check(
            h.brain.calls == [] and h.transcriber.pcm == [],
            "something ran unauthenticated",
        )
        check(h.call("GET", "/v1/ping", token="x" * 10)[0] == 401, "a wrong token")
        check(
            h.call("PUT", "/v1/ping")[0] == 404, "a method with no route, with a token"
        )


def test_the_phone_never_asks_the_fast_tier_for_a_bridge_line():
    """The phone speaks nothing at the desk, so its fast tier prompt has no paragraph asking
    for one, whatever IRIS_BRIDGE_LINE says."""
    os.environ["IRIS_BRIDGE_LINE"] = "1"
    try:
        post = FakePost(FakeStream(["=> answer\n", "Canberra."]))
        _, brain = sandbox(post)
        brain.ask("pixel", "what is the capital of Australia")
        prompt = post.calls[0][1]["messages"][0]["content"]
        check(m.BRIDGE_PROMPT not in prompt, "the phone asked for a bridge line")
        check(m.BRIDGE_PROMPT in m.fast_prompt(), "control: the desk prompt asks")
    finally:
        os.environ["IRIS_BRIDGE_LINE"] = "0"


def test_no_test_touched_the_real_token_file():
    after = REAL_TOKENS.stat().st_mtime_ns if REAL_TOKENS.exists() else None
    check(after == REAL_TOKENS_BEFORE, "the real token file was changed")


TESTS = [t for name, t in sorted(globals().items()) if name.startswith("test_")]
for test in TESTS:
    test()
print("ok: the phone endpoint (tokens, command, WAV, transcriber, brain, HTTP, start)")
