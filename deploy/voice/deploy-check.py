#!/usr/bin/env python3
"""End-to-end check of the live voice loop, for after any deploy. Safe to run at any time:
it restarts nothing, plays nothing, never touches the lamp or the player and reads no
secret. It reports each check as PASS, WARN, FAIL or SKIP and, unless --quiet, posts one line to
Matrix with iris-matrix-send. Exit status 0 when nothing failed, 1 otherwise, 2 for a usage
error.

Checks (see docs/voice/deploy-check.md):

1. units: every unit in REQUIRED_UNITS is active, and so is each unit in OPTIONAL_UNITS that
   is installed (one that is not installed is reported as "not installed" and skipped, unless
   `--units` names it); the listener logged READY and `HOTWORDS on`
   since its last start; the model directory in the running listener process exists; the
   test-session-guard Hermes plugin, when installed, is enabled in config.yaml (a test
   session starts a real Hermes run, and the plugin is what stops that run from acting; an
   installed plugin that is not enabled yet is a WARN, so a first deploy is not rolled back).
2. listener: three phrases rendered by the running iris-tts (synthetic speech, never a
   recording of anyone) go through `iris-listen --transcribe <that model dir>` with the
   listener unit's hotword settings; each transcript must hold the expected words.
3. relay: a `"test": true` session "what time is it" (origin wake) must match a local intent
   and a `heard` test session must be set aside, each logged by the relay as a test and
   neither spoken nor posted. `--with-model` adds a session that goes to Hermes, which costs
   a real model call, so it is skipped otherwise.
4. microphone: the listener's `.mic-state` in the spool says `silent`, or the source it
   records from is muted (`wpctl get-volume` prints `[MUTED]`; the `--target` of the
   listener's `pw-record`, else the default source; no `wpctl`: that signal is skipped),
   is a WARN, not a failure: a mute may be deliberate, so the run still exits 0. It says how
   long the microphone has been silent and the one-line fix. Nothing ever unmutes it.
5. speaker: the sink replies play on (IRIS_SINK from this environment, `~/.config/iris/env` or the
   relay unit, else the default sink; a node name is resolved to its wpctl id) is muted or under
   5 %; the card's playback switch is off or its playback volume is at a minimum that is silence
   (read through libasound, the relay's reader iris_speaker.py; a card whose dB range is unknown,
   bogus or starts at mute, not one whose minimum is a real audible level); or the card reports a
   bogus dB range (a span under 1 dB, the EMEET OfficeCore M0 Plus does) and `wpctl inspect` of
   its device was read without `api.alsa.soft-mixer = "true"`, so any sink volume under 100 %
   would silence it (reported as "at risk", not as silent, while the hardware is up). Each is a
   WARN, not a failure, with the one-line fix; a property that could not be read warns of
   nothing; a speaker that cannot be read at all is SKIP. Nothing is ever changed and no sound is
   played.
6. matrix: one line, `deploy check: pass (N checks)` or
   `deploy check: fail (N checks) | fail: <names>`, with ` | warn: <names>` when a check
   warned, through iris-matrix-send.

usage: iris-deploy-check [--quiet] [--dry-run] [--with-model] [--units a,b,c]
Standard library only; ffmpeg turns the synthetic speech into 16 kHz PCM.
"""

import argparse
import datetime
import importlib.util
import json
import os
import pathlib
import re
import selectors
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass

REQUIRED_UNITS = (
    "iris-listen.service",
    "iris-voice-relay.service",
    "iris-tts.service",
    "iris-lamp.service",
    "hermes-gateway.service",
)
# Units of features a box may not have: skipped when not installed, unless the caller names them.
OPTIONAL_UNITS = (
    "iris-presence.timer",
    "iris-dashboard.service",
)
DEFAULT_UNITS = REQUIRED_UNITS + OPTIONAL_UNITS
NOT_INSTALLED = "not installed"
LISTENER_UNIT = "iris-listen.service"
RELAY_UNIT = "iris-voice-relay.service"
# (text for iris-tts, words the transcript must hold). Synthetic speech only.
PHRASES = (
    ("Iris, what time is it?", ("iris", "time")),
    ("Set a timer for ten minutes.", ("timer", "minutes")),
    ("Turn off the desk lamp.", ("desk", "lamp")),
)
LOCAL_TEXT = "what time is it"
HEARD_TEXT = "the weather is lovely this afternoon"
MODEL_TEXT = "reply with the single word ok"
READY_TIMEOUT_S = 120
REPLY_TIMEOUT_S = 60
RELAY_TIMEOUT_S = 15
MODEL_TIMEOUT_S = 120
# the relay prefixes each log line with HH:MM:SS
STAMP = re.compile(r"^\d\d:\d\d:\d\d ")
# log lines that prove the relay ran something or spoke: none may follow a test session
SPOKE = re.compile(
    r"^(local \S+ \(\d+ ms\)|latency:|announce|error:|run run_|session \(|fast: route)"
)


