#!/usr/bin/env python3
"""Tests of the Iris dashboard: who may call, the CSRF check, the control allowlists, log masking
and redaction, the stat parsers and the SVG charts.
Run: python3 -I services/iris-dashboard/tests/test_dashboard.py (from the repo root).

Everything is faked: systemctl, journalctl, iris-lamp, soloist and iris-presence are small
scripts in a temporary directory (IRIS_DASH_BIN_DIR) that record their arguments, the server
runs on a free 127.0.0.1 port, and every log line and name here is synthetic.
"""

import http.client
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import iris_dash_charts as charts
import iris_dash_controls as controls
import iris_dash_core as core
import iris_dash_logs as logs
import iris_dash_page as page
import iris_dash_stats as stats
import iris_dash_status as status
import iris_dashboard as dashboard

OWNER = "owner@example.com"
ORIGIN = "https://desk.example.ts.net"
SECRET_ENV = "hunter2-do-not-leak"
# Synthetic token shapes, joined here so no scanner mistakes this file for a leak.
FAKE_TOKEN = "abcd1234" + "efgh5678ijkl"
FAKE_BEARER = "abcdefghijklmnop" + "1234"
JWT_HEAD = "eyJhbGciOiJIUzI1NiJ9"
JWT_BODY = "eyJzdWIiOiIxMjM0NTY3ODkwIn0"
JWT_SIG = "dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk"
FAKE_JWT = f"{JWT_HEAD}.{JWT_BODY}.{JWT_SIG}"

FAKE = r"""#!/usr/bin/env python3
import os, sys
here = os.path.dirname(os.path.realpath(__file__))
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
with open(os.path.join(here, "calls.log"), "a") as fh:
    fh.write(name + " " + " ".join(args) + "\n")

def data(fn):
    p = os.path.join(here, fn)
    return open(p).read() if os.path.exists(p) else ""

def out(text):
    sys.stdout.write(text)
    sys.exit(0)

if name == "iris-lamp":
    if args[:1] == ["list"]:
        out(data("lamp-list.txt"))
    if args[:1] == ["status"]:
        out("off, warm, brightness 100 (last command, not read back)\nlamp link: connected\n")
    out("ok\n")
if name == "soloist":
    if args[:2] == ["ctl", "now"]:
        out(data("now.json"))
    out("ok\n")
if name == "iris-presence":
    out("ok\n")
if name == "tailscale":
    out(data("tailscale.json"))
if name == "systemctl":
    if "list-units" in args:
        out(data("units.txt"))
    if "show" in args and "ControlGroup" in args:
        out("\n")
    if "show" in args:
        out(data("show.txt"))
    out("")
if name == "journalctl":
    cursor = [a for a in args if a.startswith("--cursor=")]
    if cursor:
        want = cursor[0].split("=", 1)[1]
        import json
        for line in data("journal.json").splitlines():
            if json.loads(line).get("__CURSOR") == want:
                out(line + "\n")
        out("")
    if "-g" in args:
        out(data("mic.txt"))
    if "json" in args:
        out(data("journal.json"))
    unit = args[args.index("-u") + 1] if "-u" in args else ""
    out(data("journal-" + unit + ".txt"))
sys.exit(3)
"""

LAMP_LIST = """looks:
  warm      100%  255 126  30  (default)
  cozy       30%  255 126  30  (dim, cosy)
  ocean      80%    0 120 255
party modes:
  party     mode 2 speed 80
  chill     mode 1 speed 15
  music (the lamp's microphone)
"""

NOW = {
    "status": "playing",
    "item": {
        "decorations": {
            "identity": {"name": "Test Song"},
            "creators": [
                {"entity": {"decorations": {"identity": {"name": "Test Artist"}}}}
            ],
        }
    },
    "position": {"position_ms": 1000},
    "volume": 55,
    "is_active": True,
}

UNITS_TXT = (
    "iris-listen.service loaded active running Voice listener\n"
    "iris-lamp.service loaded failed failed Lamp\n"
    "iris-morning.timer loaded active waiting Morning\n"
    "iris-morning.service loaded inactive dead Morning brief\n"
)
SHOW_TXT = (
    "Id=iris-listen.service\nActiveState=active\nSubState=running\nActiveEnterTimestamp=@1795766284\nNRestarts=0\n\n"
    "Id=iris-lamp.service\nActiveState=failed\nSubState=failed\nActiveEnterTimestamp=\nNRestarts=3\n\n"
    "Id=iris-morning.timer\nActiveState=active\nSubState=waiting\nNextElapseUSecRealtime=@1796013000\n\n"
    "Id=iris-morning.service\nActiveState=inactive\nSubState=dead\n"
)


def journal_entry(msg, cursor, ts_us=1795766284000000):
    return json.dumps(
        {"MESSAGE": msg, "__CURSOR": cursor, "__REALTIME_TIMESTAMP": str(ts_us)}
    )


