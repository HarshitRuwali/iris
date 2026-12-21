#!/usr/bin/env python3
"""deploy/voice/deploy-check.py against fakes: stub systemctl, journalctl, ffmpeg,
iris-listen and iris-matrix-send, a fake iris-tts socket, a fake /proc and a fake relay
thread that consumes spooled test sessions and writes journal lines. Covers the parsing and
decision functions, the `--transcribe` conversation and the whole run (pass, each kind of
failure, --quiet, --dry-run). Nothing real is started, spoken, spooled or posted."""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import socketserver
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "deploy_check", ROOT / "deploy/voice/deploy-check.py"
)
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)

LISTEN_STUB = """#!/usr/bin/env python3
import os, sys
texts = os.environ["FAKE_TEXTS"].split("|")
hot = os.environ.get("HOTWORDS_FILE", "")
print("READY HOTWORDS on file=" + hot if hot else "READY HOTWORDS off", flush=True)
n = 0
while True:
    header = sys.stdin.buffer.readline()
    if not header:
        break
    sys.stdin.buffer.read(int(header))
    print("TEXT " + texts[n % len(texts)], flush=True)
    n += 1
"""
SYSTEMCTL_STUB = """#!/usr/bin/env bash
unit="$3"
case "$*" in
  *InvocationID*) echo inv123 ;;
  *Environment*) echo 'HOTWORDS_FILE=/h.txt BPE_VOCAB=/v.vocab "FOO=a b" WAKE_TEXT=1' ;;
  *) state=$(cat "$STATE/$unit.state" 2>/dev/null || echo missing)
     if [ "$state" = missing ]; then echo LoadState=not-found; else
       echo LoadState=loaded; echo ActiveState="$state"; echo SubState=running; fi ;;
esac
"""
JOURNALCTL_STUB = """#!/usr/bin/env bash
case "$*" in
  *_SYSTEMD_INVOCATION_ID*) cat "$STATE/listener.log" ;;
  *) cat "$STATE/relay.log" ;;
esac
"""
MATRIX_STUB = """#!/usr/bin/env bash
# the text comes on stdin, never as an argument
[ "$#" -eq 0 ] || { echo "unexpected arguments: $*" >&2; exit 2; }
cat >>"$STATE/matrix.log"
echo >>"$STATE/matrix.log"
[ -z "$MATRIX_QUEUED" ] || echo "queued: the homeserver is unreachable; the gateway will retry" >&2
exit "${MATRIX_EXIT:-0}"
"""
FFMPEG_STUB = """#!/usr/bin/env bash
if [ -n "$FFMPEG_FAIL" ]; then exit 1; fi
head -c 4000 /dev/zero
"""
WPCTL_STUB = """#!/usr/bin/env bash
# the stub never changes anything: a `set-mute` is a test failure
# the default source is node 51 (named in `status -n`); a listener on SRC records from node 77
if [ "$1 $2" = "status -n" ]; then
  echo " ├─ Sources:"
  echo " │  *   51. alsa_input.default [vol: 0.40]"
  echo " │      77. alsa_input.emeet [vol: 0.40]"
  echo " ├─ Sinks:"
  echo " │  *   35. alsa_output.desk [vol: 0.80]"
  exit 0
fi
# the sink: an `inspect` shows no ALSA card (so the hardware is never read, never the real one)
[ "$1" = inspect ] && exit 1
# like WirePlumber 0.5, a node name is refused: only an id or an alias is a valid target
case "$2" in
  [0-9]*|@*) ;;
  *) echo "Error: '$2' is not a valid number" >&2; exit 1 ;;
esac
[ "$1 $2" = "get-volume 35" ] && {
  if [ -e "$STATE/sink-muted" ]; then echo "Volume: 0.80 [MUTED]"; else echo "Volume: 0.80"; fi
  echo "$2" >>"$STATE/wpctl.asked"
  exit 0
}
[ "$1 $2" = "get-volume @DEFAULT_AUDIO_SINK@" ] && {
  if [ -e "$STATE/sink-muted" ]; then echo "Volume: 0.80 [MUTED]"; else echo "Volume: 0.80"; fi
  exit 0
}
[ "$1" = get-volume ] || { echo "unexpected: $*" >&2; exit 2; }
case "$2" in
  @DEFAULT_AUDIO_SOURCE@) f=source-muted ;;
  77) f=emeet-muted ;;
  *) exit 2 ;;
esac
echo "$2" >>"$STATE/wpctl.asked"
if [ -e "$STATE/$f" ]; then echo "Volume: 0.40 [MUTED]"; else echo "Volume: 0.40"; fi
"""
DEFAULT_TEXTS = (
    "Iris, what time is it?|Set a timer for 10 minutes|Turn off the desk lamp."
)


