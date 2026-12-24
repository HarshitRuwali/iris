#!/usr/bin/env python3
"""iris-phone: the voice relay's endpoint for the iPhone and Apple Watch app, and the
`iris-phone` command that manages the devices allowed to use it.

Two roles, one file:

  The endpoint. The relay loads this module with load_sibling("iris_phone.py") and calls
  start(relay, module) once it is up. The endpoint is a small HTTP server on 127.0.0.1
  (default port 8651, reached through `tailscale serve`; it can bind nothing else) with
  two routes, both needing
  "Authorization: Bearer <device token>":
    GET  /v1/ping   {"ok": true, "device": "<name>"}
    POST /v1/ask    a 16 kHz mono s16 WAV (Content-Type audio/wav), or JSON {"text": ...,
                    "audio": true, "press": false}; the answer is JSON: transcript, reply,
                    spoken, path (local, fast, hermes or none), asks_yes_no (a "Yes or no?"
                    question waits for an answer), audio (a base64 WAV of Iris's voice, or
                    null) and ms. "?audio=0" on a WAV request turns the audio off.
                    "?press=1" on a WAV request (or "press": true in JSON) says a person
                    started the recording or typed the text: only then is a yes or no taken
                    as the answer to a "Yes or no?" question; without it a yes is told that
                    it needs a press, and starts nothing.
  The path is the relay's own brain, run synchronously for one request: local intents, the
  fast tier, then Hermes (PhoneBrain), reusing the relay's functions, the shared
  conversation history and the Matrix room posts, but returning the reply over HTTP
  instead of playing it on the desk speaker. Speech to text is Parakeet in one
  `iris-listen --transcribe` child (Transcriber), which is unloaded while no recording comes.
  Recordings are never written to disk, and neither the transcript nor the reply is ever
  logged.

  The command. `iris-phone add NAME` makes a device token and prints it once (only its
  SHA-256 is kept), `iris-phone list` shows the device names, `iris-phone revoke NAME`
  removes one at once, with no restart (the endpoint rereads the file when it changes).
  This part needs only the standard library, never the relay.

Settings (environment, read when the relay starts):
  IRIS_PHONE_PORT      default 8651; 0 or empty turns the endpoint off
  IRIS_PHONE_TOKENS    default ~/.config/iris/phone-tokens
  IRIS_PHONE_RUN_S     seconds a request waits for Hermes, default 120
  IRIS_PHONE_IDLE_S    seconds without a recording after which the transcriber is unloaded,
                       default 600; 0 keeps it loaded
  IRIS_LISTEN_BIN      default ~/.local/bin/iris-listen
  IRIS_PHONE_PARAKEET  the Parakeet directory; default: the one the desk listener runs
  HOTWORDS_FILE, BPE_VOCAB, HOTWORDS_SCORE  the transcriber's; default: the listener's
  IRIS_LISTEN_UNIT     the listener unit file to read those defaults from; default: the
                       installed ~/.config/systemd/user/iris-listen.service
The recogniser's defaults are read from the listener's own unit, so the phone hears what the
desk hears.

The setup, the HTTP API and the security notes are in docs/voice/phone.md.

Usage: iris-phone [--tokens PATH] add NAME | list | revoke NAME
"""

import argparse
import base64
import contextlib
import hashlib
import hmac
import http.client
import http.server
import io
import json
import os
import pathlib
import queue
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import wave
from types import SimpleNamespace
from typing import NamedTuple

HOME = pathlib.Path.home()
DEFAULT_PORT = "8651"
BIND = "127.0.0.1"  # the only address the endpoint listens on: no setting widens it
PCM_MAX = 60 * 16000 * 2  # a minute of 16 kHz s16 mono, the transcriber's limit
TRIM_MAX = 16000 * 2  # a WAV up to this much (a second) over PCM_MAX is cut to PCM_MAX
# A WAV of a full minute plus its header: Apple's AVAudioRecorder writes 4096 bytes of
# header (with an FLLR padding chunk), and the app may add a little more.
BODY_MAX = PCM_MAX + 65536
PHONE_MAX_INFLIGHT = 3  # /v1/ask requests handled at once; the next gets 503 "busy"
BODY_READ_S = 60  # the whole upload of one request must arrive in this long
HEAD_READ_S = 10  # ... and its request line and headers in this long
CONNECTIONS_MAX = (
    32  # open at once; a further one is closed, so the desk keeps its files
)
LINGER_MAX = 4 * 1024 * 1024  # an early answer reads at most this much of the body left
LINGER_S = 5  # ... and for at most this long, so the client can read the answer
TEXT_MAX = 2000  # characters of a JSON ask
PHONE_RUN_S = 120  # the phone waits this long for Hermes, then says it is still working
PHONE_IDLE_S = 600  # the transcriber is unloaded after this long without a recording
LATE_WAIT_S = 1800  # a run that outlived PHONE_RUN_S is followed this long for the room
POLLS = 60  # status polls after a run's event stream ended: a minute, as the desk waits
POLL_S = 1.0
STILL_WORKING = "Still working on it; the answer will go to the voice notes room."
HERMES_DOWN = "Sorry, something went wrong reaching Hermes."
# The answers to a yes and a no that came without a press while a question waits (yes_no).
NEEDS_PRESS = "A yes needs a press: press to talk, then say it again."
NOT_DONE = "Okay, I won't do it."
RETRY_S = 60  # recogniser settings that did not load are tried again after this long
# What a Hermes API call can raise: a refused or timed-out connection, an unreadable body,
# a broken HTTP exchange (RemoteDisconnected, IncompleteRead, BadStatusLine ...).
API_ERRORS = (OSError, ValueError, http.client.HTTPException)
API_START_ERRORS = (*API_ERRORS, KeyError, TypeError)  # ... and a reply with no run id
WAV_TYPES = ("audio/wav", "audio/x-wav", "audio/wave", "application/octet-stream")
NAME_OK = re.compile(r"[A-Za-z0-9_.-]{1,32}")
HASH_OK = re.compile(r"[0-9a-f]{64}")
UNPRINTABLE = re.compile(
    r"[^\x20-\x7e]"
)  # what an unauthenticated client may not put in the journal
LOG_LINE_MAX = 300


def default_log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---- settings ---------------------------------------------------------------------------


def port_setting():
    """The port to serve on: env IRIS_PHONE_PORT, default 8651. None when it is 0 or empty
    (the endpoint is off); ValueError when it is no port number."""
    raw = os.environ.get("IRIS_PHONE_PORT", DEFAULT_PORT).strip()
    if raw in ("", "0"):
        return None
    port = int(raw)
    if not 0 < port < 65536:
        raise ValueError(f"{raw} is not a port")
    return port


def run_setting():
    """The seconds a request waits for Hermes: env IRIS_PHONE_RUN_S, default PHONE_RUN_S, also
    when it is no number above zero."""
    try:
        seconds = float(os.environ.get("IRIS_PHONE_RUN_S", ""))
    except ValueError:
        return PHONE_RUN_S
    return seconds if 0 < seconds < float("inf") else PHONE_RUN_S


def idle_setting():
    """The seconds without a recording after which the transcriber is unloaded: env
    IRIS_PHONE_IDLE_S, default PHONE_IDLE_S, also when it is no number from zero up. 0 keeps
    it loaded."""
    try:
        seconds = float(os.environ.get("IRIS_PHONE_IDLE_S", ""))
    except ValueError:
        return PHONE_IDLE_S
    return seconds if 0 <= seconds < float("inf") else PHONE_IDLE_S