def tool(name, default):
    """A command that tests may replace through the environment."""
    return os.environ.get(name, default)


def home():
    return pathlib.Path.home()


@dataclass
class Result:
    name: str
    status: str  # "pass", "warn" (reported, does not fail the run), "fail" or "skip"
    detail: str = ""


def sh(cmd, timeout=20, stdin=None):
    """(exit status, stdout) of cmd, which gets `stdin` as its input; 127 and the exception
    name when it cannot run."""
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, type(e).__name__
    return p.returncode, p.stdout


# ---- units -----------------------------------------------------------------------------


def parse_show(text):
    """The `key=value` lines of `systemctl show` as a dict."""
    props = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key] = value
    return props


def judge_unit(props):
    """(ok, detail) for one unit's `systemctl show` properties."""
    if props.get("LoadState") == "not-found":
        return False, NOT_INSTALLED
    state = props.get("ActiveState", "unknown")
    return state == "active", f"{state}/{props.get('SubState', '?')}"


def check_units(units, optional=()):
    """One Result per unit; a unit in `optional` that is not installed is skipped."""
    out = []
    for unit in units:
        rc, text = sh(
            [tool("DEPLOY_CHECK_SYSTEMCTL", "systemctl"), "--user", "show", unit]
            + ["-p", "LoadState", "-p", "ActiveState", "-p", "SubState"]
        )
        ok, detail = judge_unit(parse_show(text)) if rc == 0 else (False, f"exit {rc}")
        status = "pass" if ok else "fail"
        if detail == NOT_INSTALLED and unit in optional:
            status = "skip"
        out.append(Result(f"unit {unit}", status, detail))
    return out


def judge_ready_log(text):
    """(ok, detail) for the READY and HOTWORDS lines a listener logged since its start."""
    lines = text.splitlines()
    if not any(line.startswith("READY ") for line in lines):
        return False, "no READY line since the last start"
    if any(line.startswith("HOTWORDS off") for line in lines):
        return False, "hotword boosting is off"
    if not any(line.startswith("HOTWORDS on ") for line in lines):
        return False, "no HOTWORDS on line since the last start"
    return True, "READY and HOTWORDS on logged since the last start"


def check_listener_log():
    name = "listener READY and HOTWORDS on"
    rc, text = sh(
        [tool("DEPLOY_CHECK_SYSTEMCTL", "systemctl"), "--user", "show", LISTENER_UNIT]
        + ["-p", "InvocationID", "--value"]
    )
    invocation = text.strip()
    if rc != 0 or not invocation:
        return Result(name, "fail", "the listener has no invocation id")
    rc, text = sh(
        [tool("DEPLOY_CHECK_JOURNALCTL", "journalctl"), "--user", "--no-pager"]
        + [f"_SYSTEMD_INVOCATION_ID={invocation}", "-o", "cat"]
        + ["-g", "^(READY|HOTWORDS)"],
        timeout=30,
    )
    ok, detail = judge_ready_log(text)
    return Result(name, "pass" if ok else "fail", detail)


def find_listener(procs):
    """The listener's model directory from (argv, cgroup text) pairs of running processes:
    the iris-listen of the listener unit, started as `iris-listen <kws> <keywords> <model>`
    (the `--transcribe` children and the phone's transcriber have other arguments)."""
    for argv, cgroup in procs:
        named = argv and os.path.basename(argv[0]) == "iris-listen"
        if named and len(argv) == 4 and LISTENER_UNIT in cgroup:
            return argv[3]
    return None