class Fixture:
    """A temporary bin dir of fakes, corpus dir and config, plus a running server."""

    def __init__(self, presence=False):
        self.tmp = tempfile.TemporaryDirectory()  # nosafe: SAFE401
        root = pathlib.Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        names = ["iris-lamp", "soloist", "systemctl", "journalctl"] + (
            ["iris-presence"] if presence else []
        )
        for n in names:
            p = self.bin / n
            p.write_text(
                FAKE.replace("/usr/bin/env python3", sys.executable, 1)
            )  # PATH holds only this dir
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
        (self.bin / "lamp-list.txt").write_text(LAMP_LIST)
        (self.bin / "now.json").write_text(json.dumps(NOW))
        (self.bin / "units.txt").write_text(UNITS_TXT)
        (self.bin / "show.txt").write_text(SHOW_TXT)
        (self.bin / "journal.json").write_text(
            "\n".join(
                [
                    journal_entry(
                        "t=10.0 ignored audio_s=1.0 decode_s=0.1 text=my private words",
                        "s=aaaa;i=1;b=2;m=3;t=4;x=5",
                    ),
                    journal_entry("t=11.0 LISTENING", "s=aaaa;i=2;b=2;m=3;t=4;x=5"),
                    journal_entry(
                        f"auth failed token={FAKE_TOKEN} Authorization: Bearer {FAKE_BEARER}",
                        "s=aaaa;i=3;b=2;m=3;t=4;x=5",
                    ),
                ]
            )
            + "\n"
        )
        self.corpus = root / "corpus"
        self.corpus.mkdir()
        self.pause = root / "corpus-paused"
        self.presence_file = root / "presence.json"
        self.saved = dict(os.environ)
        os.environ.update(
            IRIS_DASH_BIN_DIR=str(self.bin),
            IRIS_DASH_CORPUS_DIR=str(self.corpus),
            IRIS_DASH_PRESENCE_FILE=str(self.presence_file),
            CORPUS_PAUSE_FILE=str(self.pause),
            HERMES_API_KEY=SECRET_ENV,
        )
        for mod in (controls, status, stats):
            mod.reset_caches()
        self.cfg = core.Config(OWNER, ORIGIN, 0)
        self.actions = core.ActionLog()
        self.server = dashboard.Server(self.cfg, self.actions)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(0.05), daemon=True
        )
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def calls(self):
        p = self.bin / "calls.log"
        return p.read_text().splitlines() if p.exists() else []

    def request(
        self,
        method,
        path,
        body=None,
        headers=None,
        login=OWNER,
        origin=ORIGIN,
        json_type=True,
    ):
        h = dict(headers or {})
        if login is not None:
            h["Tailscale-User-Login"] = login
        if method == "POST":
            if origin is not None:
                h["Origin"] = origin
            if json_type:
                h["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = (
            body if isinstance(body, bytes | type(None)) else json.dumps(body).encode()
        )
        conn.request(method, path, body=payload, headers=h)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def post(self, path, body, **kw):
        status_, data = self.request("POST", path, body=body, **kw)
        try:
            return status_, json.loads(data)
        except ValueError:
            return status_, {}

    def control(self, action, args=None, **kw):
        return self.post("/api/control", {"action": action, "args": args or {}}, **kw)


class Base(unittest.TestCase):
    presence = False

    def setUp(self):
        self.fx = Fixture(presence=self.presence)
        self.addCleanup(self.fx.close)


class AuthTests(Base):
    def test_owner_is_let_in(self):
        for path in (
            "/",
            "/api/overview",
            "/api/controls",
            "/dash/",
            "/dash/api/overview",
        ):
            code, _ = self.fx.request("GET", path)
            self.assertEqual(code, 200, path)

    def test_missing_header_is_403_everywhere(self):
        for path in (
            "/",
            "/api/overview",
            "/api/stats",
            "/api/logs?unit=iris-listen",
            "/api/controls",
            "/nope",
        ):
            code, data = self.fx.request("GET", path, login=None)
            self.assertEqual(code, 403, path)
            self.assertNotIn(b"Iris", data)
        code, _ = self.fx.request(
            "POST", "/api/control", body={"action": "lamp.on"}, login=None
        )
        self.assertEqual(code, 403)
        self.assertEqual(self.fx.calls(), [])

    def test_other_login_is_403(self):
        for login in (
            "someone@example.com",
            "owner@example.com.evil",
            "",
            " ",
            OWNER + "x",
        ):
            code, _ = self.fx.request("GET", "/api/overview", login=login)
            self.assertEqual(code, 403, repr(login))
        code, _ = self.fx.control("lamp.on", login="someone@example.com")
        self.assertEqual(code, 403)
        self.assertEqual(self.fx.calls(), [])

    def test_login_compare_ignores_case(self):
        code, _ = self.fx.request("GET", "/api/overview", login=OWNER.upper())
        self.assertEqual(code, 200)

    def test_unsupported_method_gets_no_data(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.fx.port, timeout=5)
        conn.request("PUT", "/api/overview", headers={"Tailscale-User-Login": OWNER})
        resp = conn.getresponse()
        body = resp.read()
        self.assertGreaterEqual(resp.status, 400)
        self.assertNotIn(b"units", body)