def script(path, body):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class TtsHandler(socketserver.StreamRequestHandler):
    def handle(self):
        request = json.loads(self.rfile.readline())
        if self.server.refuse:
            self.wfile.write(b'{"ok":false,"error":"no"}\n')
            return
        pathlib.Path(request["out"]).write_bytes(b"RIFF")
        self.wfile.write(b'{"ok":true,"audio_s":1.0,"synth_s":0.1}\n')


class FakeRelay(threading.Thread):
    """Takes each spooled json like the relay: logs it as a test session, moves it away."""

    def __init__(self, data, log, mode):
        super().__init__(daemon=True)
        self.data, self.log, self.mode = data, log, mode
        self.stop = threading.Event()

    def say(self, *lines):
        with open(self.log, "a") as f:
            f.writelines(f"15:00:00 {line}\n" for line in lines)

    def run(self):
        while not self.stop.wait(0.05):
            self.sweep()

    def sweep(self):
        if self.mode == "silent":
            return
        for j in sorted((self.data / "voice-spool").glob("*.json")):
            self.take(j)

    def take(self, j):
        data = json.loads(j.read_text())
        self.say("test session")
        if data["origin"] == "heard":
            self.say("test: heard session would be dropped")
        elif data["text"] == "what time is it":
            self.say(f"test: local time would run do_time, not run [{j.stem}]")
            if self.mode == "spoke":
                self.say("local time (54 ms)")
        else:
            self.say("run run_1 (1 in parallel)", f"test reply: [{j.stem}] ok")
        j.rename(self.data / "voice-notes" / j.name)


class QuickPoll:
    """The `time` module as the tool sees it, with its poll sleeps (`time.sleep(0.5)` between
    two looks at the relay's journal) cut to a few milliseconds. The tool still loops until
    the journal line shows up or its deadline passes, so the wait stays a wait for the
    condition; only the gap between two looks is shorter. Everything else is the real clock."""

    POLL_S = 0.01

    def sleep(self, seconds):
        time.sleep(min(seconds, self.POLL_S))

    def __getattr__(self, name):
        return getattr(time, name)