def tokens_setting():
    """The device token file: env IRIS_PHONE_TOKENS, default ~/.config/iris/phone-tokens."""
    return pathlib.Path(
        os.environ.get("IRIS_PHONE_TOKENS") or HOME / ".config/iris/phone-tokens"
    )


# ---- the recogniser: the desk listener's own settings ---------------------------------------

UNIT_NAME = "iris-listen.service"
LISTEN_ENV_KEYS = ("HOTWORDS_FILE", "BPE_VOCAB", "HOTWORDS_SCORE")
# One `Environment=NAME=value` per line, the value optionally in double quotes: how the unit is
# written. (systemd also takes several assignments on one line; the unit does not use that.)
ENV_LINE = re.compile(r'Environment\s*=\s*"?([A-Za-z_][A-Za-z0-9_]*)=(.*?)"?')
# The third argument of the iris-listen command in ExecStart is the Parakeet directory.
LISTEN_ARGS = re.compile(
    r"""iris-listen\s+("[^"]*"|[^\s"']+)\s+("[^"]*"|[^\s"']+)\s+("[^"]*"|[^\s"']+)"""
)
SPECIFIER = re.compile(r"%([h%])")
VARIABLE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")


def listen_bin():
    """The iris-listen binary: env IRIS_LISTEN_BIN, default ~/.local/bin/iris-listen."""
    return os.environ.get("IRIS_LISTEN_BIN") or str(HOME / ".local/bin/iris-listen")


def expand(value, variables):
    """`value` with the systemd specifiers %h (the home directory) and %% resolved, and
    $NAME or ${NAME} replaced from `variables` (an unknown name stays as written)."""
    value = SPECIFIER.sub(lambda mo: str(HOME) if mo.group(1) == "h" else "%", value)
    return VARIABLE.sub(lambda mo: variables.get(mo.group(1), mo.group(0)), value)


def unit_environment(text):
    """The Environment= assignments of unit `text` (a later one wins), %h resolved. Comment
    lines and every other line are skipped."""
    env = {}
    for line in text.splitlines():
        found = ENV_LINE.fullmatch(line.strip())
        if found:
            env[found.group(1)] = expand(found.group(2), {})
    return env


def parse_unit(text):
    """(model directory, settings) the listener unit `text` runs with: the Parakeet
    directory named by the iris-listen command of its last ExecStart= line that has one (None
    when there is none), and the LISTEN_ENV_KEYS it sets. Never raises on odd text."""
    env = unit_environment(text)
    model = None
    for line in text.splitlines():
        line = line.strip()
        found = LISTEN_ARGS.search(line) if line.startswith("ExecStart=") else None
        if found:
            model = expand(found.group(3).strip('"'), env)
    return model, {k: env[k] for k in LISTEN_ENV_KEYS if k in env}


def unit_candidates():
    """Where the listener's unit is looked for: the file IRIS_LISTEN_UNIT names (to run from a
    checkout against the repository's copy of the unit), then the installed one. This file
    never looks inside the repository itself: an installed copy has no checkout beside it."""
    paths = [HOME / ".config/systemd/user" / UNIT_NAME]
    override = os.environ.get("IRIS_LISTEN_UNIT")
    return [pathlib.Path(override), *paths] if override else paths


def read_text(path):
    """The text of a file, "" when it cannot be read."""
    try:
        return pathlib.Path(path).read_text()
    except (OSError, ValueError):
        return ""


def read_unit(paths):
    """The text of the first readable, non-empty unit among `paths`, followed by the text
    of its drop-ins (`<unit>.d/*.conf`, in name order, which is how systemctl edit overrides
    it); "" when none can be read."""
    for path in paths:
        text = read_text(path)
        if text:
            return "\n".join([text, *read_dropins(pathlib.Path(path))])
    return ""


def read_dropins(unit):
    """The texts of the `<unit>.d/*.conf` files, in name order (an unreadable one is empty)."""
    return [
        read_text(conf)
        for conf in sorted(unit.with_name(unit.name + ".d").glob("*.conf"))
    ]


def recogniser_settings(paths=None):
    """(Parakeet directory, settings) for the transcriber: what the desk listener runs
    (read_unit over `paths`, default unit_candidates()), with IRIS_PHONE_PARAKEET naming
    another directory when set. The directory is None when neither says. The settings are
    only what the unit sets; transcriber_env() lets the process's own environment win."""
    model, settings = parse_unit(
        read_unit(unit_candidates() if paths is None else paths)
    )
    return os.environ.get("IRIS_PHONE_PARAKEET") or model, settings


def transcriber_env(settings):
    """The environment of the transcriber child: the listener's `settings`, over which the
    relay's own environment wins (so HOTWORDS_FILE, BPE_VOCAB or HOTWORDS_SCORE set in the
    relay's environment is used)."""
    env = dict(settings)
    env.update(os.environ)
    return env


def transcriber_cmd(model_dir):
    """The command that starts one warm transcriber, None without a model directory. It runs
    at nice 10, below iris-listen and iris-tts (their units use Nice=5), so the desk voice
    loop wins the CPU."""
    if not model_dir:
        return None
    return ["nice", "-n", "10", listen_bin(), "--transcribe", model_dir]


# ---- device tokens -------------------------------------------------------------------------


class TokenError(ValueError):
    """A token change that was refused (a bad or duplicate name, an unknown device)."""


# A process-lifetime lock for the token cache: nothing to release.
_store_lock = threading.Lock()  # nosafe: SAFE401
_cache = {}  # path -> ((mtime_ns, size), entries): check_token rereads on a change


def hash_token(token):
    """The SHA-256 hex digest that is stored in place of a token."""
    return hashlib.sha256(token.encode()).hexdigest()


def parse_entries(text):
    """(hash, name) of every well-formed line of a token file; other lines are skipped."""
    entries = []
    for line in text.splitlines():
        parts = line.split()
        if (
            len(parts) == 2
            and HASH_OK.fullmatch(parts[0])
            and NAME_OK.fullmatch(parts[1])
        ):
            entries.append((parts[0], parts[1]))
    return entries


def read_entries(path):
    """The (hash, name) entries of the token file; none when it is missing or unreadable."""
    try:
        return parse_entries(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return []


def write_entries(path, entries):
    """Write the token file atomically (a temporary file in the same directory, then a
    rename), mode 0600. A missing directory is created with mode 0700; an existing one
    keeps the mode it has."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".phone-tokens-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("".join(f"{h} {n}\n" for h, n in entries))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def add_token(path, name):
    """Make a token for device `name`, store its hash and return it. TokenError when the
    name is not 1 to 32 letters, digits, dots, dashes or underscores, or is taken."""
    if not NAME_OK.fullmatch(name):
        raise TokenError(
            "a name is 1 to 32 of letters, digits, dot, dash and underscore"
        )
    with _store_lock:
        entries = read_entries(path)
        if any(n == name for _, n in entries):
            raise TokenError(f"{name} already has a token")
        token = secrets.token_urlsafe(32)
        write_entries(path, [*entries, (hash_token(token), name)])
    return token


def revoke_token(path, name):
    """Remove device `name`; True when it was there, False when it was not."""
    with _store_lock:
        entries = read_entries(path)
        kept = [(h, n) for h, n in entries if n != name]
        if len(kept) == len(entries):
            return False
        write_entries(path, kept)
    return True


def list_tokens(path):
    """The device names in the token file, in the order they were added."""
    return [n for _, n in read_entries(path)]


def cached_entries(path):
    """The token file's entries, reread only when its mtime or size changed."""
    key = str(path)
    try:
        st = os.stat(path)
    except OSError:
        return []
    stamp = (st.st_mtime_ns, st.st_size)
    with _store_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]
    entries = read_entries(path)
    with _store_lock:
        _cache[key] = (stamp, entries)
    return entries