class ConfigTests(unittest.TestCase):
    def write(self, tmp, text, mode=0o600):
        p = pathlib.Path(tmp) / "c.json"
        p.write_text(text)
        p.chmod(mode)
        return str(p)

    def test_good_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = core.load_config(
                self.write(tmp, json.dumps({"owner_login": OWNER, "origin": ORIGIN}))
            )
        self.assertEqual((cfg.owner_login, cfg.origin, cfg.port), (OWNER, ORIGIN, 8660))

    def test_group_readable_config_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(
                tmp, json.dumps({"owner_login": OWNER, "origin": ORIGIN}), 0o640
            )
            with self.assertRaises(core.ConfigError):
                core.load_config(path)

    def refused(self, tmp, data):
        with self.assertRaises(core.ConfigError, msg=str(data)):
            core.load_config(self.write(tmp, json.dumps(data)))

    def test_bad_values_are_refused(self):
        bad = [
            {"owner_login": "", "origin": ORIGIN},
            {"owner_login": OWNER, "origin": "http://desk.example.ts.net"},
            {"owner_login": OWNER, "origin": ORIGIN + "/dash"},
            {"owner_login": OWNER, "origin": ORIGIN, "port": 80},
            {"origin": ORIGIN},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for data in bad:
                self.refused(tmp, data)
            with self.assertRaises(core.ConfigError):
                core.load_config(str(pathlib.Path(tmp) / "missing.json"))

    def test_server_binds_loopback_only(self):
        fx = Fixture()
        try:
            self.assertEqual(fx.server.server_address[0], "127.0.0.1")
        finally:
            fx.close()


class CsrfTests(Base):
    def test_post_needs_same_origin(self):
        for origin in (
            None,
            "null",
            "https://evil.example",
            ORIGIN + ".evil.example",
            "http://desk.example.ts.net",
        ):
            code, _ = self.fx.control("lamp.on", origin=origin)
            self.assertEqual(code, 403, repr(origin))
        self.assertEqual(self.fx.calls(), [])

    def test_referer_is_a_fallback_for_missing_origin(self):
        code, _ = self.fx.control(
            "lamp.on", origin=None, headers={"Referer": ORIGIN + "/dash/"}
        )
        self.assertEqual(code, 200)
        code, _ = self.fx.control(
            "lamp.on", origin=None, headers={"Referer": ORIGIN + ".evil.example/"}
        )
        self.assertEqual(code, 403)

    def test_good_origin_runs_the_command(self):
        code, body = self.fx.control("lamp.on")
        self.assertEqual((code, body["ok"]), (200, True))
        self.assertEqual(self.fx.calls(), ["iris-lamp on"])

    def test_post_must_be_json(self):
        code, _ = self.fx.request(
            "POST", "/api/control", body=b"action=lamp.on", json_type=False
        )
        self.assertEqual(code, 415)
        self.assertEqual(self.fx.calls(), [])

    def test_oversized_and_malformed_bodies(self):
        code, _ = self.fx.request("POST", "/api/control", body=b"x" * 5000)
        self.assertEqual(code, 413)
        code, _ = self.fx.request("POST", "/api/control", body=b"{nope")
        self.assertEqual(code, 400)
        code, _ = self.fx.request("POST", "/api/control", body=b"[1]")
        self.assertEqual(code, 400)


class ControlTests(Base):
    def test_lamp_names_come_from_the_lamp_tool(self):
        self.assertEqual(
            controls.lamp_names(), (["warm", "cozy", "ocean"], ["party", "chill"])
        )

    def test_valid_controls_build_exact_commands(self):
        cases = [
            (("lamp.off", {}), ["iris-lamp off"]),
            (("lamp.preset", {"name": "ocean"}), ["iris-lamp preset ocean"]),
            (("lamp.party", {"name": "chill"}), ["iris-lamp party chill"]),
            (("lamp.party", {"name": "off"}), ["iris-lamp party off"]),
            (("lamp.music", {}), ["iris-lamp music"]),
            (("lamp.music", {"sensitivity": 70}), ["iris-lamp music 70"]),
            (("lamp.brightness", {"value": 40}), ["iris-lamp brightness 40"]),
            (("lamp.brightness", {"value": "up"}), ["iris-lamp brightness up"]),
            (("music.pause", {}), ["soloist ctl pause"]),
            (("music.next", {}), ["soloist ctl next"]),
            (("music.prev", {}), ["soloist ctl prev"]),
            (("music.play", {}), ["soloist ctl play"]),
            (("music.volume", {"value": 30}), ["soloist ctl volume 30"]),
            (("lamp.restart", {}), ["systemctl --user restart iris-lamp.service"]),
        ]
        for (action, args), expected in cases:
            before = len(self.fx.calls())
            code, body = self.fx.control(action, args)
            self.assertEqual((code, body.get("ok")), (200, True), action)
            self.assertEqual(
                [c for c in self.fx.calls()[before:] if c != "iris-lamp list"],
                expected,
                action,
            )

    def test_injection_is_rejected_and_nothing_runs(self):
        bad = [
            ("lamp.preset", {"name": "warm; rm -rf ~"}),
            ("lamp.preset", {"name": "$(touch /tmp/x)"}),
            ("lamp.preset", {"name": "warm && reboot"}),
            ("lamp.preset", {"name": "../warm"}),
            ("lamp.preset", {"name": "WARM"}),
            ("lamp.preset", {"name": ["warm"]}),
            ("lamp.preset", {}),
            ("lamp.party", {"name": "party; reboot"}),
            ("lamp.party", {"name": "music"}),
            ("lamp.brightness", {"value": "50; reboot"}),
            ("lamp.brightness", {"value": 101}),
            ("lamp.brightness", {"value": -1}),
            ("lamp.brightness", {"value": True}),
            ("lamp.brightness", {"value": "sideways"}),
            ("lamp.music", {"sensitivity": "100; id"}),
            ("music.volume", {"value": "30; reboot"}),
            ("music.volume", {"value": 1000}),
            ("music.volume", {"value": 3.5}),
            ("music.volume", {}),
            ("music.next", {"uri": "spotify:track:x"}),
            ("lamp.on", {"extra": 1}),
            ("lamp.preset", {"name": "warm", "also": "reboot"}),
        ]
        for action, args in bad:
            code, body = self.fx.control(action, args)
            self.assertEqual(code, 400, (action, args))
            self.assertFalse(body["ok"])
        # the only command that ran is the lamp tool asked for its list of names
        self.assertEqual(
            [c for c in self.fx.calls() if not c.startswith("iris-lamp list")], []
        )

    def test_unknown_controls_and_no_other_restarts(self):
        for action in (
            "lamp.reboot",
            "service.restart",
            "restart.iris-listen",
            "systemctl",
            "",
            "lamp",
            "music.play ; id",
            "hermes.restart",
        ):
            code, _ = self.fx.control(action, {"unit": "iris-listen"})
            self.assertIn(code, (400, 404), action)
        self.assertEqual(self.fx.calls(), [])
        code, _ = self.fx.control("lamp.restart", {"unit": "iris-listen"})
        self.assertEqual(code, 400)
        self.assertEqual(self.fx.calls(), [])
        # the one restart is a fixed argument list
        argv, _ = controls.build("lamp.restart", {})
        self.assertEqual(argv, ["systemctl", "--user", "restart", "iris-lamp.service"])

    def test_body_shape_is_strict(self):
        for body in (
            {"action": 5},
            {"args": {}},
            {"action": "lamp.on", "args": {}, "sudo": True},
            {"action": "lamp.on", "args": []},
        ):
            code, _ = self.fx.post("/api/control", body)
            self.assertEqual(code, 400, body)
        self.assertEqual(self.fx.calls(), [])

    def test_presence_hidden_unless_installed(self):
        code, _ = self.fx.control("presence.set", {"mode": "away"})
        self.assertEqual(code, 404)
        self.assertFalse(controls.options()["presence"]["installed"])

    def test_corpus_pause_and_resume(self):
        self.assertFalse(self.fx.pause.exists())
        self.assertEqual(self.fx.control("corpus.pause")[0], 200)
        self.assertTrue(self.fx.pause.exists())
        self.assertEqual(stat.S_IMODE(self.fx.pause.stat().st_mode), 0o600)
        self.assertTrue(controls.options()["corpus"]["paused"])
        self.assertEqual(self.fx.control("corpus.resume")[0], 200)
        self.assertFalse(self.fx.pause.exists())
        self.assertEqual(self.fx.control("corpus.resume")[0], 200)

    def test_actions_are_logged(self):
        self.fx.control("lamp.preset", {"name": "cozy"})
        items = self.fx.actions.items()
        self.assertEqual(items[0]["action"], "lamp.preset")
        self.assertIn("name=cozy", items[0]["detail"])
        self.assertTrue(items[0]["ok"])


class PresenceControlTests(Base):
    presence = True

    def test_presence_verbs_are_an_allowlist(self):
        for mode in ("away", "home", "auto"):
            code, _ = self.fx.control("presence.set", {"mode": mode})
            self.assertEqual(code, 200)
        self.assertEqual(
            self.fx.calls(),
            ["iris-presence away", "iris-presence home", "iris-presence auto"],
        )
        for mode in ("away; reboot", "tick", "status", "", None):
            code, _ = self.fx.control("presence.set", {"mode": mode})
            self.assertEqual(code, 400, repr(mode))
        self.assertEqual(len(self.fx.calls()), 3)

    def test_presence_card_reads_only_known_fields(self):
        self.fx.presence_file.write_text(
            json.dumps(
                {
                    "state": "home",
                    "reason": "phone on LAN",
                    "secret_token": "abc",
                    "since": 1795766284,
                }
            )
        )
        card = status.presence()
        self.assertEqual(
            card["fields"],
            {"state": "home", "reason": "phone on LAN", "since": 1795766284},
        )


class LogTests(Base):
    def lines(self, unit="iris-listen"):
        code, data = self.fx.request("GET", f"/api/logs?unit={unit}")
        self.assertEqual(code, 200)
        return json.loads(data)["lines"]

    def test_speech_is_hidden_by_default(self):
        code, raw = self.fx.request("GET", "/api/logs?unit=iris-listen")
        self.assertEqual(code, 200)
        self.assertNotIn(b"my private words", raw)
        masked = [x for x in json.loads(raw)["lines"] if x["masked"]]
        self.assertEqual(len(masked), 1)
        self.assertIn(core.HIDDEN, masked[0]["text"])
        self.assertIn("audio_s=1.0", masked[0]["text"])

    def test_reveal_returns_one_line_and_is_logged(self):
        masked = next(x for x in self.lines() if x["masked"])
        code, body = self.fx.post(
            "/api/logs/reveal", {"unit": "iris-listen", "cursor": masked["cursor"]}
        )
        self.assertEqual(code, 200)
        self.assertIn("my private words", body["text"])
        self.assertEqual(self.fx.actions.items()[0]["action"], "logs.reveal")
        self.assertNotIn("private", self.fx.actions.items()[0]["detail"])

    def test_reveal_is_post_only_with_origin(self):
        masked = next(x for x in self.lines() if x["masked"])
        code, _ = self.fx.post(
            "/api/logs/reveal",
            {"unit": "iris-listen", "cursor": masked["cursor"]},
            origin="https://evil.example",
        )
        self.assertEqual(code, 403)
        code, _ = self.fx.request(
            "GET", "/api/logs/reveal?unit=iris-listen&cursor=" + masked["cursor"]
        )
        self.assertEqual(code, 404)

    def test_tokens_are_redacted_in_both_views(self):
        for line in self.lines():
            self.assertNotIn(FAKE_TOKEN, line["text"])
            self.assertNotIn(FAKE_BEARER, line["text"])
        token_line = next(x for x in self.lines() if "auth failed" in x["text"])
        code, body = self.fx.post(
            "/api/logs/reveal", {"unit": "iris-listen", "cursor": token_line["cursor"]}
        )
        self.assertEqual(code, 200)
        self.assertNotIn(FAKE_TOKEN, body["text"])
        self.assertNotIn(FAKE_BEARER, body["text"])
        self.assertIn(core.PLACEHOLDER, body["text"])

    def test_unit_and_cursor_are_validated(self):
        for unit in ("sshd", "iris-listen; id", "../x", ""):
            code, _ = self.fx.request(
                "GET", "/api/logs?unit=" + unit.replace(" ", "%20")
            )
            self.assertEqual(code, 404, unit)
        for cursor in (
            "x; rm -rf ~",
            "$(id)",
            "a b c d e f g h",
            "s=1\nfoo",
            "",
            5,
            None,
            "s=" + "a" * 400,
        ):
            code, _ = self.fx.post(
                "/api/logs/reveal", {"unit": "iris-listen", "cursor": cursor}
            )
            self.assertEqual(code, 400, repr(cursor))
        code, _ = self.fx.post(
            "/api/logs/reveal", {"unit": "sshd", "cursor": "s=aaaa;i=1;b=2;m=3;t=4;x=5"}
        )
        self.assertEqual(code, 404)
        journal_calls = [
            c for c in self.fx.calls() if c.startswith("journalctl") and "--cursor" in c
        ]
        self.assertEqual(journal_calls, [])

    def test_unit_list_is_fixed(self):
        self.assertNotIn("sshd", logs.UNITS)
        self.assertIn("hermes-gateway", logs.UNITS)


class RedactionTests(unittest.TestCase):
    def test_token_shapes(self):
        samples = [
            f"Authorization: Bearer {FAKE_BEARER}",
            f"token={FAKE_TOKEN}",
            'api_key: "sk-live-abcdefghijkl"',
            FAKE_JWT,
            "ghp_abcdefghijklmnopqrstuvwx",
            "tskey-auth-abcdefghijkl",
            "password=hunter2",
            "digest 0123456789abcdef0123456789abcdef0123456789abcdef",
            "key AbC123dEf456GhI789jKl012MnO345pQr678",
        ]
        for s in samples:
            out = core.redact(s)
            self.assertIn(core.PLACEHOLDER, out, s)
        self.assertNotIn("hunter2", core.redact("password=hunter2"))

    def test_ordinary_lines_survive(self):
        for s in (
            "t=12.0 ignored (no wake phrase) audio_s=1.5 decode_s=0.10 retry=1",
            "latency: first_text=4.50 first_audio=5.56 synth=0.77 run=4.79 path=hermes listen=1.27",
            "model sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming",
            "/home/user/.local/share/iris/voice-spool/1795766284000.json",
            "Unauthorized user (ignored): Dropped a message",
        ):
            self.assertEqual(core.redact(s), s)

    def test_speech_masking(self):
        out, hidden = core.mask_speech(
            't=1 COMMAND audio_s=2.0 decode_s=0.1 command="turn it up"'
        )
        self.assertTrue(hidden)
        self.assertNotIn("turn it up", out)
        out, hidden = core.mask_speech(
            "t=2 SESSION audio_s=3.1 text=play something nice"
        )
        self.assertTrue(hidden)
        self.assertNotIn("something", out)
        out, hidden = core.mask_speech("t=3 LISTENING")
        self.assertFalse(hidden)
        self.assertEqual(out, "t=3 LISTENING")

    def test_control_characters_are_stripped(self):
        self.assertEqual(core.clean_line("\x1b[31mred\x1b[0m\x00 ok"), "red ok")


class StatsTests(unittest.TestCase):
    NOW = datetime(2026, 11, 27, 14, 30, 0)  # noqa: DTZ001  naive local time, as the stats use

    def ev(self, hours_ago, kind, data=None):
        return (self.NOW - timedelta(hours=hours_ago), kind, data or {})

    def test_journal_parser_reads_both_prefixes(self):
        text = (
            "2026-11-27T10:38:05+05:30 desk python3[12]: 10:38:05 latency: first_text=4.50 first_audio=5.56 synth=0.77 run=4.79 path=hermes listen=1.27\n"
            "2026-11-27T10:38:06+05:30 desk iris-listen[7]: t=5.0 SHADOW weak wake kws=no\n"
            "-- Boot --\n"
        )
        got = list(stats.parse_journal(text))
        self.assertEqual(len(got), 2)
        self.assertTrue(got[0][1].startswith("latency: first_text"))
        self.assertEqual(got[1][1], "t=5.0 SHADOW weak wake kws=no")

    def test_relay_lines(self):
        c = stats.classify_relay
        self.assertEqual(
            c(
                "latency: first_text=1.00 first_audio=2.50 synth=0.2 run=3.00 path=hermes listen=1.1 fast=2.0"
            ),
            ("answer", {"path": "hermes", "first_audio": 2.5}),
        )
        self.assertEqual(
            c("latency: first_text=- first_audio=- synth=- run=- path=fast listen=1.0")[
                1
            ],
            {"path": "fast", "first_audio": None},
        )
        self.assertEqual(
            c("latency: local first_audio=0.51 path=local listen=1.2"),
            ("answer", {"path": "local", "first_audio": 0.51}),
        )
        self.assertEqual(c("local pause (58 ms)"), ("local", {"name": "pause"}))
        self.assertEqual(c("ignored as background audio")[0], "background_drop")
        self.assertEqual(
            c("heard session dropped (no media command, 5 words)")[0], "heard_drop"
        )
        self.assertEqual(c("run run_abc123 (1 in parallel)")[0], "run")
        self.assertEqual(c("run run_abc123 (1 in parallel) (adopted)")[0], "run")
        self.assertIsNone(c("run run_abc123 watcher error: OSError: x"))
        self.assertIsNone(c("run run_abc123: no text after 30 s"))
        self.assertEqual(c("event run.failed")[0], "run_failed")
        self.assertIsNone(c("event run.completed"))
        self.assertEqual(c("fast: keepalive failed: TimeoutError")[0], "keepalive_fail")
        self.assertEqual(
            c("fast: off for 60 s: TimeoutError: timed out")[0], "fast_off"
        )

    def test_listener_lines(self):
        c = stats.classify_listener
        self.assertEqual(c("t=1.0 SHADOW name wake kws=yes")[0], "wake_name")
        self.assertEqual(c("t=1.0 SHADOW weak wake kws=no")[0], "wake_weak")
        self.assertEqual(
            c("t=1.0 WAKE audio_s=2.2 decode_s=0.12 (waiting for command)")[0], "wake"
        )
        self.assertEqual(
            c("t=1.0 ignored (no wake phrase) audio_s=1.6 decode_s=0.25 retry=1")[0],
            "asr_retry",
        )
        self.assertIsNone(c("t=1.0 ignored (no wake phrase) audio_s=1.6 decode_s=0.25"))
        self.assertEqual(
            c("t=9.0 MIC SILENT (digital silence for 10s)")[0], "mic_silent"
        )
        self.assertEqual(c("t=9.0 MIC OK after 30s")[0], "mic_ok")

    def test_lamp_and_dashboard_lines(self):
        self.assertEqual(stats.classify_lamp("iris-lamp: connected")[0], "lamp_connect")
        self.assertEqual(
            stats.classify_lamp("iris-lamp: connection dropped")[0], "lamp_drop"
        )
        self.assertEqual(
            stats.classify_lamp("iris-lamp: connect failed (2 in a row): x")[0],
            "lamp_fail",
        )
        self.assertEqual(
            stats.classify_dashboard(
                "action lamp.preset ok: lamp.preset name=warm -> done"
            )[0],
            "lamp_cmd",
        )
        self.assertIsNone(stats.classify_dashboard("action music.next ok: x"))
        self.assertIsNone(stats.classify_dashboard("action lamp.preset failed: x"))

    def test_percentiles(self):
        self.assertIsNone(stats.percentile([], 50))
        self.assertEqual(stats.percentile([4.0], 95), 4.0)
        values = [1.0, 2.0, 3.0, 4.0, 5.0]
        self.assertEqual(stats.percentile(values, 50), 3.0)
        self.assertAlmostEqual(stats.percentile(values, 95), 4.8)

    def test_compute_counts_and_buckets(self):
        relay = [
            self.ev(1, "answer", {"path": "hermes", "first_audio": 4.0}),
            self.ev(1.2, "answer", {"path": "hermes", "first_audio": 8.0}),
            self.ev(2, "answer", {"path": "local", "first_audio": 0.5}),
            self.ev(30, "answer", {"path": "fast", "first_audio": 2.0}),
            self.ev(3, "local", {"name": "pause"}),
            self.ev(3.1, "local", {"name": "pause"}),
            self.ev(3.2, "local", {"name": "time"}),
            self.ev(4, "background_drop"),
            self.ev(5, "heard_drop"),
            self.ev(6, "run"),
            self.ev(7, "run"),
            self.ev(7.1, "run_failed"),
            self.ev(8, "keepalive_fail"),
        ]
        listener = [
            self.ev(1, "wake"),
            self.ev(1, "wake_name"),
            self.ev(2, "wake"),
            self.ev(2, "wake_weak"),
            self.ev(2.5, "wake"),
            self.ev(3, "asr_retry"),
        ]
        corpus = [
            (self.NOW - timedelta(hours=1), 2.5),
            (self.NOW - timedelta(days=3), 4.0),
        ]
        s24 = stats.compute(
            {"iris-voice-relay": relay, "iris-listen": listener},
            corpus,
            self.NOW,
            "24h",
        )
        self.assertEqual(len(s24["labels"]), 24)
        self.assertEqual(sum(s24["wakes"]["name"]), 1)
        self.assertEqual(sum(s24["wakes"]["weak"]), 1)
        self.assertEqual(sum(s24["wakes"]["other"]), 1)
        self.assertEqual(sum(s24["sessions_by_path"]["hermes"]), 2)
        self.assertEqual(
            sum(s24["sessions_by_path"]["fast"]), 0
        )  # 30 h ago, outside 24h
        self.assertEqual(s24["latency"]["hermes"]["count"], 2)
        self.assertEqual(s24["latency"]["hermes"]["p50"], 6.0)
        self.assertEqual(s24["local_intents"], [("pause", 2), ("time", 1)])
        self.assertEqual(
            (sum(s24["dropped"]["background"]), sum(s24["dropped"]["heard"])), (1, 1)
        )
        self.assertEqual(s24["hermes"], {"runs": 2, "failed": 1})
        self.assertEqual(s24["fast"]["keepalive_failures"], 1)
        self.assertEqual(s24["asr_retries"], 1)
        self.assertEqual(s24["corpus"]["total"], 1)
        s7 = stats.compute(
            {"iris-voice-relay": relay, "iris-listen": listener}, corpus, self.NOW, "7d"
        )
        self.assertEqual(len(s7["labels"]), 7)
        self.assertEqual(sum(s7["sessions_by_path"]["fast"]), 1)
        self.assertEqual(s7["corpus"]["total"], 2)
        self.assertEqual(s7["corpus"]["seconds"], 6.5)

    def test_empty_inputs_do_not_break(self):
        s = stats.compute({}, [], self.NOW, "24h")
        self.assertEqual(s["hermes"], {"runs": 0, "failed": 0})
        self.assertIsNone(s["latency"]["local"]["p50"])
        self.assertTrue(page.render_stats(s)["charts"])

    def test_corpus_index_reads_counts_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "index.jsonl"
            p.write_text(
                '{"ms":1795636053207,"s":4.81,"score":0.59}\nnot json\n{"ms":1795636064192,"s":1.5,"score":0.6}\n'
            )
            rows = stats.read_corpus(str(p))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], 4.81)

    def test_stats_endpoint_uses_the_journal(self):
        fx = Fixture()
        try:
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            (fx.bin / "journal-iris-voice-relay.txt").write_text(
                f"{now} desk python3[1]: 10:00:00 latency: first_text=1 first_audio=2.00 synth=0 run=1 path=hermes listen=1\n"
                f"{now} desk python3[1]: 10:00:01 run run_abc (1 in parallel)\n"
            )
            code, data = fx.request("GET", "/api/stats?window=24h")
            self.assertEqual(code, 200)
            body = json.loads(data)
            self.assertIn(["Hermes runs", 1], body["tiles"])
            code, _ = fx.request("GET", "/api/stats?window=1y")
            self.assertEqual(code, 400)
        finally:
            fx.close()