class Fakes(unittest.TestCase):
    """A fake box: stubs on disk, environment variables that point the tool at them."""

    def setUp(self):
        t = pathlib.Path(tempfile.mkdtemp(prefix="dc"))
        self.addCleanup(shutil.rmtree, t, True)
        self.t, self.state, self.data = t, t / "state", t / "data"
        for d in (self.state, self.data / "voice-spool", self.data / "voice-notes"):
            d.mkdir(parents=True)
        self.model = t / "model"
        self.model.mkdir()
        for unit in dc.DEFAULT_UNITS:
            (self.state / f"{unit}.state").write_text("active")
        (self.state / "listener.log").write_text(
            "READY threshold=0.25\nHOTWORDS on file=/h.txt vocab=/v\n"
        )
        (self.state / "relay.log").write_text("")
        (self.data / "voice-spool" / ".mic-state").write_text(
            '{"state": "ok", "since": 1700000000}\n'
        )
        for name, body in (
            ("systemctl", SYSTEMCTL_STUB),
            ("journalctl", JOURNALCTL_STUB),
            ("iris-matrix-send", MATRIX_STUB),
            ("ffmpeg", FFMPEG_STUB),
            ("iris-listen", LISTEN_STUB),
            ("wpctl", WPCTL_STUB),
        ):
            script(t / name, body)
        proc = t / "proc" / "123"
        proc.mkdir(parents=True)
        argv = ["/b/iris-listen", "/kws", "/kw.txt", str(self.model)]
        (proc / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
        (proc / "cgroup").write_text("0::/user.slice/app.slice/iris-listen.service\n")
        self.hermes = t / "hermes"
        (self.hermes / "plugins/test-session-guard").mkdir(parents=True)
        (self.hermes / "plugins/test-session-guard/plugin.yaml").write_text("name: x\n")
        self.set_plugins("sudo-approval-gate", "test-session-guard")
        env = {
            "HERMES_HOME": str(self.hermes),
            "STATE": str(self.state),
            "IRIS_DATA_DIR": str(self.data),
            "HOME": str(t / "home"),  # never the real ~/.config/iris/env
            "IRIS_SINK": "",
            "XDG_RUNTIME_DIR": str(t / "rt"),
            "DEPLOY_CHECK_SYSTEMCTL": str(t / "systemctl"),
            "DEPLOY_CHECK_JOURNALCTL": str(t / "journalctl"),
            "DEPLOY_CHECK_FFMPEG": str(t / "ffmpeg"),
            "DEPLOY_CHECK_LISTEN": str(t / "iris-listen"),
            "DEPLOY_CHECK_PROC": str(t / "proc"),
            "DEPLOY_CHECK_WPCTL": str(t / "wpctl"),
            "IRIS_MATRIX_SEND": str(t / "iris-matrix-send"),
            "FAKE_TEXTS": DEFAULT_TEXTS,
            "MATRIX_EXIT": "0",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        clock = mock.patch.object(dc, "time", QuickPoll())
        clock.start()
        self.addCleanup(clock.stop)
        (t / "rt").mkdir()
        self.tts = socketserver.UnixStreamServer(
            str(t / "rt/iris-tts.sock"), TtsHandler
        )
        self.tts.refuse = False
        threading.Thread(
            target=self.tts.serve_forever, args=(0.05,), daemon=True
        ).start()
        self.addCleanup(self.tts.server_close)
        self.addCleanup(self.tts.shutdown)
        self.relay = None
        dc.load_speaker_module().reset()  # no node id or card cached from another test

    def set_plugins(self, *names, indent="    "):
        """config.yaml with the given plugins enabled; ``indent=""`` writes the list level
        with its key, the layout PyYAML emits by default."""
        lines = "".join(f"{indent}- {n}\n" for n in names)
        (self.hermes / "config.yaml").write_text(
            f"model:\n  default: x\nplugins:\n  clone_timeout_seconds: 300\n  enabled:\n{lines}"
            "  disabled:\n    - another\n"
            "display:\n  enabled:\n    - not-a-plugin\n"
        )

    def start_relay(self, mode="normal"):
        self.relay = FakeRelay(self.data, self.state / "relay.log", mode)
        self.relay.start()
        self.addCleanup(self.relay.stop.set)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dc.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def spool_left(self):
        """What the check left in the spool, apart from the listener's `.mic-state`."""
        return [
            p.name
            for p in (self.data / "voice-spool").iterdir()
            if p.name != ".mic-state"
        ]

    def matrix(self):
        p = self.state / "matrix.log"
        return p.read_text() if p.exists() else ""


class Pure(unittest.TestCase):
    def test_unit_states(self):
        self.assertEqual(
            dc.judge_unit(
                dc.parse_show("LoadState=loaded\nActiveState=active\nSubState=running")
            ),
            (True, "active/running"),
        )
        self.assertFalse(
            dc.judge_unit({"LoadState": "loaded", "ActiveState": "failed"})[0]
        )
        self.assertEqual(
            dc.judge_unit({"LoadState": "not-found"}), (False, "not installed")
        )
        self.assertFalse(dc.judge_unit({})[0])

    def test_ready_log(self):
        ok = "READY x\nHOTWORDS on file=/a"
        self.assertTrue(dc.judge_ready_log(ok)[0])
        self.assertFalse(dc.judge_ready_log("HOTWORDS on file=/a")[0])
        self.assertFalse(dc.judge_ready_log("READY x")[0])
        self.assertIn("off", dc.judge_ready_log("READY x\nHOTWORDS off")[1])
        self.assertFalse(dc.judge_ready_log("")[0])

    def test_find_listener_takes_only_the_unit_process(self):
        unit = "0::/app.slice/iris-listen.service"
        main = (["/b/iris-listen", "/kws", "/kw", "/model"], unit)
        child = (["/b/iris-listen", "--transcribe", "/other"], unit)
        stray = (
            ["/b/iris-listen", "/kws", "/kw", "/smoke-model"],
            "0::/session-3.scope",
        )
        self.assertEqual(dc.find_listener([child, stray, main]), "/model")
        self.assertIsNone(dc.find_listener([child, stray]))
        self.assertIsNone(dc.find_listener([([], unit)]))

    def test_transcripts(self):
        expected = ("timer", "minutes")
        self.assertTrue(dc.judge_transcript("Set a timer for 10 minutes.", expected)[0])
        ok, detail = dc.judge_transcript("Set a time for 10 minutes", expected)
        self.assertFalse(ok)
        self.assertIn("timer", detail)
        self.assertEqual(
            dc.judge_transcript("  ", expected), (False, "empty transcript")
        )
        self.assertEqual(dc.words("Iris, what's up?"), ["iris", "what's", "up"])

    def test_transcriber_env_takes_only_hotword_settings(self):
        env = dc.transcriber_env(
            {"HOTWORDS_FILE": "/h", "BPE_VOCAB": "/v", "SPOOL_DIR": "/s"}
        )
        self.assertEqual((env["HOTWORDS_FILE"], env["BPE_VOCAB"]), ("/h", "/v"))
        self.assertNotEqual(env.get("SPOOL_DIR"), "/s")

    def test_local_judgement(self):
        good = (
            "15:00:00 test session\n"
            "15:00:00 test: local time would run do_time, not run [1700000000123]\n"
        )
        self.assertTrue(dc.judge_local_test(good)[0])
        self.assertFalse(dc.judge_local_test("")[0])
        self.assertFalse(dc.judge_local_test("test session\n")[0])
        for spoke in (
            "local time (54 ms)",
            "latency: local first_audio=1",
            "announce (4 chars)",
        ):
            self.assertFalse(
                dc.judge_local_test(good + f"15:00:01 {spoke}\n")[0], spoke
            )

    def test_heard_and_model_judgement(self):
        heard = "test session\ntest: heard session would be dropped\n"
        self.assertTrue(dc.judge_heard_test(heard)[0])
        self.assertFalse(dc.judge_heard_test("test session\n")[0])
        self.assertFalse(
            dc.judge_heard_test(heard + "heard session dropped\nlocal x (1 ms)")[0]
        )
        model = (
            "test session\nrun run_1 (1 in parallel)\ntest reply: [1700000000123] ok\n"
        )
        self.assertTrue(dc.judge_model_test(model)[0])
        self.assertFalse(dc.judge_model_test("test session\nrun run_1\n")[0])
        self.assertFalse(dc.judge_model_test(model + "latency: first_audio=2\n")[0])

    def test_summary_line(self):
        r = dc.Result
        self.assertEqual(
            dc.summary_line([r("a", "pass"), r("b", "pass")]),
            "deploy check: pass (2 checks)",
        )
        self.assertEqual(
            dc.summary_line([r("a", "pass"), r("b", "skip")]),
            "deploy check: pass (1 checks, 1 skipped)",
        )
        self.assertEqual(
            dc.summary_line([r("a", "fail"), r("b", "pass"), r("c", "fail")]),
            "deploy check: fail (3 checks) | fail: a, c",
        )
        self.assertEqual(
            dc.summary_line([r("a", "pass"), r("m", "warn"), r("s", "skip")]),
            "deploy check: pass (2 checks, 1 warned, 1 skipped) | warn: m",
        )
        self.assertEqual(
            dc.summary_line([r("a", "fail"), r("m", "warn")]),
            "deploy check: fail (2 checks, 1 warned) | fail: a | warn: m",
        )

    def test_units_option_adds_the_suffix(self):
        args = dc.parse_args(["--units", "iris-tts,iris-presence.timer"])
        self.assertEqual(args.unit_list, ["iris-tts.service", "iris-presence.timer"])
        self.assertEqual(args.optional_units, ())

    def test_default_units_make_the_other_features_optional(self):
        args = dc.parse_args([])
        self.assertEqual(args.unit_list, list(dc.DEFAULT_UNITS))
        self.assertEqual(args.optional_units, dc.OPTIONAL_UNITS)
        self.assertEqual(set(dc.OPTIONAL_UNITS) & set(dc.REQUIRED_UNITS), set())


class SpeakerPure(unittest.TestCase):
    """judge_speaker maps the reader's Diagnosis onto a status; the reader is tested on its own
    in services/iris-voice-relay/tests/test_speaker_hw.py."""

    def diagnosis(self, state, problems=(), hardware=True):
        return dc.load_speaker_module().Diagnosis(state, list(problems), hardware)

    def test_the_verdict_becomes_a_status(self):
        describe = lambda found: "; ".join(f"{w} -> {f}" for w, f in found)
        status, detail = dc.judge_speaker(self.diagnosis("ok"), describe)
        self.assertEqual(status, "pass")
        self.assertIn("volume and switch are up", detail)
        status, detail = dc.judge_speaker(
            self.diagnosis("silent", [("card volume 0", "run the fix")]), describe
        )
        self.assertEqual(status, "warn")
        self.assertIn("speaker silent: card volume 0 -> run the fix", detail)
        status, detail = dc.judge_speaker(
            self.diagnosis("risk", [("no rule", "install it")]), describe
        )
        self.assertEqual(status, "warn")
        self.assertIn("speaker at risk: no rule -> install it", detail)
        self.assertNotIn("silent", detail)
        self.assertEqual(
            dc.judge_speaker(self.diagnosis("unknown"), describe)[0], "skip"
        )

    def test_a_pass_does_not_claim_a_card_it_could_not_read(self):
        status, detail = dc.judge_speaker(self.diagnosis("ok", hardware=False), str)
        self.assertEqual(status, "pass")
        self.assertIn("could not be read", detail)
        self.assertNotIn("switch are up", detail)

    def test_the_real_reader_is_found_in_a_checkout(self):
        self.assertTrue(hasattr(dc.load_speaker_module(), "diagnose"))

    def test_source_id_lives_in_the_shared_module_only(self):
        self.assertFalse(hasattr(dc, "source_id"))


class MicrophonePure(unittest.TestCase):
    def test_state_file_judgement(self):
        ok = '{"state": "ok", "since": 1700000000}'
        silent = '{"state": "silent", "since": 1700000000, "unmute": "none"}'
        self.assertEqual(dc.judge_mic_state(ok)[0], "pass")
        status, detail = dc.judge_mic_state(silent)
        self.assertEqual(status, "warn")
        self.assertIn("microphone silent for ", detail)
        self.assertIn("(since 20", detail)
        self.assertIn("press the EMEET button", detail)
        self.assertIn("wpctl set-mute @DEFAULT_AUDIO_SOURCE@ 0", detail)
        self.assertIn("run: wpctl set-mute 77 0", dc.judge_mic_state(silent, "77")[1])
        self.assertEqual(dc.judge_mic_state(None)[0], "skip")
        for bad in (
            "",
            "{",
            "[]",
            "null",
            '{"state": "ok"}',
            '{"state": "x", "since": 1}',
        ):
            self.assertEqual(dc.judge_mic_state(bad)[0], "skip", bad)
        self.assertEqual(
            dc.judge_mic_state('{"state": "ok", "since": true}')[0], "skip"
        )

    def test_source_mute_judgement(self):
        self.assertEqual(dc.judge_source_mute(0, "Volume: 0.40\n")[0], "pass")
        self.assertEqual(dc.judge_source_mute(0, "Volume: 0.40 [MUTED]\n")[0], "warn")
        self.assertEqual(dc.judge_source_mute(127, "FileNotFoundError")[0], "skip")
        self.assertEqual(dc.judge_source_mute(1, "no pipewire")[0], "skip")

    def test_time_silent(self):
        utc = dc.datetime.timezone.utc
        at = lambda secs: dc.datetime.datetime.fromtimestamp(secs, utc)
        silent = '{"state": "silent", "since": 1000, "unmute": "none"}'
        for secs, want in (
            (1000 + 30, "0 min"),
            (1000 + 7 * 60, "7 min"),
            (1000 + 3 * 3600 + 120, "3 h 2 min"),
            (1000 + 50 * 3600, "2 d 2 h"),
        ):
            detail = dc.judge_mic_state(silent, now=at(secs))[1]
            self.assertIn(f"microphone silent for {want} (since ", detail)

    def test_source_of_the_listener_and_its_wpctl_id(self):
        rec = ["pw-record", "--target", "alsa_input.emeet", "--raw", "-"]
        procs = [
            (["pw-record", "--raw"], "0::/app.slice/iris-listen.service"),
            (rec, "0::/app.slice/other.service"),
        ]
        self.assertIsNone(dc.listener_source(procs))
        procs.append((rec, "0::/app.slice/iris-listen.service"))
        self.assertEqual(dc.listener_source(procs), "alsa_input.emeet")
        status = " │  *   51. alsa_input.default [vol: 1.00]\n │      77. alsa_input.emeet [vol: 1]"
        self.assertEqual(
            dc.load_speaker_module().source_id(status, "alsa_input.emeet"), "77"
        )
        self.assertEqual(
            dc.load_speaker_module().source_id(status, "alsa_input.eme"), None
        )


class Transcribing(Fakes):
    def child(self, texts, hot=True):
        env = dict(os.environ, FAKE_TEXTS=texts)
        if hot:
            env["HOTWORDS_FILE"] = "/h"
        else:
            env.pop("HOTWORDS_FILE", None)
        return dc.Transcriber([str(self.t / "iris-listen"), "--transcribe", "/m"], env)

    def test_conversation(self):
        child = self.child("one|two")
        self.addCleanup(child.close)
        self.assertIn("HOTWORDS on", child.ready())
        self.assertEqual(child.transcribe(b"\0" * 3000), "one")
        self.assertEqual(child.transcribe(b"\0" * 9), "two")

    def test_missing_binary_and_silent_child(self):
        with self.assertRaises(dc.TranscribeError):
            dc.Transcriber(["/nonexistent/iris-listen"], dict(os.environ))
        child = dc.Transcriber(["sleep", "30"], dict(os.environ))
        self.addCleanup(child.close)
        self.addCleanup(child.proc.kill)
        with self.assertRaises(dc.TranscribeError):
            child.read_line(0.3)

    def test_unit_environment_parses_quoted_values(self):
        env = dc.unit_environment("iris-listen.service")
        self.assertEqual(env["HOTWORDS_FILE"], "/h.txt")
        self.assertEqual(env["FOO"], "a b")


class Whole(Fakes):
    def test_everything_passes(self):
        self.start_relay()
        code, out, _ = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertIn("SKIP relay model run", out)
        self.assertIn("PASS test-session-guard plugin", out)
        # the units, the guard plugin, the listener log and model dir, the hotwords, three
        # phrases, the microphone, the speaker, two relay cases
        checks = len(dc.DEFAULT_UNITS) + 11
        self.assertEqual(
            self.matrix().strip(), f"deploy check: pass ({checks} checks, 1 skipped)"
        )
        # nothing is left behind in the spool or in voice-notes
        self.assertEqual(self.spool_left(), [])
        self.assertEqual(list((self.data / "voice-notes").iterdir()), [])

    def test_guard_plugin_installed_but_not_enabled_warns_and_does_not_fail(self):
        self.start_relay()
        self.set_plugins("sudo-approval-gate")
        code, out, _ = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertIn("WARN test-session-guard plugin", out)
        self.assertIn("hermes plugins enable test-session-guard", out)
        self.assertIn("systemctl --user reload hermes-gateway", out)
        self.assertNotIn("restart hermes-gateway", out)
        checks = len(dc.DEFAULT_UNITS) + 11
        self.assertEqual(
            self.matrix().strip(),
            f"deploy check: pass ({checks} checks, 1 warned, 1 skipped)"
            " | warn: test-session-guard plugin",
        )

    def test_guard_plugin_enabled_in_the_unindented_list_layout_passes(self):
        self.start_relay()
        self.set_plugins("sudo-approval-gate", "test-session-guard", indent="  ")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS test-session-guard plugin", out)

    def test_a_guard_warning_does_not_hide_a_failure(self):
        self.start_relay()
        self.set_plugins("sudo-approval-gate")
        (self.state / "iris-lamp.service.state").write_text("inactive")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1, out)
        self.assertIn("WARN test-session-guard plugin", out)
        self.assertIn("FAIL unit iris-lamp.service", out)

    def test_guard_plugin_not_installed_is_skipped(self):
        self.start_relay()
        shutil.rmtree(self.hermes / "plugins")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("SKIP test-session-guard plugin", out)

    def test_guard_plugin_unreadable_config_fails(self):
        self.start_relay()
        (self.hermes / "config.yaml").unlink()
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL test-session-guard plugin: cannot read config.yaml", out)

    def test_summary_line_names_warnings(self):
        results = [
            dc.Result("a", "pass"),
            dc.Result("b", "warn", "w"),
            dc.Result("c", "skip"),
        ]
        self.assertEqual(
            dc.summary_line(results),
            "deploy check: pass (2 checks, 1 warned, 1 skipped) | warn: b",
        )
        results.append(dc.Result("d", "fail"))
        self.assertEqual(
            dc.summary_line(results),
            "deploy check: fail (3 checks, 1 warned, 1 skipped) | fail: d | warn: b",
        )

    def test_enabled_plugins_reads_block_and_inline_lists(self):
        text = "plugins:\n  enabled:\n    - a  # note\n    - 'b'\n  other: 1\nx:\n  enabled:\n    - c\n"
        self.assertEqual(dc.enabled_plugins(text), ["a", "b"])
        self.assertEqual(
            dc.enabled_plugins('plugins:\n  enabled: [a, "b"]\n'), ["a", "b"]
        )
        self.assertEqual(dc.enabled_plugins("plugins:\n  enabled:\n"), [])
        unindented = (
            "plugins:\n  enabled:\n  - a\n  - 'b'  # note\n  disabled:\n  - x\ny: 1\n"
        )
        self.assertEqual(dc.enabled_plugins(unindented), ["a", "b"])
        self.assertEqual(
            dc.enabled_plugins("plugins:\n  enabled:\n  - a\nother:\n- z\n"), ["a"]
        )
        self.assertEqual(dc.enabled_plugins("model: x\n"), [])

    def test_with_model_runs_the_third_session(self):
        self.start_relay()
        code, out, _ = self.run_main("--with-model", "--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS relay model run", out)

    def mic_state(self, text):
        path = self.data / "voice-spool" / ".mic-state"
        if text is None:
            path.unlink()
        else:
            path.write_text(text)

    def test_silent_microphone_state_warns_and_does_not_fail_the_run(self):
        self.start_relay()
        self.mic_state('{"state": "silent", "since": 1700000000, "unmute": "none"}')
        code, out, _ = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertRegex(out, r"WARN microphone: microphone silent for \d+ d \d+ h")
        self.assertIn("wpctl set-mute @DEFAULT_AUDIO_SOURCE@ 0", out)
        checks = len(dc.DEFAULT_UNITS) + 11
        self.assertEqual(
            self.matrix().strip(),
            f"deploy check: pass ({checks} checks, 1 warned, 1 skipped) | warn: microphone",
        )
        # reading only: the state file is left as the listener wrote it
        self.assertIn("silent", (self.data / "voice-spool" / ".mic-state").read_text())

    def test_a_muted_sink_warns_with_the_fix_and_does_not_fail_the_run(self):
        self.start_relay()
        (self.state / "sink-muted").write_text("")
        code, out, _ = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertIn("WARN speaker: speaker silent: the sink is muted", out)
        self.assertIn("wpctl set-mute @DEFAULT_AUDIO_SINK@ 0", out)
        self.assertIn("| warn: speaker", self.matrix())

    def test_a_named_sink_from_the_env_file_reaches_wpctl_as_an_id(self):
        # IRIS_SINK is a node name in ~/.config/iris/env; wpctl 0.5 refuses names
        self.start_relay()
        (self.t / "home" / ".config" / "iris").mkdir(parents=True)
        (self.t / "home" / ".config" / "iris" / "env").write_text(
            "IRIS_SINK=alsa_output.desk\n"
        )
        (self.state / "sink-muted").write_text("")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("WARN speaker: speaker silent: the sink is muted", out)
        self.assertIn("wpctl set-mute 35 0", out)
        self.assertNotIn("alsa_output.desk 0", out)
        self.assertIn("35", (self.state / "wpctl.asked").read_text().split())

    def test_an_audible_speaker_passes(self):
        self.start_relay()
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS speaker:", out)

    def test_a_warning_does_not_hide_a_failure(self):
        self.start_relay()
        self.mic_state('{"state": "silent", "since": 1700000000, "unmute": "none"}')
        (self.state / "iris-tts.service.state").write_text("inactive")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn("WARN microphone", out)

    def test_ok_microphone_state_passes(self):
        self.start_relay()
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS microphone:", out)

    def test_absent_or_malformed_state_is_skipped_with_a_reason(self):
        for text in (None, "{not json", '{"state": "weird", "since": 1}'):
            with self.subTest(text=text):
                self.mic_state(text)
                # the fake wpctl says unmuted, which is a pass on its own
                self.assertEqual(dc.check_microphone().status, "pass")
                os.environ["DEPLOY_CHECK_WPCTL"] = str(self.t / "no-such-wpctl")
                mic = dc.check_microphone()
                self.assertEqual(mic.status, "skip")
                want = "no .mic-state" if text is None else "not readable"
                self.assertIn(want, mic.detail)
                self.assertIn("wpctl is not available", mic.detail)
                os.environ["DEPLOY_CHECK_WPCTL"] = str(self.t / "wpctl")

    def test_muted_source_warns_even_when_the_listener_says_ok(self):
        self.start_relay()
        (self.state / "source-muted").write_text("")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("WARN microphone: the audio source is muted", out)
        self.assertIn("press the EMEET button", out)

    def test_muted_source_warns_without_a_state_file(self):
        self.mic_state(None)
        (self.state / "source-muted").write_text("")
        self.assertEqual(dc.check_microphone().status, "warn")

    def listener_on_src(self):
        """The listener's pw-record runs with `--target alsa_input.emeet` (SRC set)."""
        proc = self.t / "proc" / "124"
        proc.mkdir()
        argv = ["pw-record", "--target", "alsa_input.emeet", "--raw", "-"]
        (proc / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
        (proc / "cgroup").write_text("0::/user.slice/app.slice/iris-listen.service\n")

    def asked(self):
        return (self.state / "wpctl.asked").read_text().split()

    def test_the_listeners_own_source_is_checked_when_src_is_set(self):
        self.listener_on_src()
        # the default source is muted, the listener's is not: nothing to warn about
        (self.state / "source-muted").write_text("")
        mic = dc.check_microphone()
        self.assertEqual(mic.status, "pass", mic.detail)
        self.assertEqual(self.asked(), ["77"])
        # the listener's is muted, the default one is not
        (self.state / "source-muted").unlink()
        (self.state / "emeet-muted").write_text("")
        mic = dc.check_microphone()
        self.assertEqual(mic.status, "warn")
        self.assertIn("wpctl set-mute 77 0", mic.detail)

    def test_a_source_wpctl_does_not_know_is_skipped_not_guessed(self):
        self.listener_on_src()
        (self.t / "proc" / "124" / "cmdline").write_bytes(
            b"pw-record\0--target\0gone\0-\0"
        )
        self.mic_state(None)
        mic = dc.check_microphone()
        self.assertEqual(mic.status, "skip")
        self.assertIn("gone is not in wpctl status", mic.detail)

    def test_without_src_the_default_source_is_checked(self):
        dc.check_microphone()
        self.assertEqual(self.asked(), ["@DEFAULT_AUDIO_SOURCE@"])

    def test_missing_wpctl_leaves_the_state_file_to_decide(self):
        self.start_relay()
        os.environ["DEPLOY_CHECK_WPCTL"] = str(self.t / "no-such-wpctl")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("PASS microphone:", out)
        self.mic_state('{"state": "silent", "since": 1700000000, "unmute": "none"}')
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 0, out)
        self.assertIn("WARN microphone: microphone silent for", out)

    def test_inactive_unit_fails_and_is_named(self):
        self.start_relay()
        (self.state / "iris-lamp.service.state").write_text("inactive")
        code, out, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("FAIL unit iris-lamp.service: inactive/running", out)
        self.assertEqual(
            self.matrix().strip(),
            f"deploy check: fail ({len(dc.DEFAULT_UNITS) + 11} checks, 1 skipped)"
            " | fail: unit iris-lamp.service",
        )

    def test_uninstalled_required_unit_fails(self):
        self.start_relay()
        (self.state / "hermes-gateway.service.state").unlink()
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn("FAIL unit hermes-gateway.service: not installed", out)

    def test_uninstalled_optional_units_are_skipped_not_failed(self):
        self.start_relay()
        for unit in dc.OPTIONAL_UNITS:
            (self.state / f"{unit}.state").unlink()
        code, out, _ = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)
        for unit in dc.OPTIONAL_UNITS:
            self.assertIn(f"SKIP unit {unit}: not installed", out)
        checks = len(dc.REQUIRED_UNITS) + 11
        self.assertEqual(
            self.matrix().strip(),
            f"deploy check: pass ({checks} checks, {len(dc.OPTIONAL_UNITS) + 1} skipped)",
        )

    def test_installed_but_inactive_optional_unit_fails(self):
        self.start_relay()
        (self.state / "iris-dashboard.service.state").write_text("inactive")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn("FAIL unit iris-dashboard.service: inactive/running", out)

    def test_naming_an_optional_unit_makes_it_required(self):
        self.start_relay()
        (self.state / "iris-presence.timer.state").unlink()
        code, out, _ = self.run_main(
            "--quiet", "--units", "iris-tts,iris-presence.timer"
        )
        self.assertEqual(code, 1)
        self.assertIn("FAIL unit iris-presence.timer: not installed", out)
        self.assertIn("PASS unit iris-tts.service", out)

    def test_units_option_limits_the_list(self):
        self.start_relay()
        (self.state / "iris-lamp.service.state").write_text("inactive")
        code, out, _ = self.run_main("--quiet", "--units", "iris-tts,iris-listen")
        self.assertEqual(code, 0, out)
        self.assertNotIn("iris-lamp", out)

    def test_listener_without_hotwords_fails(self):
        self.start_relay()
        (self.state / "listener.log").write_text("READY x\nHOTWORDS off\n")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn(
            "FAIL listener READY and HOTWORDS on: hotword boosting is off", out
        )

    def test_missing_model_dir_fails_the_listener_path(self):
        self.start_relay()
        self.model.rmdir()
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn("FAIL listener model dir", out)
        self.assertIn("FAIL transcribe 1: the listener's model dir is unknown", out)

    def test_wrong_words_fail_that_phrase_only(self):
        self.start_relay()
        os.environ["FAKE_TEXTS"] = (
            "Iris, what time is it?|Set a time for 10|Turn off the desk lamp."
        )
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn("FAIL transcribe 2:", out)
        self.assertIn("PASS transcribe 3:", out)

    def test_empty_transcript_fails(self):
        self.start_relay()
        os.environ["FAKE_TEXTS"] = ""
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn("FAIL transcribe 1:", out)

    def test_tts_and_ffmpeg_failures_fail_the_phrases(self):
        self.start_relay()
        self.tts.refuse = True
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn("iris-tts refused the request", out)
        self.tts.refuse = False
        os.environ["FFMPEG_FAIL"] = "1"
        self.addCleanup(os.environ.pop, "FFMPEG_FAIL", None)
        code, out, _ = self.run_main("--quiet")
        self.assertIn("ffmpeg failed", out)

    def test_relay_that_never_answers_fails(self):
        self.start_relay("silent")
        with mock.patch.object(dc, "RELAY_TIMEOUT_S", 0.3):
            code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn(
            "FAIL relay local intent: the relay did not log the test session", out
        )
        self.assertIn("FAIL relay heard session", out)
        # the unconsumed files are removed again
        self.assertEqual(self.spool_left(), [])

    def test_relay_that_speaks_on_a_test_fails(self):
        self.start_relay("spoke")
        code, out, _ = self.run_main("--quiet")
        self.assertEqual(code, 1)
        self.assertIn(
            "FAIL relay local intent: a test run acted: local time (54 ms)", out
        )

    def test_quiet_posts_nothing_and_a_failed_post_fails_the_run(self):
        self.start_relay()
        self.assertEqual(self.run_main("--quiet")[0], 0)
        self.assertEqual(self.matrix(), "")
        os.environ["MATRIX_EXIT"] = "3"
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("matrix post failed: iris-matrix-send exited 3", err)

    def test_a_post_the_gateway_queued_is_not_a_failure_and_is_not_called_posted(self):
        self.start_relay()
        os.environ["MATRIX_QUEUED"] = "1"
        self.addCleanup(os.environ.pop, "MATRIX_QUEUED", None)
        code, _out, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("matrix post queued: the gateway will send it", err)
        self.assertNotIn("matrix post failed", err)
        self.assertIn("deploy check: pass", self.matrix())

    def test_dry_run_changes_nothing(self):
        code, out, _ = self.run_main("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would: post the summary line to Matrix", out)
        self.assertIn("would: read the listener's .mic-state in the spool: warn", out)
        self.assertIn("would: read `wpctl get-volume` of the listener's source", out)
        self.assertEqual(self.matrix(), "")
        self.assertEqual(self.spool_left(), [])
        self.assertEqual(list((self.t / "rt").glob("*.wav")), [])


if __name__ == "__main__":
    unittest.main()