def check_token(path, presented):
    """The device name that owns the token `presented`, or None. Every entry is compared
    (hmac.compare_digest on the hashes), so the time taken does not say which one matched."""
    if not presented:
        return None
    digest = hash_token(presented)
    found = None
    for stored, name in cached_entries(path):
        if hmac.compare_digest(stored, digest):
            found = name
    return found


# ---- the iris-phone command ---------------------------------------------------------------


def build_parser():
    """The command line: --tokens PATH, then add NAME, list or revoke NAME."""
    parser = argparse.ArgumentParser(
        prog="iris-phone",
        description="Manage the devices that may use the voice relay's phone endpoint.",
    )
    parser.add_argument("--tokens", help="the token file (default: IRIS_PHONE_TOKENS)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "add", help="make a token for a device and print it once"
    ).add_argument("name")
    sub.add_parser("list", help="list the device names")
    sub.add_parser("revoke", help="remove a device at once").add_argument("name")
    return parser


def cmd_add(path, args):
    try:
        token = add_token(path, args.name)
    except TokenError as e:
        print(f"iris-phone: {e}", file=sys.stderr)
        return 1
    print(token)
    print(
        "iris-phone: only its hash is kept, so this is the one time you see it; "
        "the app needs it.",
        file=sys.stderr,
    )
    return 0


def cmd_revoke(path, args):
    if revoke_token(path, args.name):
        print(f"revoked {args.name}")
        return 0
    print(f"iris-phone: no device named {args.name}", file=sys.stderr)
    return 1


def cmd_list(path, args):
    del args
    for name in list_tokens(path):
        print(name)
    return 0


def main(argv=None):
    """Run the command; returns the exit status: 0 done, 1 refused (a duplicate name, an
    unknown device), 2 usage."""
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:  # argparse: --help is 0, a usage error is 2
        return e.code if isinstance(e.code, int) else 2
    path = pathlib.Path(args.tokens) if args.tokens else tokens_setting()
    handler = {"add": cmd_add, "list": cmd_list, "revoke": cmd_revoke}[args.command]
    return handler(path, args)


# ---- audio in --------------------------------------------------------------------------------


def check_pcm(pcm):
    """ValueError unless `pcm` is 2 to PCM_MAX bytes and of even length."""
    if not pcm:
        raise ValueError("no audio")
    if len(pcm) % 2:
        raise ValueError("audio is not whole 16-bit samples")
    if len(pcm) > PCM_MAX:
        raise ValueError("audio is longer than 60 seconds")


def wav_pcm(w):
    """The frames of the open wave file `w`, ValueError unless it is 16 kHz mono 16-bit."""
    fmt = (w.getnchannels(), w.getsampwidth(), w.getframerate())
    if fmt != (1, 2, 16000):
        raise ValueError(
            f"need 16 kHz mono 16-bit, got {fmt[2]} Hz, {fmt[0]} channel(s), "
            f"{8 * fmt[1]}-bit"
        )
    return w.readframes(w.getnframes())


def pcm_from_wav(data):
    """The PCM of a WAV that is 16 kHz, mono, 16-bit, held in memory (never on disk). Up to
    a second over a minute is cut to PCM_MAX (the recorder stops a moment late); more is
    refused. ValueError with a short reason for anything else."""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            pcm = wav_pcm(w)
    except (wave.Error, EOFError, struct.error) as e:
        raise ValueError("not a PCM WAV file") from e
    if PCM_MAX < len(pcm) <= PCM_MAX + TRIM_MAX:
        pcm = pcm[
            :PCM_MAX
        ]  # a "minute" recorded a little long: the first minute is heard
    check_pcm(pcm)
    return pcm


# ---- speech to text ------------------------------------------------------------------------


class TranscribeError(Exception):
    """The transcriber died, hung or answered nonsense; the next request starts a new one."""