class ChartTests(unittest.TestCase):
    def svg_of(self, fragment):
        start = fragment.index("<svg")
        end = fragment.index("</svg>") + len("</svg>")
        return ET.fromstring(fragment[start:end])

    def test_stacked_bars_have_axes_titles_legend_and_table(self):
        labels = [f"{h:02d}:00" for h in range(4)]
        html = charts.time_chart(
            "Wakes",
            labels,
            labels,
            [("name", [1, 2, 0, 3]), ("weak", [0, 1, 1, 0])],
            "wakes",
            "hour of day",
        )
        root = self.svg_of(html)
        ns = ""
        titles = [t.text for t in root.iter(ns + "title")]
        self.assertEqual(len(titles), 4)
        self.assertIn("00:00: name 1, weak 0", titles)
        texts = [t.text for t in root.iter(ns + "text")]
        self.assertIn("hour of day", texts)
        self.assertIn("wakes", texts)
        self.assertIn('class="legend"', html)
        self.assertIn("<table>", html)
        self.assertNotIn("nan", html.lower())

    def test_series_keep_their_colour_slot(self):
        a = charts.time_chart("A", ["x"], ["x"], [("hermes", [2])], "n", "t")
        b = charts.bars_chart("B", [("hermes", [3])], ("count",), "n")
        self.assertEqual(charts.slot("hermes"), 4)
        self.assertIn("s4", a)
        self.assertEqual(charts.slot("local"), 1)
        self.assertIn("s1", b)

    def test_line_chart_renders_points(self):
        html = charts.time_chart(
            "L",
            ["a", "b", "c"],
            ["a", "b", "c"],
            [("failures", [0, 3, 1])],
            "failures",
            "day",
            kind="line",
        )
        root = self.svg_of(html)
        self.assertEqual(len(list(root.iter("polyline"))), 1)
        self.assertEqual(len(list(root.iter("circle"))), 3)

    def test_horizontal_bars_and_missing_values(self):
        html = charts.bars_chart(
            "Latency",
            [("hermes", [4.0, 9.5]), ("fast", [None, None])],
            ("p50", "p95"),
            "seconds",
            decimals=2,
            unit=" s",
        )
        self.assertIn("hermes: p50 4.00 s, p95 9.50 s", html)
        self.assertNotIn(">fast<", html)  # a path with no data has no row
        self.svg_of(html)

    def test_empty_data_says_so(self):
        for html in (
            charts.time_chart("E", ["a"], ["a"], [("name", [0])], "n", "t"),
            charts.time_chart("E", ["a"], ["a"], [], "n", "t"),
            charts.bars_chart("E", [], ("count",), "n"),
        ):
            self.assertIn("No data in this window", html)
            self.svg_of(html)

    def test_labels_are_escaped(self):
        html = charts.bars_chart("T", [("<script>x</script>", [1])], ("count",), "n")
        self.assertNotIn("<script>", html)
        self.svg_of(html)

    def test_nice_max(self):
        self.assertEqual(
            [charts.nice_max(v) for v in (0, 1, 3, 7, 12, 130)], [1, 1, 5, 10, 20, 200]
        )