def read_proc(entry):
    """(argv, cgroup text) of one /proc entry, or None when it cannot be read."""
    try:
        argv = (entry / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
        return argv, (entry / "cgroup").read_text()
    except (OSError, UnicodeDecodeError):
        return None


def read_procs():
    root = pathlib.Path(tool("DEPLOY_CHECK_PROC", "/proc"))
    found = (read_proc(e) for e in root.iterdir() if e.name.isdigit())
    return [p for p in found if p is not None]


def hermes_home():
    return pathlib.Path(os.environ.get("HERMES_HOME") or home() / ".hermes")


def enabled_plugins(config_text):
    """The names under `plugins:` / `enabled:` in a Hermes config.yaml, a block list in
    either indent style (items under the key, or level with it, which is what PyYAML
    writes) or an inline `[a, b]` list. The file is read as lines, since this script is
    standard library only."""
    names, in_plugins, key_width = [], False, None
    for raw in config_text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        width = len(line) - len(line.lstrip())
        text = line.strip()
        if width == 0:
            in_plugins, key_width = text == "plugins:", None
        elif not in_plugins:
            continue
        elif key_width is None:
            if text.startswith("enabled:"):
                inline = text[len("enabled:") :].strip()
                if inline.startswith("["):
                    names += [x.strip(" '\"") for x in inline.strip("[]").split(",")]
                elif not inline:
                    key_width = width
        elif text.startswith("- ") and width >= key_width:
            names.append(text[2:].strip(" '\""))
        elif width <= key_width:  # a sibling key ends the list
            key_width = None
    return [n for n in names if n]


def check_test_session_guard():
    """The plugin that keeps a relay test session from changing anything is installed and
    enabled. Not installed (a box without the Hermes plugins) is a skip. Installed but not
    enabled is a warning, not a failure: the plugin is copied by install.sh and enabled by
    hand afterwards, so the first deploy after it lands has to pass."""
    name = "test-session-guard plugin"
    plugin = "test-session-guard"
    if not (hermes_home() / "plugins" / plugin / "plugin.yaml").is_file():
        return Result(
            name, "skip", "not installed (install.sh hermes-plugins copies it)"
        )
    try:
        text = (hermes_home() / "config.yaml").read_text()
    except OSError as e:
        return Result(name, "fail", f"cannot read config.yaml: {type(e).__name__}")
    if plugin not in enabled_plugins(text):
        return Result(
            name,
            "warn",
            f"installed but not enabled: hermes plugins enable {plugin}, "
            "then systemctl --user reload hermes-gateway; a test session could act "
            "until then",
        )
    return Result(name, "pass", "installed and enabled")


def check_model_dir():
    """(Result, model dir or None): the directory in the running listener's arguments."""
    name = "listener model dir"
    model = find_listener(read_procs())
    if model is None:
        return Result(name, "fail", "no running iris-listen process in its unit"), None
    if not pathlib.Path(model).is_dir():
        return Result(name, "fail", f"{model} does not exist"), None
    return Result(name, "pass", model), model


# ---- listener path ---------------------------------------------------------------------


def unit_environment(unit):
    """The unit's Environment= settings as a dict (systemd quotes a value that has spaces)."""
    rc, text = sh(
        [tool("DEPLOY_CHECK_SYSTEMCTL", "systemctl"), "--user", "show", unit]
        + ["-p", "Environment", "--value"]
    )
    env = {}
    if rc != 0:
        return env
    for item in shlex.split(text.strip()):
        key, sep, value = item.partition("=")
        if sep:
            env[key] = value
    return env


def transcriber_env(unit_env):
    """The environment of the `--transcribe` child: ours, plus the hotword settings of the
    listener unit (HOTWORDS_* and BPE_VOCAB), so it boosts the same words."""
    env = dict(os.environ)
    for key, value in unit_env.items():
        if key.startswith("HOTWORDS") or key == "BPE_VOCAB":
            env[key] = value
    return env


def words(text):
    return re.findall(r"[a-z0-9']+", text.lower())


def missing_words(text, expected):
    """The expected words that the transcript does not hold."""
    have = set(words(text))
    return [w for w in expected if w not in have]


def judge_transcript(text, expected):
    """(ok, detail) for one transcript."""
    if not text.strip():
        return False, "empty transcript"
    lost = missing_words(text, expected)
    if lost:
        return False, f"missing {', '.join(lost)} in: {text.strip()}"
    return True, text.strip()


def read_reply(conn):
    """One newline-terminated reply from the socket (less when the server closes first)."""
    reply = b""
    while not reply.endswith(b"\n"):
        chunk = conn.recv(4096)
        if not chunk:
            break
        reply += chunk
    return reply


def tts_roundtrip(sock_path, request):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(REPLY_TIMEOUT_S)
        conn.connect(sock_path)  # nosafe: SAFE401
        conn.sendall(request)
        return read_reply(conn)


def synthesize(text, out, sock_path):
    """Render text to the WAV `out` through the running iris-tts; None on success, else why."""
    request = json.dumps({"text": text, "out": str(out)}).encode() + b"\n"
    try:
        answer = json.loads(tts_roundtrip(sock_path, request))
    except (OSError, ValueError) as e:
        return f"iris-tts: {type(e).__name__}"
    if not answer.get("ok"):
        return "iris-tts refused the request"
    return None


def to_pcm(wav):
    """The WAV as s16le mono 16 kHz bytes (what --transcribe takes), or None."""
    try:
        p = subprocess.run(
            [tool("DEPLOY_CHECK_FFMPEG", "ffmpeg"), "-nostdin", "-loglevel", "error"]
            + ["-i", str(wav), "-ar", "16000", "-ac", "1", "-f", "s16le", "-"],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 and p.stdout else None


class TranscribeError(Exception):
    """The `--transcribe` child failed; the message is safe to show."""


class Transcriber:
    """One `iris-listen --transcribe <dir>` child: it prints `READY <hotwords>`, then per
    request a byte-count line and that many PCM bytes go in and one `TEXT <words>` line
    comes out."""

    def __init__(self, cmd, env):
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                bufsize=0,
            )
        except OSError as e:
            raise TranscribeError(f"cannot start {cmd[0]}: {type(e).__name__}") from e
        self.buf = b""

    def fill(self, deadline, timeout):
        """The next bytes the child wrote, waiting until the deadline."""
        left = deadline - time.monotonic()
        with selectors.DefaultSelector() as sel:
            sel.register(self.proc.stdout, selectors.EVENT_READ)
            if left <= 0 or not sel.select(left):
                raise TranscribeError(f"no answer within {timeout} s")
        chunk = os.read(self.proc.stdout.fileno(), 65536)
        if not chunk:
            raise TranscribeError("the transcriber exited")
        return chunk

    def read_line(self, timeout):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            self.buf += self.fill(deadline, timeout)
        line, _, self.buf = self.buf.partition(b"\n")
        return line.decode(errors="replace")

    def write(self, data, timeout):
        """Write all of data to the child's stdin within timeout seconds."""

        failed = []

        def push():
            view = memoryview(data)
            try:
                while view:
                    view = view[os.write(self.proc.stdin.fileno(), view) :]
            except OSError as e:
                failed.append(type(e).__name__)

        writer = threading.Thread(target=push, daemon=True)
        writer.start()
        writer.join(timeout)
        if writer.is_alive():
            raise TranscribeError(f"the audio was not taken within {timeout} s")
        if failed:
            raise TranscribeError(f"the transcriber stopped reading: {failed[0]}")

    def ready(self):
        line = self.read_line(READY_TIMEOUT_S)
        if not line.startswith("READY"):
            raise TranscribeError("no READY line")
        return line

    def transcribe(self, pcm):
        self.write(f"{len(pcm)}\n".encode() + pcm, REPLY_TIMEOUT_S)
        line = self.read_line(REPLY_TIMEOUT_S)
        if line == "TEXT":
            return ""
        if not line.startswith("TEXT "):
            raise TranscribeError("bad reply")
        return line[5:].strip()

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()
        finally:
            self.proc.stdout.close()


def render_phrases(workdir):
    """[(text, expected words, pcm or None, why)] for the PHRASES, through iris-tts."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    sock = os.path.join(runtime, "iris-tts.sock")
    out = []
    for n, (text, expected) in enumerate(PHRASES):
        wav = pathlib.Path(workdir) / f"phrase{n}.wav"
        why = synthesize(text, wav, sock)
        pcm = None if why else to_pcm(wav)
        out.append((text, expected, pcm, why or (None if pcm else "ffmpeg failed")))
    return out


def check_transcripts(model, unit_env):
    """One Result per phrase (and one for the hotword READY) through --transcribe."""
    names = [f"transcribe {n + 1}" for n in range(len(PHRASES))]
    with tempfile.TemporaryDirectory(prefix="iris-deploy-check-") as work:
        rendered = render_phrases(work)
    if model is None:
        return [Result(n, "fail", "the listener's model dir is unknown") for n in names]
    results = []
    cmd = [
        "nice",
        "-n",
        "10",
        tool("DEPLOY_CHECK_LISTEN", str(home() / ".local/bin/iris-listen")),
        "--transcribe",
        model,
    ]
    try:
        child = Transcriber(cmd, transcriber_env(unit_env))
        ready = child.ready()
    except TranscribeError as e:
        return [Result(n, "fail", str(e)) for n in names]
    try:
        hot = "HOTWORDS on" in ready
        results.append(
            Result(
                "transcriber hotwords",
                "pass" if hot else "fail",
                "READY with HOTWORDS on" if hot else f"READY without hotwords: {ready}",
            )
        )
        for name, (text, expected, pcm, why) in zip(names, rendered):
            results.append(one_transcript(child, name, text, expected, pcm, why))
    finally:
        child.close()
    return results


def one_transcript(child, name, text, expected, pcm, why):
    if why:
        return Result(name, "fail", f"{text!r}: {why}")
    try:
        ok, detail = judge_transcript(child.transcribe(pcm), expected)
    except TranscribeError as e:
        return Result(name, "fail", f"{text!r}: {e}")
    return Result(name, "pass" if ok else "fail", f"{text!r} -> {detail}")


# ---- microphone ------------------------------------------------------------------------


def mute_hint(target="@DEFAULT_AUDIO_SOURCE@"):
    """The one-line fix, for a person to run: this check never does."""
    return f"muted? press the EMEET button or run: wpctl set-mute {target} 0"


def listener_source(procs):
    """The source the listener records from: the `--target` of the `pw-record` in the listener
    unit's cgroup (the unit passes `--target "$SRC"` when SRC is set), else None for the default
    source."""
    for argv, cgroup in procs:
        recording = argv and os.path.basename(argv[0]) == "pw-record"
        if recording and LISTENER_UNIT in cgroup and "--target" in argv[:-1]:
            return argv[argv.index("--target") + 1]
    return None


def span(seconds):
    """`3 min`, `2 h 5 min` or `1 d 4 h` for a number of seconds."""
    mins = max(int(seconds) // 60, 0)
    if mins < 60:
        return f"{mins} min"
    hours, mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours} h {mins} min"
    return f"{hours // 24} d {hours % 24} h"


def judge_mic_state(text, target="@DEFAULT_AUDIO_SOURCE@", now=None):
    """(status, detail) from the text of `.mic-state`; "skip" when there is none (None), and
    for a file that is not the listener's json, which is treated like an absent one; "warn"
    for `silent`."""
    if text is None:
        return (
            "skip",
            "no .mic-state (a listener older than the file, or not yet started)",
        )
    try:
        state = json.loads(text)
        kind, since = state["state"], state["since"]
        if kind not in ("silent", "ok") or isinstance(since, bool):
            raise ValueError(kind)
        utc = datetime.timezone.utc
        when = datetime.datetime.fromtimestamp(float(since), utc).astimezone()
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        return "skip", ".mic-state is not readable"
    if kind == "ok":
        return "pass", "the listener hears sound"
    now = datetime.datetime.now(utc) if now is None else now
    silent_for = span((now - when).total_seconds())
    return "warn", (
        f"microphone silent for {silent_for} (since {when:%Y-%m-%d %H:%M}); "
        + mute_hint(target)
    )


def judge_source_mute(rc, text, target="@DEFAULT_AUDIO_SOURCE@"):
    """(status, detail) from `wpctl get-volume <source>`; "skip" when wpctl is missing or cannot
    answer, "warn" when the source is muted."""
    if rc == 127:
        return "skip", "wpctl is not available"
    if rc != 0:
        return "skip", f"wpctl exited {rc}"
    if "[MUTED]" in text:
        return "warn", f"the audio source is muted; {mute_hint(target)}"
    return "pass", "the audio source is not muted"


def source_target():
    """(wpctl target, why not) for the source the listener records from: its configured source
    (`SRC`, seen as the `--target` of its `pw-record`) resolved to a wpctl id, else the default
    source."""
    default = "@DEFAULT_AUDIO_SOURCE@"
    name = listener_source(read_procs())
    if name is None:
        return default, None
    wpctl = tool("DEPLOY_CHECK_WPCTL", "wpctl")
    rc, out = sh([wpctl, "status", "-n"])
    reader = load_speaker_module()  # source_id lives there, once, for both checks
    found = reader.source_id(out, name) if rc == 0 and reader else None
    if found is None:
        return None, f"the listener's source {name} is not in wpctl status"
    return found, None


def check_microphone():
    """Warn when either the listener's own state or PipeWire says the microphone is muted. The
    run does not fail for it: a mute may be deliberate. Only reads; nothing here ever unmutes."""
    name = "microphone"
    try:
        text = (data_dir() / "voice-spool" / ".mic-state").read_text()
    except FileNotFoundError:
        text = None
    except (OSError, ValueError):
        text = ""
    target, why = source_target()
    if target is None:
        mute = ("skip", why)
        target = "@DEFAULT_AUDIO_SOURCE@"
    else:
        rc, out = sh([tool("DEPLOY_CHECK_WPCTL", "wpctl"), "get-volume", target])
        mute = judge_source_mute(rc, out, target)
    parts = [judge_mic_state(text, target), mute]
    for status in ("warn", "pass"):
        found = [d for st, d in parts if st == status]
        if found:
            return Result(name, status, "; ".join(found))
    return Result(name, "skip", "; ".join(d for _, d in parts))


# ---- speaker ---------------------------------------------------------------------------


SPEAKER_MODULE = []  # the loaded iris_speaker module, once


def load_speaker_module():
    """iris_speaker.py (the relay's reader of the card's hardware volume), from beside this
    file once installed, else from the relay's folder of a checkout. Loaded once. None when it
    is in neither place."""
    if SPEAKER_MODULE:
        return SPEAKER_MODULE[0]
    here = pathlib.Path(__file__).resolve().parent
    for folder in (here, here.parent.parent / "services" / "iris-voice-relay"):
        path = folder / "iris_speaker.py"
        if path.is_file():
            found = importlib.util.spec_from_file_location("iris_speaker", path)
            module = importlib.util.module_from_spec(found)
            found.loader.exec_module(module)
            SPEAKER_MODULE.append(module)
            return module
    return None


def judge_speaker(diagnosis, describe):
    """(status, detail) from the reader's `Diagnosis`: "pass" for ok, "warn" for silent now or
    at risk (the detail names what is wrong and the one-line fix), "skip" when nothing could
    be read. `describe` turns the [(what, fix)] list into text."""
    if diagnosis.state == "ok":
        read = (
            "the card's volume and switch are up"
            if diagnosis.hardware
            else "the card's own volume could not be read"
        )
        return "pass", f"the speaker is audible: the sink is not muted, {read}"
    if diagnosis.state == "silent":
        return "warn", "speaker silent: " + describe(diagnosis.problems)
    if diagnosis.state == "risk":
        return "warn", "speaker at risk: " + describe(diagnosis.problems)
    return (
        "skip",
        "the speaker could not be read (no wpctl, or no ALSA card behind the sink)",
    )


def env_file_value(key):
    """The value of `key` in ~/.config/iris/env (the file the units load), else ""."""
    try:
        lines = (home() / ".config/iris/env").read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        name, sep, value = line.strip().partition("=")
        if sep and name == key:
            return value.strip().strip("'\"")
    return ""


def check_speaker():
    """Warn when the speaker cannot be heard whatever the relay thinks, or would not be heard
    at a lower volume. Only reads."""
    reader = load_speaker_module()
    if reader is None:
        return Result(
            "speaker", "skip", "iris_speaker.py is not beside iris-deploy-check"
        )
    sink = (
        os.environ.get("IRIS_SINK")
        or env_file_value("IRIS_SINK")
        or unit_environment(RELAY_UNIT).get("IRIS_SINK", "")
    )
    found = reader.diagnose(sink, timeout=5, wpctl=tool("DEPLOY_CHECK_WPCTL", "wpctl"))
    return Result("speaker", *judge_speaker(found, reader.describe_problems))


# ---- relay path ------------------------------------------------------------------------


def data_dir():
    return pathlib.Path(os.environ.get("IRIS_DATA_DIR", home() / ".local/share/iris"))


def write_test_session(spool, text, origin):
    """Spool one `"test": true` session the way the listener does (temporary file, then a
    rename); returns the final path."""
    ms = int(time.time() * 1000)
    while (spool / f"{ms}.json").exists():
        ms += 1
    tmp = spool / f".{ms}.json.tmp"
    tmp.write_text(json.dumps({"text": text, "origin": origin, "test": True}))
    final = spool / f"{ms}.json"
    tmp.rename(final)
    return final


def log_lines(text):
    return [STAMP.sub("", line) for line in text.splitlines()]


def judge_local_test(text):
    """(ok, detail): the relay matched a local intent for a test session and ran nothing."""
    lines = log_lines(text)
    if "test session" not in lines:
        return False, "the relay did not log the test session"
    matches = [re.match(r"test: local (\S+) would run", x) for x in lines]
    found = next((m for m in matches if m), None)
    if found is None:
        return False, "no `test: local <intent> would run` line"
    spoke = [x for x in lines if SPOKE.match(x)]
    if spoke:
        return False, f"a test run acted: {spoke[0]}"
    return True, f"matched local intent {found.group(1)}, not run, nothing spoken"


def judge_heard_test(text):
    """(ok, detail): a heard test session was set aside with no run and no speech."""
    lines = log_lines(text)
    if "test session" not in lines:
        return False, "the relay did not log the test session"
    if "test: heard session would be dropped" not in lines:
        return False, "no `test: heard session would be dropped` line"
    spoke = [x for x in lines if SPOKE.match(x)]
    if spoke:
        return False, f"a test run acted: {spoke[0]}"
    return True, "set aside as a test, no run, nothing spoken"


def judge_model_test(text):
    """(ok, detail): a test session that went to Hermes ended in a silent `test reply:`."""
    lines = log_lines(text)
    if "test session" not in lines:
        return False, "the relay did not log the test session"
    if not any(x.startswith("test reply:") for x in lines):
        return False, "no `test reply:` line"
    spoke = [x for x in lines if x.startswith(("latency:", "announce", "error:"))]
    if spoke:
        return False, f"a test run acted: {spoke[0]}"
    return True, "model run logged as a test reply, nothing spoken"


def relay_log_since(start):
    rc, text = sh(
        [tool("DEPLOY_CHECK_JOURNALCTL", "journalctl"), "--user", "--no-pager"]
        + ["-u", RELAY_UNIT, "--since", f"@{int(start)}", "-o", "cat"],
        timeout=30,
    )
    return text if rc == 0 else ""


def run_relay_case(name, text, origin, wait_for, judge, timeout):
    """Spool one test session, wait for the relay's `wait_for` line, judge the journal since
    the write. The session files are removed again, whichever way the case ends."""
    spool = data_dir() / "voice-spool"
    start = time.time() - 1
    try:
        session = write_test_session(spool, text, origin)
    except OSError as e:
        return Result(name, "fail", f"cannot write to {spool}: {type(e).__name__}")
    try:
        deadline = time.monotonic() + timeout
        log = relay_log_since(start)
        while wait_for not in log and time.monotonic() < deadline:
            time.sleep(0.5)
            log = relay_log_since(start)
    finally:
        session.unlink(missing_ok=True)
        (data_dir() / "voice-notes" / session.name).unlink(missing_ok=True)
    ok, detail = judge(log)
    return Result(name, "pass" if ok else "fail", detail)


def check_relay(with_model):
    out = [
        run_relay_case(
            "relay local intent",
            LOCAL_TEXT,
            "wake",
            "test: local",
            judge_local_test,
            RELAY_TIMEOUT_S,
        ),
        run_relay_case(
            "relay heard session",
            HEARD_TEXT,
            "heard",
            "test: heard",
            judge_heard_test,
            RELAY_TIMEOUT_S,
        ),
    ]
    if with_model:
        out.append(
            run_relay_case(
                "relay model run",
                MODEL_TEXT,
                "wake",
                "test reply:",
                judge_model_test,
                MODEL_TIMEOUT_S,
            )
        )
    else:
        out.append(
            Result(
                "relay model run",
                "skip",
                "costs a real Hermes call; --with-model runs it",
            )
        )
    return out


# ---- report ----------------------------------------------------------------------------


def summary_line(results):
    """The one line posted to Matrix (and printed last)."""
    counted = [r for r in results if r.status != "skip"]
    failed = [r.name for r in counted if r.status == "fail"]
    warned = [r.name for r in counted if r.status == "warn"]
    skipped = len(results) - len(counted)
    extra = f", {len(warned)} warned" if warned else ""
    extra += f", {skipped} skipped" if skipped else ""
    line = (
        f"deploy check: {'fail' if failed else 'pass'} ({len(counted)} checks{extra})"
    )
    if failed:
        line += f" | fail: {', '.join(failed)}"
    if warned:
        line += f" | warn: {', '.join(warned)}"
    return line


QUEUED_NOTE = "matrix post queued: the gateway will send it when the homeserver is back"


def post_matrix(line):
    """None when posted, QUEUED_NOTE when the gateway queued it for a retry (the homeserver
    is unreachable: accepted, not yet posted, not a failure), else why not."""
    send = tool("IRIS_MATRIX_SEND", str(home() / ".local/bin/iris-matrix-send"))
    try:
        p = subprocess.run(
            [send],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            input=line,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"iris-matrix-send exited 127 ({type(e).__name__})"
    if p.returncode != 0:
        return f"iris-matrix-send exited {p.returncode}"
    return QUEUED_NOTE if p.stderr.startswith("queued:") else None


def plan(units, with_model, quiet, optional=()):
    """What a real run would do, one line each (for --dry-run)."""
    steps = [
        f"check unit is active ({'if installed' if u in optional else 'required'}): {u}"
        for u in units
    ]
    steps.append(
        "read $HERMES_HOME/config.yaml: the test-session-guard plugin must be enabled "
        "when installed"
    )
    steps += [
        f"read the {LISTENER_UNIT} journal since its last start for READY and HOTWORDS on",
        "find the model dir in the running iris-listen process and check it exists",
        f"render {len(PHRASES)} phrases with the running iris-tts (files in a temporary dir)",
        "run them through `iris-listen --transcribe <model dir>` with the unit's hotwords",
        "read the listener's .mic-state in the spool: warn when it says silent (never unmutes)",
        "read `wpctl get-volume` of the listener's source (the default one without SRC): warn when it is [MUTED]",
        "read the speaker: warn when the sink is muted or under 5 %, the card's playback switch is off or its volume at a silent minimum, or (as a risk) a bogus-dB card has no soft-mixer rule (changes nothing, plays nothing)",
        f'spool a test session "{LOCAL_TEXT}" (origin wake) and read the relay journal',
        f'spool a test session "{HEARD_TEXT}" (origin heard) and read the relay journal',
    ]
    if with_model:
        steps.append(f'spool a test session "{MODEL_TEXT}": one real Hermes call')
    else:
        steps.append("skip the test session that would cost a real Hermes call")
    if quiet:
        steps.append("post nothing to Matrix (--quiet)")
    else:
        steps.append("post the summary line to Matrix with iris-matrix-send")
    return steps


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog="iris-deploy-check",
        description="End-to-end check of the live voice loop after a deploy.",
    )
    p.add_argument("--quiet", action="store_true", help="do not post to Matrix")
    p.add_argument(
        "--dry-run", action="store_true", help="print the plan and do nothing"
    )
    p.add_argument(
        "--with-model",
        action="store_true",
        help="also send one test session through Hermes (a real model call)",
    )
    p.add_argument(
        "--units",
        default=None,
        help="comma-separated units to require, each of them installed (default: "
        + ",".join(REQUIRED_UNITS)
        + "; and, when installed, "
        + ",".join(OPTIONAL_UNITS)
        + ")",
    )
    args = p.parse_args(argv)
    named = args.units is not None
    args.unit_list = [
        u if "." in u else f"{u}.service"
        for u in (args.units if named else ",".join(DEFAULT_UNITS)).split(",")
        if u
    ]
    args.optional_units = () if named else OPTIONAL_UNITS
    return args


def run_checks(args):
    results = check_units(args.unit_list, args.optional_units)
    results.append(check_test_session_guard())
    results.append(check_listener_log())
    model_result, model = check_model_dir()
    results.append(model_result)
    results += check_transcripts(model, unit_environment(LISTENER_UNIT))
    results.append(check_microphone())
    results.append(check_speaker())
    results += check_relay(args.with_model)
    return results


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.dry_run:
        for step in plan(
            args.unit_list, args.with_model, args.quiet, args.optional_units
        ):
            print(f"would: {step}")
        return 0
    results = run_checks(args)
    for r in results:
        print(f"{r.status.upper()} {r.name}: {r.detail}")
    line = summary_line(results)
    print(line)
    code = 1 if any(r.status == "fail" for r in results) else 0
    if not args.quiet:
        why = post_matrix(line)
        if why == QUEUED_NOTE:
            print(why, file=sys.stderr)
        elif why:
            print(f"matrix post failed: {why}", file=sys.stderr)
            code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