class Transcriber:
    """One `iris-listen --transcribe <parakeet-dir>` child. Protocol: it prints
    "READY <hotwords>" once loaded; then per request a line with the byte count and exactly
    that many PCM bytes go in, and one line "TEXT <words>" comes out. Requests run one at a
    time. A child that dies, hangs or breaks the protocol is killed and the request fails
    with TranscribeError; the next request starts a new child. `settings`, when set, returns
    the (command, environment) wanted now: it is asked before every request, and when they are
    others than those of a child that works, a second child is loaded beside it and takes its
    place once it is ready (replace). The child holds a whole speech model, so it is ended
    once nothing was asked of it for `idle_s` seconds (0, unless it is set: never), and the
    next request starts it again. Its stderr is ours, so its messages land in the relay's
    journal. `popen` can be replaced in tests."""

    def __init__(
        self,
        cmd,
        env,
        popen=subprocess.Popen,
        ready_s=120,
        reply_s=60,
        log=default_log,
        write_s=30,
    ):
        self.settings = None
        self.proven = False  # a child with `cmd` and `env` has been ready
        self.loading = False  # replace() runs
        self.failed = (None, 0.0)  # the last settings it could not start, and when
        self.cmd, self.env, self.popen = cmd, env, popen
        self.ready_s, self.reply_s, self.log = ready_s, reply_s, log
        self.write_s = (
            write_s  # the longest the audio may take to go into the child's pipe
        )
        self.idle_s = 0
        self.used = 0.0  # time.monotonic() when the child was last ready or answered
        self.child = None
        self.lines = None
        # Process-lifetime lock owned by this object: nothing to release.
        self.lock = threading.Lock()  # nosafe: SAFE401

    def start(self):
        """Start the child if there is none (or it died) and wait for READY."""
        with self.lock:
            self.guarded(self.ensure)

    def loaded(self):
        """Whether there is a child, ready or still loading. Takes no lock: a request that is
        being answered holds it."""
        child = self.child
        return child is not None and child.poll() is None

    def watch(self):
        """The child has just become ready (caller holds the lock): end it when it is idle."""
        self.used = time.monotonic()
        if self.idle_s:
            threading.Thread(
                target=self.unload_idle, args=(self.child,), daemon=True
            ).start()

    def unload_idle(self, child):
        """Thread body: wait until `child` has had nothing to do for idle_s seconds and end
        it. Another child in its place has a thread of its own."""
        while self.child is child:
            left = self.used + self.idle_s - time.monotonic()
            time.sleep(min(max(0.0, left), 3600))  # sleep() refuses a very long time
            with self.lock:
                idle = time.monotonic() - self.used >= self.idle_s
                if self.child is child and idle:
                    self.kill()
                    self.log("phone: transcriber unloaded, no recording for a while")

    def guarded(self, action, *args):
        """Run `action`; any failure kills the child and becomes a TranscribeError."""
        try:
            return action(*args)
        except TranscribeError:
            self.kill()
            raise
        except (OSError, ValueError) as e:
            self.kill()
            raise TranscribeError(type(e).__name__) from e

    def transcribe(self, pcm):
        """The words in `pcm` (s16le mono 16 kHz), "" for none. ValueError for audio the
        protocol refuses, checked before anything is written; TranscribeError when the
        child fails."""
        check_pcm(pcm)
        with self.lock:
            return self.guarded(self.exchange, pcm)

    def exchange(self, pcm):
        self.ensure()
        self.write_bounded(f"{len(pcm)}\n".encode() + pcm)
        line = self.read_line(self.reply_s)
        self.used = time.monotonic()
        if line == "TEXT":
            return ""
        if not line.startswith("TEXT "):
            raise TranscribeError("bad reply")
        return line[5:].strip()

    def write_bounded(self, data):
        """Write `data` to the child's stdin within write_s seconds: a child that stopped
        reading would otherwise block this thread, and the lock, for good. The write runs
        in a helper thread; past the deadline TranscribeError (the caller then kills the
        child, which ends the helper's write with a broken pipe)."""
        stdin, failure = self.child.stdin, []

        def put():
            try:
                stdin.write(data)
                stdin.flush()
            except (OSError, ValueError) as e:  # a broken pipe: the child is gone
                failure.append(e)

        writer = threading.Thread(target=put, daemon=True)
        writer.start()
        writer.join(self.write_s)
        if writer.is_alive():
            raise TranscribeError("write timed out")
        if failure:
            raise TranscribeError(type(failure[0]).__name__) from failure[0]

    def refresh(self):
        """Take up the settings wanted now (caller holds the lock): at once while no child
        was ready yet, else in a thread, so that no request waits for them and settings that
        do not work cost nothing. No command at all (a unit that is just being replaced)
        changes nothing."""
        wanted = self.settings()
        if not wanted[0] or wanted == (self.cmd, self.env):
            return
        if not self.proven:
            self.cmd, self.env = wanted
            return
        failed, at = self.failed
        if self.loading or (wanted == failed and time.monotonic() - at < RETRY_S):
            return
        self.log("phone: the listener's recogniser settings changed")
        self.loading = True
        threading.Thread(target=self.replace, args=(wanted,), daemon=True).start()

    def replace(self, wanted):
        """Thread body: load a child with the settings `wanted` and let it take the place of
        the one that works once it is ready. One that does not get there changes nothing."""
        other = Transcriber(*wanted, self.popen, self.ready_s, log=self.log)
        why = None
        try:
            other.start()
        except TranscribeError as e:
            why = e
        with self.lock:
            self.loading = False
            if why is None:
                self.kill()
                self.cmd, self.env = wanted
                self.child, self.lines = other.child, other.lines
                self.watch()
            else:
                self.failed = (wanted, time.monotonic())
        if why is not None:
            self.log(
                f"phone: the changed recogniser did not start, the old one stays: {why}"
            )

    def ensure(self):
        if self.settings is not None:
            self.refresh()
        if self.child is not None and self.child.poll() is None:
            return
        if not self.cmd:
            raise TranscribeError("no recogniser configured")
        self.kill()
        self.child = self.popen(
            self.cmd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        self.lines = queue.Queue()
        threading.Thread(
            target=self.pump, args=(self.child.stdout, self.lines), daemon=True
        ).start()
        if not self.read_line(self.ready_s).startswith("READY"):
            raise TranscribeError("no READY line")
        self.proven = True
        self.watch()
        self.log("phone: transcriber ready")

    @staticmethod
    def pump(stream, lines):
        """Thread body: the child's output lines into a queue, None when it ends."""
        try:
            for raw in iter(stream.readline, b""):
                lines.put(raw.decode("utf-8", "replace").rstrip("\r\n"))
        except (OSError, ValueError):
            pass  # the pipe was closed under us: the child is being killed
        lines.put(None)

    def read_line(self, timeout):
        """The next line of the child's output; TranscribeError if it ends or is silent
        for `timeout` seconds."""
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty as e:
            raise TranscribeError("timed out") from e
        if line is None:
            raise TranscribeError("child exited")
        return line

    def kill(self):
        """Kill the child, if any; the next request starts a new one."""
        child, self.child, self.lines = self.child, None, None
        if child is None:
            return
        child.kill()  # first: closing stdout while the pump thread is reading it would block
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.log("phone: transcriber did not exit after a kill")
        for stream in (child.stdin, child.stdout):
            try:
                stream.close()
            except (OSError, ValueError):
                pass  # already closed or broken: the child is dead anyway

    def close(self):
        with self.lock:
            self.kill()


# ---- the brain ---------------------------------------------------------------------------------

PHONE_HEAD = (
    "Voice request from the owner on his phone or watch, held to talk; the reply is read "
    "aloud, so answer in one to three short plain sentences: no markdown, lists, code, "
    "URLs or emoji. Every request is meant for you: act on it. "
)
INSTRUCTIONS_CUT = "act only on the part meant for her."
SELF_WAKE = (
    "Iris; Friday is another name he calls you, and a reply must never start with the "
    "word Friday (your own voice could wake you). "
)
PHONE_SELF = "Iris; Friday is another name he calls you. "


def phone_template(desk):
    """The desk instructions `desk` turned into the phone's: the opening up to "act only
    on the part meant for her." is replaced by PHONE_HEAD (so no [IGNORE] rule and no TV
    text), and the self-wake clause goes. The routine-versus-critical rule, the background
    helper rule and the music rule stay as they are."""
    tail = desk[desk.index(INSTRUCTIONS_CUT) + len(INSTRUCTIONS_CUT) :].lstrip()
    return PHONE_HEAD + tail.replace(SELF_WAKE, PHONE_SELF)


def phone_instructions(m):
    """The Hermes instructions for a phone request, built from the relay's INSTRUCTIONS
    (module `m`) with the device placeholders filled in the way m.instructions() does."""
    text = phone_template(m.INSTRUCTIONS)
    text = text.replace("{device}", m.spotify_device())
    return text.replace("{device_id}", m.spotify_device_arg())


class Reply(NamedTuple):
    """An answer and where it came from: "local", "fast" or "hermes". `work` says it holds
    work content (see PhoneBrain.with_room); `session` is the Hermes session of a reply that
    came from a run."""

    text: str
    path: str
    work: bool = False
    session: str = ""


DECLINED = object()  # a local command's handler declined: the request is Hermes's


class Handoff(NamedTuple):
    """The fast tier passed the request on: what Hermes is asked, and the lookup model
    (None for the default)."""

    ask: str
    model: object


def without_questions(m, history):
    """The conversation `history` (a user and an assistant message per exchange) without the
    exchanges that ended in a "Yes or no?" question: what a request gets that may not answer
    one, so no model can take its words as the consent."""
    pairs = zip(history[::2], history[1::2], strict=True)
    kept = [p for p in pairs if not m.QUESTION_TAIL.search(p[1]["content"])]
    return [message for pair in kept for message in pair]


class PhoneRun:
    """One Hermes run followed for the phone: the event stream until it ends (an approval
    request is denied: the phone cannot approve), then the run's status until it settles
    (`failed` says whether it ended failed). `sleep` and `poll_s` can be replaced in
    tests."""

    def __init__(self, m, rid, sleep=time.sleep, poll_s=POLL_S):
        self.m, self.rid, self.sleep, self.poll_s = m, rid, sleep, poll_s
        self.events = queue.Queue()
        self.asked = ""  # what the approval that was denied was for
        self.ended = False
        self.failed = False  # the run's status settled as failed

    def start(self):
        threading.Thread(
            target=self.m.read_events, args=(self.rid, self.events), daemon=True
        ).start()

    def finish(self, deadline):
        """The run's final output, or None when `deadline` (monotonic) passes first."""
        if not self.wait(deadline):
            return None
        return self.output(deadline)

    def wait(self, deadline):
        """True once the event stream has ended; False at `deadline`."""
        while not self.ended:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            ev = self.next_event(min(1.0, left))
            if ev is not None:
                self.handle(ev)
        return True

    def next_event(self, timeout):
        """The next event of the stream, None if none comes within `timeout` seconds."""
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None

    def handle(self, ev):
        name = ev.get("event", "")
        if name == "approval.request":
            self.deny(ev)
        elif name in self.m.END_EVENTS:
            self.ended = True

    def deny(self, ev):
        """Deny the approval the run asked for, and remember what it was."""
        self.asked = ev.get("description") or ev.get("command") or "a protected action"
        try:
            self.m.api("POST", f"/v1/runs/{self.rid}/approval", {"choice": "deny"})
        except API_ERRORS as e:
            self.m.log(f"phone: approval deny failed: {type(e).__name__}")

    def output(self, deadline):
        """Poll the run until its status leaves BUSY_STATES (the stream can end a moment
        before it settles); its output, None past `deadline`, LOST_REPLY after POLLS tries."""
        for _ in range(POLLS):
            if time.monotonic() > deadline:
                return None
            try:
                st = self.m.api("GET", f"/v1/runs/{self.rid}")
            except API_ERRORS:
                st = None
            if st is not None and st.get("status") not in self.m.BUSY_STATES:
                return self.settled(st)
            self.sleep(self.poll_s)
        return self.m.LOST_REPLY

    def settled(self, st):
        text = (st.get("output") or "").strip()
        if st.get("status") == "failed":
            self.failed = True
            return text or HERMES_DOWN
        return text or f"The run ended as {st.get('status')}."


class PhoneBrain:
    """The relay's brain for one phone request, synchronously: `ask(device, text)`. Order:
    nothing heard, a yes or no to a question of Iris's, a local intent, the fast tier,
    Hermes. `m` is the relay module (its functions and constants), `relay` the Relay. Phone
    runs are never put in `relay.runs`, so desk replies never wait behind them. Neither the
    transcript nor the reply is logged."""

    def __init__(self, relay, m, transcriber, sleep=time.sleep):
        self.relay, self.m, self.transcriber, self.sleep = relay, m, transcriber, sleep
        self.pending = {}  # device -> {"session", "at"}: a "Yes or no?" waits for an answer
        self.poll_s = POLL_S
        self.run_s = run_setting()

    def ask(self, device, text, press=False):
        """The answer to what `device` said: {"transcript", "reply", "spoken", "path",
        "asks_yes_no"}. `press` is True when a person started the recording or typed the
        text, and only then can it answer a "Yes or no?" question. `asks_yes_no` is True
        while a question of this device's waits for that answer: the app never listens
        on its own after such a reply."""
        started = time.monotonic()
        text = (text or "").strip()
        if self.nothing_heard(text):
            result = Reply(self.m.NOT_CAUGHT, "none")
        else:
            result = self.with_room(self.route(device, text, press), text)
            self.remember(device, text, result)
        spoken = self.spoken_part(result.text)
        self.m.log(
            f"phone: {device} {result.path} in {len(text)} chars, out "
            f"{len(result.text)} chars, {(time.monotonic() - started) * 1000:.0f} ms"
        )
        return {
            "transcript": text,
            "reply": result.text,
            "spoken": spoken,
            "path": result.path,
            "asks_yes_no": device in self.pending,
        }

    def nothing_heard(self, text):
        """True for no words, or only filler ("uh", "okay")."""
        words = re.findall(r"[a-z']+", text.lower())
        return not words or all(w in self.m.FILLER for w in words)

    def spoken_part(self, reply):
        """The part of `reply` that is read out: a bare "Done." as it is, else the first
        MAX_SPOKEN_SENTENCES sentences of speech_text()."""
        m = self.m
        if m.DONE_REPLY.fullmatch(reply):
            return "Done."
        sentences = m.split_sentences(m.speech_text(reply))
        return " ".join(sentences[: m.MAX_SPOKEN_SENTENCES])

    def with_room(self, result, text):
        """`result`, marked as work with its header taken off, when the relay's own rule
        (Relay.work_decision: the "=> work" header, a work term in his words or the reply, the
        marker the work-mark plugin wrote for the run's session) says a fast or Hermes reply
        holds work content. A local reply never does, as at the desk. Without this the header
        would be read out and work content posted to the voice notes room."""
        if result.path not in ("fast", "hermes"):
            return result
        session = result.session or None
        if not self.relay.work_decision(None, session, result.text, text, consume=True):
            return result
        return result._replace(text=self.m.without_headers(result.text), work=True)

    def room(self, work):
        """The room a reply is posted to: the work room for work, else the voice notes room."""
        return self.m.WORK_ROOM if work else self.m.NOTES_ROOM

    def remember(self, device, text, result):
        """Keep the exchange in the conversation history (as a work exchange when it is one,
        so the fast tier never sees it) and post both sides to the reply's room."""
        with self.relay.lock:
            self.relay.add_exchange(text, result.text, work=result.work)
        room = self.room(result.work)
        self.relay.voice.post(f"You (phone, {device}): {text}", room=room)
        self.relay.voice.post(f"Iris: {result.text}", room=room)

    def route(self, device, text, press=False):
        found = self.yes_no(device, text, press) or self.local(text)
        # A yes or no that is no answer here (too late, or another device's question), and any
        # words without a press, are not shown the questions she asked.
        asked = press and self.m.spoken_answer(text) is None
        if (
            found is DECLINED
        ):  # as at the desk: a declined command goes to Hermes at once
            return self.hermes(device, text, None, asked=asked)
        if found:
            return found
        handoff = Handoff(text, None)
        if self.relay.fast.available():
            outcome = self.fast(text, asked)
            if isinstance(outcome, Reply):
                return outcome
            handoff = outcome or handoff
        return self.hermes(device, handoff.ask, handoff.model, asked=asked)

    # ---- a yes or no to a question of Iris's ----

    def yes_no(self, device, text, press=False):
        """The previous Hermes reply on this device ended "Yes or no?": a yes or no said
        soon enough goes into that same session, but only from a press (a recording the
        person started, or typed text). A recording the app started by itself, or a client
        that does not say, is never consent: a TV or another person saying "yes" must not
        confirm an action. It is answered here and starts no run: a yes is told that it needs
        a press, and the question stays open for one; a no cancels it. A plain command that
        reads like an answer ("cancel the timer") is one. Any other request clears the
        question."""
        m = self.m
        pend = self.pending.pop(device, None)
        answer = m.spoken_answer(text) if pend else None
        if answer is None or time.time() - pend["at"] > m.yesno_lapse_s():
            return None
        if press:
            return self.hermes(device, text, None, pend["session"])
        if m.iris_intents.match(text, "wake") is not None:
            return None
        if answer == "no":
            return Reply(NOT_DONE, "local")
        self.pending[device] = pend
        return Reply(NEEDS_PRESS, "local")

    # ---- local intents ----

    def local(self, text):
        """A plain command (time, timers, music) run by the relay's Local handlers: its
        Reply, None when `text` is no command, DECLINED when its handler declined."""
        intent = self.m.iris_intents.match(text, "wake")
        if intent is None:
            return None
        reply = self.run_local(intent)
        return DECLINED if reply is self.m.DECLINE else Reply(reply, "local")

    def run_local(self, intent):
        """The handler's reply: "Done." for silence, DECLINE as it is, the failure line
        when the handler raised."""
        m = self.m
        try:
            reply = getattr(self.relay.local, "do_" + intent.handler)(intent)
        except Exception as e:  # noqa: BLE001  # a failed command is answered, never fatal
            m.log(f"phone: local {intent.name} failed: {type(e).__name__}")
            return m.failure_reply(e)
        return "Done." if reply is None else reply

    # ---- the fast tier ----

    def fast(self, text, asked=False):
        """The fast tier's verdict on `text`: a Reply, a Handoff to Hermes (with the
        model's repair of the transcript), or None (Hermes with his words). A failure
        trips the tier's breaker, as it does at the desk. `asked`: see hermes()."""
        try:
            raw = self.fast_text(text, asked)
        except (OSError, ValueError, http.client.HTTPException) as e:
            self.relay.fast.trip(f"{type(e).__name__}: {e}")
            return None
        return self.decide(text, raw)

    def fast_text(self, text, asked=False):
        """The model's whole reply to `text`, collected from its stream."""
        m, fast = self.m, self.relay.fast
        deadline = time.monotonic() + m.FAST_TOTAL_S
        with self.relay.lock:
            history = self.relay.recent_history(fast=True)
        if not asked:
            history = without_questions(m, history)
        body = fast.body(SimpleNamespace(text=text), history, bridge=False)
        fast.last_request = time.time()
        with fast.post(m.fast_url(), body, m.FAST_FIRST_S) as resp:
            if resp.status != 200:
                raise OSError(f"HTTP {resp.status}")
            return "".join(m.deltas(resp, deadline))

    def decide(self, text, raw):
        """Read the model's reply as Answer does, once and whole: a route header line
        (=> answer, lookup, hermes, drop), else ESCALATE or a plain answer."""
        m = self.m
        head = raw.lstrip()
        if not head:
            return None
        if not head.lstrip(m.HEADER_FRILLS).startswith("=>"):
            return None if head.upper().startswith(m.ESCALATE) else self.answer(head)
        line, _, rest = head.partition("\n")
        route, request = m.parse_header(line)
        m.log(f"phone: fast route {route}")
        if route == "answer":
            return self.answer(f"{request}\n{rest}" if request else rest)
        return self.send_on(text, route, request)

    def answer(self, body):
        """A Reply for the fast tier's answer `body` (header lines removed, a leading stall
        dropped); None when nothing is left or it was only a stall."""
        m = self.m
        body = m.without_headers(body)
        if not body:
            return None
        rest = m.after_stall(body, True)
        if rest is True:
            return Reply(body, "fast")
        return Reply(m.without_headers(rest), "fast") if rest else None

    def send_on(self, text, route, request):
        """The header sent the request to Hermes. A drop or an unknown route keeps his
        words: push-to-talk is always meant for her. A lookup runs on the lookup model. A
        repaired request that is a local command (REPAIR_LOCAL) runs here instead."""
        m = self.m
        if route not in ("lookup", "hermes"):
            return None
        ask = m.repaired_text(text, request, "wake")
        if ask and route == "hermes":
            local = self.repaired_local(m.squash(request))
            if local:
                return local
        model = m.lookup_model() if route == "lookup" else ""
        return Handoff(ask or text, model or None)

    def repaired_local(self, repair):
        """A Reply when the repaired request is a REPAIR_LOCAL command whose handler took
        it, else None."""
        m = self.m
        intent = m.iris_intents.match(repair, "wake")
        if intent is None or intent.name not in m.REPAIR_LOCAL:
            return None
        m.log(f"phone: repair is a local command ({intent.name})")
        reply = self.run_local(intent)
        return None if reply is m.DECLINE else Reply(reply, "local")

    # ---- Hermes ----

    def built_run(self, ask, model, session, asked=False):
        """The /v1/runs body. A new request has a session of its own and the recent
        conversation; an answer to a question (`session`) goes back into the session that
        asked, which has that context already. A lookup names the lookup model and
        provider, as Relay.request_body does. Returns (body, ended): building it marks no
        background job as mentioned; `ended` holds the jobs its note names, and hermes() marks
        them once the run has really started."""
        m, relay = self.m, self.relay
        instructions = phone_instructions(m)
        # Under the lock, as at the desk: the note reaps dead jobs.
        with relay.lock:
            background, ended = relay.background_text()
            if not session:
                stamp, history = relay.new_stamp(), relay.recent_history()
        for note in (m.now_note(), background):
            if note:
                instructions += " " + note
        body = {"input": ask, "instructions": instructions}
        if session:
            body["session_id"] = session
        else:
            body["session_id"] = f"{m.SESSION}-phone-{stamp}"
            body["conversation_history"] = (
                history if asked else without_questions(m, history)
            )
        if model:
            body["model"] = model
            if m.lookup_provider():
                body["provider"] = m.lookup_provider()
        if m.voice_reasoning():
            body["model_options"] = {"reasoning": {"effort": m.voice_reasoning()}}
        return body, ended

    def hermes(self, device, ask, model, session=None, asked=False):
        """Run the request on Hermes and wait for its reply (at most run_s). A run still
        going then gets the "still working" line, and its reply goes to the room later. With
        `asked` the conversation it gets holds her "Yes or no?" questions (route)."""
        deadline = time.monotonic() + self.run_s
        try:
            built, ended = self.built_run(ask, model, session, asked)
            rid, body = self.post_run(built)
        except API_START_ERRORS as e:
            self.m.log(f"phone: Hermes run not started: {type(e).__name__}")
            return Reply(HERMES_DOWN, "hermes")
        with (
            self.relay.lock
        ):  # Hermes has the note now: each ended job is reported once
            self.m.mark_mentioned(ended)
        run = self.follow(rid)
        reply, run, body = self.settle(run, body, deadline)
        if reply is None:
            threading.Thread(
                target=self.late_reply, args=(run, body), daemon=True
            ).start()
            return Reply(STILL_WORKING, "hermes")
        reply = self.cleaned(run, reply)
        if self.m.QUESTION_TAIL.search(reply):
            self.pending[device] = {"session": body["session_id"], "at": time.time()}
        return Reply(reply, "hermes", session=body["session_id"])

    def follow(self, rid):
        """A PhoneRun for run `rid`, its event stream already being read."""
        run = PhoneRun(self.m, rid, self.sleep, self.poll_s)
        run.start()
        return run

    def post_run(self, body):
        """POST the /v1/runs body; returns (run id, the body that started it). As
        Relay.post_run does, a start that fails with a model override is tried once more
        without the override (and, for a new request, in a fresh session, since a timeout
        may have come after Hermes made the first run): a lookup is not lost because the
        cheap model is down. A failure with no override, or a second one, is raised."""
        try:
            return self.m.api("POST", "/v1/runs", body)["run_id"], body
        except API_START_ERRORS as e:
            if "model" not in body:
                raise
            self.m.log(
                f"phone: lookup start on {body['model']} failed "
                f"({type(e).__name__}), default model"
            )
        plain = self.default_model_body(body)
        return self.m.api("POST", "/v1/runs", plain)["run_id"], plain

    def default_model_body(self, body):
        """`body` without the model and provider override; a new request (one that carries
        the conversation) also gets a session id of its own."""
        plain = {k: v for k, v in body.items() if k not in ("model", "provider")}
        if "conversation_history" in plain:
            with self.relay.lock:
                stamp = self.relay.new_stamp()
            plain["session_id"] = f"{self.m.SESSION}-phone-{stamp}"
        return plain

    def settle(self, run, body, deadline):
        """(reply, run, body) once `run` ends or None for the reply at `deadline`. A run on
        a lookup model that ended failed is started once more on the default model, as
        Relay.retry_lookup does at the desk: nothing was said, so nothing is lost; if the
        second run cannot be started the first failure is the answer. The retried run
        carries no model, so it is never retried."""
        reply = run.finish(deadline)
        if reply is None or not run.failed or "model" not in body:
            return reply, run, body
        self.m.log(f"phone: lookup run on {body['model']} failed, default model")
        try:
            rid, plain = self.post_run(self.default_model_body(body))
        except API_START_ERRORS as e:
            self.m.log(f"phone: default model run not started: {type(e).__name__}")
            return reply, run, body
        run = self.follow(rid)
        return run.finish(deadline), run, plain

    def cleaned(self, run, reply):
        """The reply as the phone gets it: a denied approval says it was refused here, an
        [IGNORE] is the not-caught line."""
        if run.asked:
            return f"That was refused from the phone, so ask again at the desk: {run.asked}."
        return self.m.NOT_CAUGHT if self.m.is_ignore(reply) else reply

    def late_reply(self, run, body):
        """Thread body: wait for a run that outlived run_s and post its reply to the room."""
        try:
            reply, run, body = self.settle(run, body, time.monotonic() + LATE_WAIT_S)
            if reply is not None:
                self.post_late(run, body, reply)
        except Exception as e:  # noqa: BLE001  # a daemon thread: report and end
            self.m.log(f"phone: late reply failed: {type(e).__name__}")

    def post_late(self, run, body, reply):
        """Post the reply of a run that outlived run_s, to the room its content belongs in
        (the same rule as an answered request, with_room)."""
        late = self.with_room(
            Reply(self.cleaned(run, reply), "hermes", session=body["session_id"]),
            body["input"],
        )
        self.relay.voice.post(f"Iris: {late.text}", room=self.room(late.work))


# ---- speech out --------------------------------------------------------------------------------


def synthesize(m, text):
    """Iris's Kokoro voice saying `text`, as WAV bytes, or None when it could not be made.
    The resident synthesiser's socket first, else one spawn of the synthesiser, in a
    private temporary directory (under $XDG_RUNTIME_DIR when there is one) that is always
    removed."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    tmp = None
    try:
        tmp = tempfile.mkdtemp(
            prefix="iris-phone-", dir=base if base and os.path.isdir(base) else None
        )
        wav = os.path.join(tmp, "reply.wav")
        if not (m.tts_via_socket(text, wav) or m.tts_via_spawn(text, wav)):
            return None
        return pathlib.Path(wav).read_bytes()
    except (OSError, subprocess.SubprocessError) as e:
        m.log(f"phone: speech failed: {type(e).__name__}")
        return None
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


# ---- the HTTP server --------------------------------------------------------------------------


class BadAsk(ValueError):
    """A JSON ask that is not {"text": str, "audio": bool, "press": bool}."""


def json_ask(body):
    """(text, want_audio, press) of a JSON ask {"text": str, "audio": bool, "press": bool};
    ValueError if it is not one. `press` defaults to false."""
    try:
        obj = json.loads(body)
    except ValueError as e:
        raise BadAsk("body is not JSON") from e
    if not isinstance(obj, dict):
        raise BadAsk("body is not an object")
    text, audio = obj.get("text"), obj.get("audio", True)
    press = obj.get("press", False)
    if not isinstance(text, str) or not text.strip() or len(text) > TEXT_MAX:
        raise BadAsk(f"text is 1 to {TEXT_MAX} characters")
    if not isinstance(audio, bool):
        raise BadAsk("audio is true or false")
    if not isinstance(press, bool):
        raise BadAsk("press is true or false")
    return text, audio, press


class HeadReader(io.RawIOBase):
    """The bytes a client sends. The timeout of a socket bounds each read only, so until the
    head of the request is read (`end` is then taken away) none of them goes past `end`: a
    client that sends a byte now and then would keep its connection for good."""

    def __init__(self, sock, end):
        super().__init__()
        self.sock, self.end = sock, end

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.end is not None:
            left = self.end - time.monotonic()
            if left <= 0:
                raise TimeoutError("timed out")
            self.sock.settimeout(min(left, Handler.timeout))
        return self.sock.recv_into(buffer)


class Handler(http.server.BaseHTTPRequestHandler):
    """One request. Paths are accepted with or without a leading /iris (tailscale serve may
    or may not strip its mount point). Everything needs a device token."""

    timeout = 30  # a socket read or write that stalls this long ends the request
    server_version = (
        "iris"  # the Server header: no Python version for a stranger to read
    )
    sys_version = ""
    device = "-"
    clean_path = "-"

    @property
    def phone(self):
        return self.server.phone

    def setup(self):
        super().setup()
        self.rfile.close()
        self.head = HeadReader(self.connection, time.monotonic() + HEAD_READ_S)
        self.rfile = io.BufferedReader(self.head)

    def log_error(self, format, *args):
        """What the HTTP server says of a request it cannot read quotes the request line, which
        may be a token sent in the wrong place: log_request's line with the status is enough.
        The other thing it says is that a client was too slow."""
        if not format.startswith("code"):
            self.log_message("request timed out")

    def log_request(self, code="-", size="-"):
        known = self.command and hasattr(self, "do_" + self.command)
        self.log_message(
            "%s %s %s device %s",
            self.command if known else "-",
            self.clean_path,
            code,
            self.device,
        )

    def log_message(self, format, *args):
        """One journal line. The path and the request line come from the client, even an
        unauthenticated one, so anything but printable ASCII is replaced and the line is cut."""
        line = UNPRINTABLE.sub("?", "phone: http " + format % args)
        self.phone.log(line[:LOG_LINE_MAX])

    def refuse(self, status, obj, headers=()):
        """Answer before the body was read (or without wanting it) and end the connection.
        The rest of the body is read and dropped (up to LINGER_MAX bytes, LINGER_S seconds)
        after our side is shut down, so a client still uploading can read the answer
        instead of meeting a reset."""
        self.send_json(status, obj, headers)
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(1)
            self.drain(min(self.declared_length(), LINGER_MAX))
        except (OSError, ValueError):
            pass  # the client is gone or too slow: nothing more to do for it

    def drain(self, left):
        """Read and drop up to `left` bytes of the request body, for at most LINGER_S."""
        end = time.monotonic() + LINGER_S
        while left > 0 and time.monotonic() < end:
            chunk = self.rfile.read1(min(left, 65536))
            left = left - len(chunk) if chunk else 0

    def declared_length(self):
        """The Content-Length the request declares as a number, 0 when absent or odd."""
        raw = self.headers.get("Content-Length", "").strip()
        return int(raw) if raw.isascii() and raw.isdigit() and len(raw) < 12 else 0

    def send_json(self, status, obj, headers=()):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    # Every other method meets the same token check, so a stranger learns nothing from them.
    def do_PUT(self):
        self.dispatch("PUT")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def do_OPTIONS(self):
        self.dispatch("OPTIONS")

    def do_HEAD(self):
        self.dispatch("HEAD")

    def dispatch(self, method):
        self.head.end = None  # the head is read: what comes now has limits of its own
        self.connection.settimeout(self.timeout)
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path == "/iris" or path.startswith("/iris/"):
            path = path[len("/iris") :] or "/"
        self.clean_path = path
        name = self.bearer_device()
        if name is None:
            self.refuse(
                401, {"error": "unauthorized"}, [("WWW-Authenticate", "Bearer")]
            )
            return
        self.device = name
        route = {("GET", "/v1/ping"): self.ping, ("POST", "/v1/ask"): self.ask}.get(
            (method, path)
        )
        if route is None:
            self.refuse(404, {"error": "not found"})
            return
        route(urllib.parse.parse_qs(parts.query))

    def bearer_device(self):
        """The device whose token the request carries, or None."""
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return None
        return check_token(self.phone.tokens, token.strip())

    def ping(self, query):
        self.send_json(200, {"ok": True, "device": self.device})

    def read_body(self):
        """The request body, or None after answering 411 (no Content-Length, or one that
        is no plain number), 413 (too long) or 408 (not all there within BODY_READ_S)."""
        raw = (self.headers.get("Content-Length") or "").strip()
        if not (raw.isascii() and raw.isdigit() and len(raw) < 12):
            self.refuse(411, {"error": "Content-Length required"})
            return None
        length = int(raw)
        if length > BODY_MAX:
            self.refuse(413, {"error": "too large"})
            return None
        parts, end = [], time.monotonic() + BODY_READ_S
        while length > 0:
            try:
                chunk = (
                    self.rfile.read1(min(length, 65536))
                    if time.monotonic() < end
                    else b""
                )
            except OSError:  # includes the socket timeout: a stalled upload
                chunk = b""
            if not chunk:
                self.refuse(408, {"error": "request body incomplete"})
                return None
            parts.append(chunk)
            length -= len(chunk)
        return b"".join(parts)

    def ask(self, query):
        gate = self.phone.inflight
        if not gate.acquire(blocking=False):
            self.refuse(503, {"error": "busy"})
            return
        try:
            if self.headers.get_content_type() in WAV_TYPES:
                self.phone.load_ahead()
            body = self.read_body()
            if body is None:
                return
            try:
                self.answer(body, query)
            except Exception as e:  # noqa: BLE001  # a failed request is a 500, never a dead server
                self.phone.log(f"phone: ask failed: {type(e).__name__}")
                self.send_json(500, {"error": "internal"})
        finally:
            gate.release()

    def answer(self, body, query):
        """Turn the body into text (a WAV through the transcriber, or JSON), ask the brain
        and send the reply with Iris's voice."""
        started = time.monotonic()
        kind = self.headers.get_content_type()
        if kind == "application/json":
            parsed = self.parse_json(body)
            press = parsed is not None and parsed[2]
        elif kind in WAV_TYPES:
            parsed = self.transcribe(body, query.get("audio") != ["0"])
            press = query.get("press") == ["1"]
        else:
            self.send_json(415, {"error": "send audio/wav or application/json"})
            return
        if parsed is None:
            return
        text, want_audio = parsed[:2]
        result = self.phone.brain.ask(self.device, text, press)
        result["audio"] = self.speech(result["spoken"]) if want_audio else None
        result["ms"] = round((time.monotonic() - started) * 1000)
        self.send_json(200, result)

    def parse_json(self, body):
        try:
            return json_ask(body)
        except ValueError as e:
            self.send_json(400, {"error": str(e)})
            return None

    def transcribe(self, body, want_audio):
        """(transcript, want_audio) of a WAV body, or None after answering 415 or 503."""
        try:
            pcm = pcm_from_wav(body)
        except ValueError as e:
            self.send_json(415, {"error": str(e)})
            return None
        try:
            return self.phone.transcriber.transcribe(pcm), want_audio
        except TranscribeError as e:
            self.phone.log(f"phone: transcriber failed: {e}")
            self.send_json(503, {"error": "speech to text unavailable"})
            return None

    def speech(self, spoken):
        """Iris's voice saying `spoken` as base64 WAV, None when there is none."""
        wav = self.phone.synthesize(spoken) if spoken else None
        return base64.b64encode(wav).decode() if wav else None


class Server(http.server.ThreadingHTTPServer):
    """One thread for each connection, CONNECTIONS_MAX at most: a further one is closed at
    once. The relay's own files and sockets come out of the same limit as these connections,
    so without a cap a client that only opens them would silence the desk."""

    daemon_threads = True

    def __init__(self, address, handler, log):
        self.log, self.told = log, None
        self.places = threading.BoundedSemaphore(CONNECTIONS_MAX)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.places.acquire(blocking=False):
            self.tell()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:  # the thread was not started, so it gives nothing back
            self.places.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.places.release()

    def handle_error(self, request, client_address):
        """A client that went away is nobody's failure; anything else is one line, not the
        standard library's traceback, of which a client could fill the journal."""
        kind = sys.exc_info()[0]
        if kind is not None and not issubclass(kind, OSError):
            self.log(f"phone: connection failed: {kind.__name__}")

    def tell(self):
        """Say so, once a minute at most."""
        now = time.monotonic()
        if self.told is None or now - self.told > 60:
            self.told = now
            self.log(f"phone: {CONNECTIONS_MAX} connections are open, more are refused")


class PhoneServer:
    """The HTTP server: a ThreadingHTTPServer with daemon threads on (BIND, port), loopback
    only. `brain` answers text, `transcriber` hears WAV, `synthesize(text)` returns WAV bytes or None,
    `tokens` is the token file, `log` takes one line."""

    def __init__(self, port, tokens, brain, transcriber, synthesize, log):
        self.tokens, self.brain, self.transcriber = tokens, brain, transcriber
        self.synthesize, self.log = synthesize, log
        self.httpd = Server((BIND, port), Handler, log)
        self.httpd.phone = self
        self.inflight = threading.BoundedSemaphore(
            PHONE_MAX_INFLIGHT
        )  # /v1/ask at once
        self.thread = None

    @property
    def port(self):
        return self.httpd.server_address[1]

    def serve(self):
        """Serve in a daemon thread."""
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def load_ahead(self):
        """A recording is about to come in: load the transcriber while it does, unless it is
        loaded. The request itself waits for it, tries again and reports when it fails."""

        def load():
            with contextlib.suppress(TranscribeError):
                self.transcriber.start()

        if not self.transcriber.loaded():
            threading.Thread(target=load, daemon=True).start()

    def close(self):
        """Stop serving and stop the transcriber (tests; the relay never stops it)."""
        self.httpd.shutdown()
        self.httpd.server_close()
        self.transcriber.close()


def warm(transcriber, log):
    """Thread body: load the transcriber now, so the first request does not wait for it."""
    try:
        transcriber.start()
    except TranscribeError as e:
        log(f"phone: transcriber did not start, retrying on the first request: {e}")


def make_transcriber(m):
    """The Transcriber for the listener's recogniser settings, which it reads again before each
    request: a drop-in that names another model counts without a restart of the relay. Without a
    model directory
    (no listener unit found and IRIS_PHONE_PARAKEET unset) it is a transcriber that always
    fails, so WAV requests get 503 and text requests still work."""

    def wanted():
        model_dir, settings = recogniser_settings()
        return transcriber_cmd(model_dir), transcriber_env(settings)

    cmd, env = wanted()
    if not cmd:
        m.log(
            "phone: no recogniser settings, speech to text is off (text requests work)"
        )
    transcriber = Transcriber(cmd, env, log=m.log)
    transcriber.idle_s = idle_setting()
    transcriber.settings = wanted
    return transcriber


def start(relay, m):
    """Start the phone endpoint for `relay` (module `m` is the relay's own); returns the
    PhoneServer, or None when IRIS_PHONE_PORT turns it off or the address cannot be bound
    (the desk relay runs on either way). With at least one device in the token file the
    transcriber is loaded in the background."""
    try:
        port = port_setting()
    except ValueError:
        m.log("phone endpoint off (IRIS_PHONE_PORT is not a port number)")
        return None
    if port is None:
        m.log("phone endpoint off")
        return None
    transcriber = make_transcriber(m)
    brain = PhoneBrain(relay, m, transcriber)
    tokens = tokens_setting()
    try:
        server = PhoneServer(
            port, tokens, brain, transcriber, lambda t: synthesize(m, t), m.log
        )
    except OSError as e:
        m.log(f"phone endpoint cannot listen on {BIND}:{port}: {e}")
        return None
    server.serve()
    m.log(f"phone endpoint on {BIND}:{port}")
    if list_tokens(tokens):
        threading.Thread(target=warm, args=(transcriber, m.log), daemon=True).start()
    return server


if __name__ == "__main__":
    sys.exit(main())