class PageTests(Base):
    def test_page_is_self_contained_and_mobile_ready(self):
        code, data = self.fx.request("GET", "/")
        html = data.decode()
        self.assertEqual(code, 200)
        self.assertIn('name="viewport"', html)
        self.assertIn("prefers-color-scheme:dark", html)
        for tab in ("Overview", "Stats", "Logs", "Controls"):
            self.assertIn(f">{tab}</button>", html)
        self.assertNotRegex(html, r"(src|href)=[\"']https?://")
        self.assertNotIn("cdn", html.lower())
        self.assertIn("10000", html)  # the overview refreshes every 10 s

    def test_csp_uses_a_fresh_nonce(self):
        conn1 = http.client.HTTPConnection("127.0.0.1", self.fx.port)
        csp = []
        for _ in range(2):
            conn1.request("GET", "/", headers={"Tailscale-User-Login": OWNER})
            resp = conn1.getresponse()
            body = resp.read().decode()
            policy = resp.getheader("Content-Security-Policy")
            nonce = policy.split("'nonce-")[1].split("'")[0]
            self.assertIn(f'nonce="{nonce}"', body)
            csp.append(nonce)
        self.assertNotEqual(csp[0], csp[1])
        self.assertIn("default-src 'none'", policy)
        self.assertNotIn("script-src 'unsafe-inline'", policy)

    def test_overview_reads_every_source(self):
        code, data = self.fx.request("GET", "/api/overview")
        self.assertEqual(code, 200)
        d = json.loads(data)
        states = {u["name"]: u["state"] for u in d["units"]["items"]}
        self.assertEqual(states["iris-listen.service"], "ok")
        self.assertEqual(states["iris-lamp.service"], "bad")
        self.assertEqual(states["iris-morning.timer"], "ok")
        self.assertEqual(states["iris-morning.service"], "idle")
        self.assertEqual(d["presence"], {"installed": False})
        self.assertEqual(d["lamp"]["link"], "connected")
        self.assertEqual(
            (d["now_playing"]["title"], d["now_playing"]["artist"]),
            ("Test Song", "Test Artist"),
        )
        self.assertEqual(d["now_playing"]["volume"], 55)
        self.assertEqual(d["mic"]["state"], "ok")

    def test_mic_silent_is_reported(self):
        (self.fx.bin / "mic.txt").write_text(
            "2026-11-27T10:00:00+05:30 desk iris-listen[7]: t=5.0 MIC SILENT (digital silence for 10s)\n"
        )
        status.reset_caches()
        d = json.loads(self.fx.request("GET", "/api/overview")[1])
        self.assertEqual(d["mic"]["state"], "silent")

    def test_corpus_counts_today(self):
        now_ms = int(time.time() * 1000)
        (self.fx.corpus / "index.jsonl").write_text(
            f'{{"ms":{now_ms},"s":2.0,"score":0.6}}\n{{"ms":{now_ms - 5 * 86400000},"s":9.0}}\n'
        )
        stats.reset_caches()
        status.reset_caches()
        d = json.loads(self.fx.request("GET", "/api/overview")[1])
        self.assertEqual(d["corpus"]["clips_today"], 1)
        self.assertEqual(d["corpus"]["seconds_today"], 2.0)

    def test_no_secret_reaches_any_response(self):
        for path in (
            "/",
            "/api/overview",
            "/api/stats?window=7d",
            "/api/logs?unit=iris-listen",
            "/api/controls",
        ):
            code, data = self.fx.request("GET", path)
            self.assertEqual(code, 200, path)
            self.assertNotIn(SECRET_ENV.encode(), data, path)
        for path in (
            "/dash/" + "../" + "../etc/passwd",
            "/%2e%2e/etc/passwd",
            "/api/env",
        ):
            code, data = self.fx.request("GET", path)
            self.assertEqual(code, 404, path)

    def test_children_get_a_small_environment(self):
        env = core.tool_env()
        self.assertNotIn("HERMES_API_KEY", env)
        self.assertEqual(
            set(env)
            - {
                "HOME",
                "USER",
                "LANG",
                "XDG_RUNTIME_DIR",
                "DBUS_SESSION_BUS_ADDRESS",
                "IRIS_LAMP_SOCKET",
            },
            {"PATH"},
        )

    def test_missing_tools_degrade(self):
        for name in ("iris-lamp", "soloist"):
            (self.fx.bin / name).unlink()
        controls.reset_caches()
        status.reset_caches()
        d = json.loads(self.fx.request("GET", "/api/overview")[1])
        self.assertFalse(d["lamp"]["available"])
        self.assertFalse(d["now_playing"]["available"])
        code, _ = self.fx.control("lamp.preset", {"name": "warm"})
        self.assertEqual(code, 400)


HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const data = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
class Node {
  constructor(tag) { this.tag = tag; this.kids = []; this.attrs = {}; this.listeners = {}; this._text = ''; this.hidden = false; this.className = ''; this.value = ''; this.innerHTML = ''; }
  appendChild(c) { if (!(c instanceof Node)) throw new TypeError('appendChild of a non-node'); this.kids.push(c); return c; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(k, f) { this.listeners[k] = f; }
  remove() {}
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); this.kids = []; }
  text() { return this._text + this.innerHTML + this.kids.map(k => k.text()).join(' '); }
}
const nodes = {};
const document = {
  hidden: false,
  createElement: (t) => new Node(t),
  createTextNode: (t) => { const n = new Node('#text'); n._text = t; return n; },
  getElementById: (id) => (nodes[id] = nodes[id] || new Node('div')),
};
nodes['window'] = Object.assign(new Node('select'), { value: '24h' });
nodes['unit'] = Object.assign(new Node('select'), { value: 'iris-listen' });
const sandbox = {
  document, console, JSON, Date, Promise, Array, Object, String, Number, Math, encodeURIComponent, setTimeout,
  location: { pathname: '/dash', hash: '' }, history: { replaceState() {} },
  setInterval: () => 1, clearInterval: () => {},
  fetch: (url, opts) => {
    const path = url.replace(/^\/dash\//, '').split('?')[0];
    const body = data[path];
    return Promise.resolve({ status: body ? 200 : 404, json: () => Promise.resolve(body || {}) });
  },
};
vm.createContext(sandbox);
const wait = () => new Promise(r => setTimeout(r, 30));
(async () => {
  vm.runInContext(fs.readFileSync(process.argv[3], 'utf8'), sandbox);
  await wait();
  const out = { overview: nodes['units'].text() + ' | ' + nodes['cards'].text(), stamp: nodes['stamp'].text() };
  for (const tab of ['stats', 'logs', 'controls']) {
    nodes['tab-' + tab].listeners.click();
    await wait();
  }
  out.stats = nodes['tiles'].text() + ' | ' + nodes['charts'].innerHTML;
  out.logs = nodes['loglist'].text();
  out.controls = nodes['controlbody'].text();
  out.actions = nodes['actions'].text();
  console.log(JSON.stringify(out));
})().catch(e => { console.error('SCRIPT FAILED: ' + e.stack); process.exit(1); });
"""


class ScriptTests(Base):
    """The page script, run under node against the real JSON of every endpoint and a stub DOM."""

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_every_tab_renders_without_error(self):
        data = {}
        for path in ("api/overview", "api/stats", "api/logs", "api/controls"):
            query = "?unit=iris-listen" if path == "api/logs" else ""
            code, raw = self.fx.request("GET", "/" + path + query)
            self.assertEqual(code, 200, path)
            data[path] = json.loads(raw)
        root = pathlib.Path(self.fx.tmp.name)
        (root / "data.json").write_text(json.dumps(data))
        (root / "harness.js").write_text(HARNESS)
        (root / "page.js").write_text(page.SCRIPT)
        proc = subprocess.run(
            [
                "node",
                str(root / "harness.js"),
                str(root / "data.json"),
                str(root / "page.js"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertIn("iris-listen.service", out["overview"])
        self.assertIn("Test Song", out["overview"])
        self.assertIn("Hermes runs", out["stats"])
        self.assertIn("<svg", out["stats"])
        self.assertIn("LISTENING", out["logs"])
        self.assertIn("reveal", out["logs"])  # the masked line has its button
        self.assertIn("ocean", out["controls"])
        self.assertIn("Restart lamp service", out["controls"])
        self.assertIn("iris-voice-relay", out["controls"])


GOOD_STATUS = {
    "Self": {"UserID": 7, "DNSName": "desk.example.ts.net."},
    "User": {"7": {"LoginName": "owner@example.com"}},
}


class InitTests(unittest.TestCase):
    """`iris-dashboard --init` takes the owner from the node's own tailnet identity."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()  # nosafe: SAFE401
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        tool = self.bin / "tailscale"
        tool.write_text(FAKE.replace("/usr/bin/env python3", sys.executable, 1))
        tool.chmod(0o755)
        self.target = root / "cfg" / "dashboard.json"
        self.saved = dict(os.environ)
        os.environ["IRIS_DASH_BIN_DIR"] = str(self.bin)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.saved)))

    def status(self, me):
        (self.bin / "tailscale.json").write_text(json.dumps(me))

    def test_writes_a_private_config_for_the_node_owner(self):
        self.status(GOOD_STATUS)
        path = dashboard.init_config(str(self.target))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        cfg = core.load_config(str(path))
        self.assertEqual(
            (cfg.owner_login, cfg.origin, cfg.port),
            ("owner@example.com", "https://desk.example.ts.net", 8660),
        )

    def test_does_not_overwrite_without_force(self):
        self.status(GOOD_STATUS)
        dashboard.init_config(str(self.target))
        with self.assertRaises(core.ConfigError):
            dashboard.init_config(str(self.target))
        self.status({**GOOD_STATUS, "User": {"7": {"LoginName": "new@example.com"}}})
        dashboard.init_config(str(self.target), force=True)
        self.assertEqual(
            core.load_config(str(self.target)).owner_login, "new@example.com"
        )

    def test_tagged_or_odd_nodes_are_refused(self):
        for me in (
            {
                "Self": {"UserID": 0, "DNSName": "x.ts.net."},
                "User": {"0": {"LoginName": "tagged-devices"}},
            },
            {"Self": {"DNSName": "x.ts.net."}, "User": {}},
            {},
        ):
            self.status(me)
            with self.assertRaises(core.ConfigError):
                dashboard.init_config(str(self.target))
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
