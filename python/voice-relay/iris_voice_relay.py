#!/usr/bin/env python3
"""iris-voice-relay: voice sessions from iris-listen -> Hermes (the brain) -> spoken replies.

iris-listen writes each finished voice session to SPOOL as <ms>.wav plus <ms>.json
({"text": ...}). Nothing here blocks on him: sessions are taken as they arrive, and
  - every new request starts its own Hermes run at once (POST /v1/runs, its own session
    "iris-voice-<ms>"), in parallel with any runs still going (up to MAX_PARALLEL; more
    wait for a free slot); each run gets the recent conversation as conversation_history
    and the list of other requests in flight, so "pause the music" does not wait behind
    "check the Matrix rooms",
  - while a yes/no question is open (a Hermes approval request, or Iris ending a reply
    with "Yes or no?"), only a plain "yes" or "no" answers it; anything else is handled
    as new input and the question stays open (reminded once, lapses as no after 2 min).
    A "no" applies at once; a "yes" waits YES_GRACE_S for a "but don't ..." fragment.
Plain commands (time, date, music transport and volume, "play some music", thanks, stop)
never reach Hermes: iris_intents.match recognises them and the Local handlers answer in well
under a second; a play request with nothing loaded to play goes to Hermes after all. A
session the listener tagged origin "armed" (opened only by the answer window, maybe TV or
lyrics) runs only time, date, what's playing and stop locally. Test sessions only log what
would have run. iris_intents.py is installed beside this file.
Hermes replies are spoken one at a time, in request order; a later reply waits for an
earlier request only while that request is younger than HOLD_S (20 s, counted from when it
started). Local replies are spoken right away, never overlapping another reply.
The relay arms the mic (touches SPOOL/.arm) so he can talk without the wake word: while Iris
speaks and right after, and each time a run's event stream has been silent for a second
(only for runs he started with the wake word or a follow-up, never for "armed" sessions).
That silence also triggers the short "on it" clip, once per run, once the run is 6 s old. iris-listen
keeps the mic armed for its ARM_S after each touch. His words are posted to the "Iris voice
notes" room as they arrive, Iris's replies when they are ready.

Environment variables (all optional):
  IRIS_DATA_DIR    state directory, default ~/.local/share/iris. Changing it also needs
                   SPOOL_DIR, SAVE_DIR, ACK_WAV and the keywords path in iris-listen.service
                   changed to match, or listener and relay no longer share a spool
  HERMES_API       Hermes API server base URL, default http://127.0.0.1:8642
  HERMES_ENV_FILE  file holding API_SERVER_KEY, default ~/.hermes/.env
  HERMES_BIN       the hermes CLI used to post to Matrix, default ~/.local/bin/hermes
  IRIS_TTS_BIN     Kokoro text-to-speech binary, default ~/feasibility/target/release/iris-spike-tts
  IRIS_TTS_MODEL   Kokoro model directory, default ~/feasibility/models/kokoro-multi-lang-v1_0
  IRIS_SINK        PipeWire sink replies are played on, default the EMEET speaker

Secrets: API_SERVER_KEY is read from HERMES_ENV_FILE in-process, on first use, and never
printed. The Matrix room id is read from IRIS_DATA_DIR/voice-notes-room on first use.
Temporary home until irisd lands in the iris repo.
"""

import collections
import datetime
import functools
import importlib.util
import json
import os
import pathlib
import queue
import random
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request


def load_intents():
    """The local fast path's matcher, iris_intents.py, installed next to this file. Loaded
    by path so it works however the relay is started (script, test, symlink)."""
    path = pathlib.Path(__file__).resolve().with_name("iris_intents.py")
    spec = importlib.util.spec_from_file_location("iris_intents", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


iris_intents = load_intents()
HOME = pathlib.Path.home()
DATA = pathlib.Path(os.environ.get("IRIS_DATA_DIR", HOME / ".local/share/iris"))
SPOOL = DATA / "voice-spool"
NOTES = DATA / "voice-notes"
ARM = (
    SPOOL / ".arm"
)  # iris-listen takes speech without the wake word for its ARM_S window
SPEAKING = (
    SPOOL / ".speaking"
)  # exists while Iris talks; iris-listen then watches for barge-in
BARGE = SPOOL / ".barge"  # iris-listen: he started talking over her, stop
ROOM_FILE = DATA / "voice-notes-room"
ENV_FILE = pathlib.Path(os.environ.get("HERMES_ENV_FILE", HOME / ".hermes/.env"))
HERMES_BIN = os.environ.get("HERMES_BIN", str(HOME / ".local/bin/hermes"))
API = os.environ.get("HERMES_API", "http://127.0.0.1:8642")
SESSION = "iris-voice"
YESNO_LAPSE_S = 120  # an unanswered yes/no question lapses as "no"
YES_GRACE_S = (
    2.0  # a "yes" is posted this late, so a following "but don't ..." can veto it
)
ORIGINS = ("wake", "follow", "armed")  # where a session came from, set by iris-listen
TTS = [
    os.environ.get(
        "IRIS_TTS_BIN", str(HOME / "feasibility/target/release/iris-spike-tts")
    ),
    os.environ.get(
        "IRIS_TTS_MODEL", str(HOME / "feasibility/models/kokoro-multi-lang-v1_0")
    ),
]
SINK = os.environ.get(
    "IRIS_SINK",
    "alsa_output.usb-EMEET_OfficeCore_M0_Plus_EMEET_OfficeCore_M0_Plus_EM140c8d78cae8a613-00.analog-stereo",
)
INSTRUCTIONS = (
    "This request came by voice from Harshit at his desk. Your reply is read aloud by text to speech, "
    "so answer in one to three short plain sentences: no markdown, lists, code, URLs or emoji. "
    "Just do routine things without asking: music and volume, timers, lookups, reading and checking "
    "(alerts, rooms, mail, calendar, logs, status), notes and drafts, opening apps, anything easy to undo. "
    "Ask first only for critical actions: deleting or overwriting data, anything hard or impossible to undo, "
    "restarting or stopping services or hosts, infrastructure, network, firewall, DNS or security changes, "
    "pushing, merging or deploying code, sending messages or mail to other people, and spending money. "
    "For those, say in one sentence what you are about to do and end your reply with exactly: Yes or no? "
    "Then do nothing until he answers; he answers yes or no, maybe in a full sentence. "
    "The microphone stays open between turns, so the input may be background audio instead of him: "
    "a TV show, a video, music lyrics, or other people talking to each other. If it is clearly not "
    "addressed to you, do nothing and reply with exactly [IGNORE] and nothing else. "
    "He may give several requests at once; each one runs separately and in parallel, so handle only this one. "
    "For long work, say you have started and that the result will be posted in the Iris voice notes room. "
    "For music use the Spotify tools, and play on the Spotify Connect device named Iris (the desk speaker) "
    "unless he names another device or something is already playing elsewhere."
)
FILLER = {
    "okay",
    "ok",
    "uh",
    "um",
    "hmm",
    "mm",
    "ah",
    "oh",
    "yeah",
    "so",
    "and",
    "right",
}
HOLD_S = 20  # a later reply waits at most this long for an earlier request
MAX_PARALLEL = 4
HISTORY_MAX = 24  # messages of recent conversation handed to each new run
QUIET_EVENTS = ("message.delta", "reasoning.available", "reasoning.delta")
END_EVENTS = (
    "run.completed",
    "run.failed",
    "run.cancelled",
    "run.interrupted",
    "relay.stream_closed",
    "relay.stream_error",
)
LOST_REPLY = "I lost track of that run. Check the voice notes room."
BUSY_STATES = ("running", "queued", "stopping", "waiting_for_approval")
NO_EVENT = object()  # parse_sse: the line carried no event


def env_value(key):
    """The value of `key` in HERMES_ENV_FILE; exits when it is missing."""
    for line in ENV_FILE.read_text().splitlines():
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise SystemExit(f"{key} missing from {ENV_FILE}")


@functools.cache
def api_key():
    """API_SERVER_KEY, read on first use (importing this module touches no files)."""
    return env_value("API_SERVER_KEY")


@functools.cache
def room_id():
    """The Matrix id of the "Iris voice notes" room, read on first use."""
    return ROOM_FILE.read_text().strip()


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def api(method, path, body=None, timeout=30):
    """One JSON request to the Hermes API server; returns the decoded reply."""
    req = urllib.request.Request(
        API + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + api_key(),
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


# ---- yes/no ------------------------------------------------------------------------------

YES_START = (
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok do it",
    "okay do it",
    "go ahead",
    "do it",
    "please do",
    "confirm",
    "confirmed",
    "approved",
    "approve",
    "affirmative",
    "absolutely",
    "of course",
    "you may",
    "you can",
    "go for it",
    "proceed",
    "sounds good",
    "alright do it",
    "all right do it",
)
NO_MARKERS = (
    "no",
    "nope",
    "nah",
    "don't",
    "dont",
    "do not",
    "cancel",
    "stop",
    "never mind",
    "nevermind",
    "not now",
    "hold off",
    "wait",
    "abort",
    "negative",
    "skip it",
    "leave it",
)
YES_FILLERS = ("okay ", "ok ", "um ", "uh ", "so ", "well ", "hmm ")


def starts_yes(t):
    """True when the normalised text opens with an affirmative phrase."""
    return any(t == y or t.startswith(y + " ") for y in YES_START)


def strip_filler(t):
    """`t` without one leading filler word, or None when it has none."""
    for filler in YES_FILLERS:
        if t.startswith(filler):
            return t[len(filler) :]
    return None


def classify_yes_no(text):
    """'yes', 'no' or None. Natural answers and full sentences count; a negation anywhere
    wins over a yes ("yes, but don't restart it" is a no); nothing recognisable is None."""
    t = re.sub(r"[^a-z' ]", " ", text.lower().replace("’", "'"))
    t = " ".join(t.split())
    if not t:
        return None
    padded = f" {t} "
    if any(f" {m} " in padded for m in NO_MARKERS):
        return "no"
    while t is not None:
        if starts_yes(t):
            return "yes"
        t = strip_filler(t)
    return None


# ---- output: speech (one at a time) and the Matrix room -------------------------------


def speech_text(text):
    """What is read aloud: markup stripped and long replies cut to three sentences."""
    text = re.sub(r"[*_`#>\[\]]", "", text).strip()
    if len(text) > 600:  # keep it short out loud; the full reply is in the room
        text = (
            " ".join(re.split(r"(?<=[.!?])\s+", text)[:3])
            + " The rest is in the voice notes room."
        )
    return text


def play_clip(wav):
    subprocess.run(
        ["pw-play", "--target", SINK, str(wav)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=300,
        check=False,
    )


def post_messages(text, media):
    """The Matrix messages for one post: the text, then the recording if there is one."""
    return [text] + ([f"MEDIA:{media}"] if media else [])


class Voice:
    """Everything that makes sound or writes to the room. Hermes replies are spoken in
    request order, local replies (seq 0) right away, and never two at once; `active()`
    returns (seq, started) for runs still going."""

    def __init__(self, active):
        self.active = active
        # Process-lifetime locks owned by this object: nothing to close or release.
        self._speech = threading.Lock()  # nosafe: SAFE401
        self._cv = threading.Condition()
        self._q = []  # (seq, text) waiting to be spoken; seq 0 = say now
        self._posts = queue.Queue()

    def start(self):
        threading.Thread(target=self._poster, daemon=True).start()
        threading.Thread(target=self._speaker, daemon=True).start()

    def say(self, text, seq=0):
        with self._cv:
            self._q.append((seq, text))
            self._cv.notify()

    def post(self, text, media=None):
        self._posts.put((text, media))

    def stop(self):
        """Cut off what is being said right now, the way a barge-in does."""
        if SPEAKING.exists():
            BARGE.touch()

    def _held_back(self, item, active):
        """True while an earlier request is still running and has not waited HOLD_S yet."""
        return any(sq < item[0] and time.time() - st < HOLD_S for sq, st in active)

    def _next_item(self):
        """The next reply to speak, or None after a short wait. Takes the relay's state
        lock (inside active()) and then _cv, never nested: other code holds the state lock
        while calling say()."""
        active = self.active()
        with self._cv:
            item = min(self._q, default=None)
            if item is None or self._held_back(item, active):
                self._cv.wait(timeout=0.3)
                return None
            self._q.remove(item)
            return item

    def _speaker(self):
        """The only thing that speaks replies."""
        while True:
            self._speak_next()

    def _speak_next(self):
        """One turn of the speaker. A failure (TTS timeout, player will not start, ...) is
        logged and the next reply still gets its turn."""
        try:
            item = self._next_item()
            if item is not None:
                self.speak(item[1])
        except Exception as e:  # noqa: BLE001  # the speaker thread must never die
            log(f"speaker error: {type(e).__name__}: {e}")
            time.sleep(0.3)  # no hot loop if the failure repeats

    def speak(self, text):
        text = speech_text(text)
        if not text:
            return
        wav = f"/dev/shm/iris-say-{os.getpid()}-{threading.get_ident()}.wav"
        try:
            subprocess.run(
                TTS + [wav, "21", "4", text],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=120,
                check=False,
            )
            self._play_interruptibly(wav)
        finally:
            pathlib.Path(wav).unlink(missing_ok=True)
        ARM.touch()  # conversation: his next words need no wake word

    def _play_interruptibly(self, wav):
        with self._speech:
            BARGE.unlink(missing_ok=True)
            SPEAKING.touch()
            try:
                self._run_player(wav)
            finally:
                SPEAKING.unlink(missing_ok=True)
                BARGE.unlink(missing_ok=True)

    def _run_player(self, wav):
        p = subprocess.Popen(
            ["pw-play", "--target", SINK, wav],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self._wait_playback(p)
        finally:
            if p.poll() is None:  # never leave a player running behind a failed wait
                p.kill()

    def _wait_playback(self, p):
        """Wait for playback to end, or stop it when he talks over her."""
        ticks = 0
        while p.poll() is None:
            # he talked over her: stop, his words arrive as the next session
            if BARGE.exists():
                p.terminate()
                log("barge-in: stopped speaking")
                self.post("Iris (interrupted)")
                break
            ticks += 1
            if ticks % 10 == 0:
                ARM.touch()  # long replies: keep his answer window open
            time.sleep(0.1)
        p.wait(timeout=5)

    def play_working(self):
        """A short, varied "on it" clip while Hermes works (pre-rendered, so it is instant)."""
        clips = sorted((DATA / "working").glob("*.wav"))
        if clips and self._speech.acquire(blocking=False):
            try:
                play_clip(clips[time.time_ns() % len(clips)])
            finally:
                self._speech.release()

    def _poster(self):
        while True:
            self._post_next()

    def _post_next(self):
        """Send the next queued post (the text, then its recording). A failed message is
        logged and does not stop the rest."""
        text, media = self._posts.get()
        for msg in post_messages(text, media):
            try:
                self._send_to_room(msg)
            except Exception as e:  # noqa: BLE001  # the poster thread must never die
                log(f"matrix post error: {type(e).__name__}: {e}")

    def _send_to_room(self, msg):
        r = subprocess.run(
            [HERMES_BIN, "send", "-q", "--to", f"matrix:{room_id()}", msg],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if r.returncode:
            log(f"matrix post failed (exit {r.returncode})")


# ---- Hermes runs ---------------------------------------------------------------------------


def parse_sse(raw):
    """The event in one server-sent-events line, or NO_EVENT."""
    line = raw.decode(errors="replace").strip()
    if not line.startswith("data:"):
        return NO_EVENT
    try:
        ev = json.loads(line[5:].strip())
    except ValueError:
        return NO_EVENT
    return ev if isinstance(ev, dict) else NO_EVENT


def pump_events(stream, events):
    """Copy events from an open stream into the queue until it closes."""
    while True:
        raw = stream.readline()
        if not raw:
            break
        ev = parse_sse(raw)
        if ev is not NO_EVENT:
            events.put(ev)


def read_events(rid, events):
    """Thread body: follow a run's event stream; always ends with relay.stream_closed."""
    req = urllib.request.Request(
        f"{API}/v1/runs/{rid}/events", headers={"Authorization": "Bearer " + api_key()}
    )
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            pump_events(r, events)
    except Exception as e:  # noqa: BLE001  # any failure ends the stream; reported as an event
        events.put({"event": "relay.stream_error", "error": str(e)})
    events.put({"event": "relay.stream_closed"})


def session_origin(value):
    """The session's origin: "wake" (a wake phrase was in it), "follow" (follow-up window)
    or "armed" (opened only by the relay's answer window, maybe background audio). Missing
    means "wake" (an older listener, a hand-written test file); an unknown value is treated
    as "armed", the most restricted."""
    if value is None:
        return "wake"
    return value if value in ORIGINS else "armed"


def new_question(kind, run_id, session):
    """An open yes/no question: kind is "approval" (Hermes asked) or "confirm" (Iris asked)."""
    return {
        "kind": kind,
        "run_id": run_id,
        "session": session,
        "asked_at": time.time(),
        "reasks": 0,
    }


class RunWatcher:
    """Follows one Hermes run to its end and hands the reply to the relay."""

    def __init__(self, relay, rid, session, test, seq, arms=True):
        self.relay = relay
        self.rid = rid
        self.session = session
        self.test = test
        self.seq = seq
        self.arms = arms  # keep his answer window open while this run works
        self.events = queue.Queue()
        self.started = time.time()
        self.said_working = False

    def run(self):
        threading.Thread(
            target=read_events, args=(self.rid, self.events), daemon=True
        ).start()
        reply = LOST_REPLY
        try:
            reply = self.wait_for_reply()
        except Exception as e:  # noqa: BLE001  # the run must still leave `runs` and free its slot
            log(f"run {self.rid} watcher error: {type(e).__name__}: {e}")
        self.relay.finish_run(self.rid, self.session, reply, self.test, self.seq)

    def wait_for_reply(self):
        while True:
            ev = self.next_event()
            reply = None if ev is None else self.handle(ev)
            if reply is not None:
                return reply

    def next_event(self):
        try:
            return self.events.get(timeout=1)
        except queue.Empty:
            self.idle()
            return None

    def idle(self):
        """Nothing arrived for a second: keep the mic open, and say "on it" once after 6 s."""
        if self.arms:
            ARM.touch()  # busy: keep the mic open without the wake word
        if self.test or self.said_working or time.time() - self.started <= 6:
            return
        self.said_working = True
        threading.Thread(target=self.relay.voice.play_working, daemon=True).start()

    def handle(self, ev):
        """React to one event; returns the final reply text when the run has ended."""
        name = ev.get("event", "")
        if name not in QUIET_EVENTS:
            log(f"event {name}")
        if name == "approval.request":
            self.ask_approval(ev)
            return None
        if name in END_EVENTS:
            return self.final_reply(name, ev)
        return None

    def ask_approval(self, ev):
        what = ev.get("description") or ev.get("command") or "a protected action"
        if self.test:
            return
        with self.relay.lock:
            self.relay.yesno = new_question("approval", self.rid, self.session)
        self.relay.voice.say(
            f"Hermes needs your approval to run: {what}. Yes or no?", self.seq
        )
        self.relay.voice.post(f"Iris (approval needed): {what}. Yes or no?")

    def final_reply(self, name, ev):
        """The run's output, once its status has settled."""
        if name == "relay.stream_error":
            log(f"event stream error: {ev.get('error')}")
        for _ in range(60):  # the stream can close a moment before the status settles
            st = api("GET", f"/v1/runs/{self.rid}")
            if st.get("status") not in BUSY_STATES:
                return (
                    st.get("output") or ""
                ).strip() or f"The run ended as {st.get('status')}."
            time.sleep(1)
        return LOST_REPLY


# ---- local fast path ------------------------------------------------------------------------

DECLINE = object()  # a handler could not do it locally: the request goes to Hermes
SPOTIFY_PLAYERS = ("spotifyd", "spotify")  # preferred MPRIS players, in this order
PLAYER_CMD_S = 3  # timeout of one player command (playerctl or soloist ctl)
SOLOIST_STEP = 10  # "louder" and "quieter" on Soloist, in volume percent
VOLUME_STEP = 0.1  # "louder" and "quieter", as a fraction of full volume
# Spoken replies must match no intent (iris_intents.match), or her own voice would trigger her.
THANKS_REPLIES = ("Anytime.", "You're welcome.", "Happy to help.")


class PlayerError(Exception):
    """playerctl failed: no player, or the player refused."""


class SoloistError(PlayerError):
    """`soloist ctl` failed, or had nothing to report (no track loaded)."""


Now = collections.namedtuple(
    "Now", "playing title artist volume"
)  # volume: 0-1 or None


def local_env():
    """The environment for desktop commands. The relay is a systemd user service, so the
    session bus and the display are not inherited and are set here when missing."""
    uid = os.getuid()
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("DISPLAY", ":0")
    return env


def preferred_player(names):
    """The first of `names` starting with spotifyd, else with spotify, else None."""
    for prefix in SPOTIFY_PLAYERS:
        found = next((n for n in names if n.startswith(prefix)), None)
        if found:
            return found
    return None


def spawn_thread(fn):
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    return t


def volume_reply(percent):
    """ "Volume set to N." with N clamped to 0-100. Worded so that it matches no intent."""
    return f"Volume set to {max(0, min(100, percent))}."


def failure_reply(exc):
    """What is said when a local handler raised."""
    if isinstance(exc, FileNotFoundError):
        return "playerctl isn't installed."
    if isinstance(exc, subprocess.TimeoutExpired):
        return "The player didn't answer."
    if isinstance(exc, SoloistError):
        return "Spotify isn't responding."
    if isinstance(exc, PlayerError):
        return "No music player is running."
    return "Sorry, that didn't work."


def soloist_bin():
    """The Soloist binary: env SOLOIST_BIN, default ~/.local/bin/soloist."""
    return os.path.expanduser(os.environ.get("SOLOIST_BIN") or "~/.local/bin/soloist")


def parse_soloist_now(text):
    """A Now from the text of `soloist ctl now`, or None when no track is loaded. The text is
    "Title - Artist", then "  playing | 3:09 / 4:01 | vol 50% | shuffle:on" (the state
    first, the volume in percent); a missing second line means nothing is loaded."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2 or "|" not in lines[1]:
        return None
    title, _, artist = lines[0].rpartition(" - ")
    if not title:
        title, artist = artist, ""
    vol = re.search(r"\bvol\s+(\d+)\s*%", lines[1])
    playing = lines[1].split("|")[0].strip().lower() == "playing"
    return Now(playing, title, artist, int(vol.group(1)) / 100 if vol else None)


class PlayerctlPlayer:
    """The MPRIS path: `playerctl` on a spotifyd*, spotify* or the default player."""

    def __init__(self, run):
        self.run = run  # Local.run_cmd: argv -> CompletedProcess

    def players(self):
        """(names playerctl lists, the one to control or None for playerctl's default):
        spotifyd first, then spotify."""
        r = self.run(["playerctl", "-l"])
        names = r.stdout.split() if r.returncode == 0 else []
        return names, preferred_player(names)

    def ctl(self, player, *args):
        """Run `playerctl [-p player] args`; returns stdout, raises PlayerError on failure."""
        cmd = ["playerctl"] + (["-p", player] if player else []) + list(args)
        r = self.run(cmd)
        if r.returncode:
            raise PlayerError(r.stderr.strip() or f"playerctl exit {r.returncode}")
        return r.stdout.strip()

    @functools.cached_property
    def target(self):
        """The player to control (None: playerctl's default), listed once per command;
        raises PlayerError when none is running."""
        names, chosen = self.players()
        if not names:
            raise PlayerError("no players")
        return chosen

    def pause(self):
        self.ctl(self.target, "pause")

    def play_loaded(self, player):
        """Play what `player` has loaded; False when nothing is loaded or it refused."""
        try:
            if not self.ctl(player, "metadata", "xesam:title"):
                return False
            self.ctl(player, "play")
        except PlayerError:
            return False
        return True

    def play(self):
        """Generic "play music": only a Spotify player with a track loaded."""
        _, chosen = self.players()
        return bool(chosen) and self.play_loaded(chosen)

    def resume(self):
        """Resume whatever is loaded, in Spotify or playerctl's default player."""
        names, chosen = self.players()
        return bool(names) and self.play_loaded(chosen)

    def next(self):
        self.ctl(self.target, "next")

    def previous(self):
        self.ctl(self.target, "previous")

    def now(self):
        """A Now for the current track, or None when nothing is loaded."""
        fmt = "{{status}}\t{{title}}\t{{artist}}"
        status, title, artist = (
            self.ctl(self.target, "metadata", "--format", fmt).split("\t") + ["", ""]
        )[:3]
        return Now(status == "Playing", title, artist, None) if title else None

    def volume(self):
        """The player's volume, 0 to 1, or None when unreadable."""
        try:
            return float(self.ctl(self.target, "volume"))
        except ValueError:
            return None

    def set_volume(self, fraction):
        self.ctl(self.target, "volume", f"{fraction:.2f}")

    def step_volume(self, sign):
        """Move the volume one step (`sign` is "+" or "-"); returns the target in percent
        worked out from the volume before the step (spotifyd updates MPRIS later than the
        command returns, so reading it back would give the old value), None if unreadable."""
        before = self.volume()
        self.ctl(self.target, "volume", f"{VOLUME_STEP}{sign}")
        if before is None:
            return None
        delta = VOLUME_STEP if sign == "+" else -VOLUME_STEP
        return round((before + delta) * 100)


class SoloistPlayer:
    """Spotify Soloist, which has no MPRIS: controlled through its own `soloist ctl`."""

    def __init__(self, run):
        self.run = run  # Local.run_cmd: argv -> CompletedProcess

    def ctl(self, *args):
        """Run `soloist ctl args`; returns stdout, raises SoloistError on a non-zero exit."""
        r = self.run([soloist_bin(), "ctl", *args])
        if r.returncode:
            raise SoloistError(r.stderr.strip() or f"soloist exit {r.returncode}")
        return r.stdout

    def active(self):
        """True when the daemon runs and is the active Spotify Connect device. A missing
        binary, a timeout or a daemon that is down all mean no: playerctl takes over."""
        try:
            out = self.ctl("status")
        except (OSError, subprocess.SubprocessError, PlayerError):
            return False
        return re.search(r"active device:\s*yes", out, re.IGNORECASE) is not None

    def now(self):
        """A Now for the loaded track, or None when nothing is loaded."""
        return parse_soloist_now(self.ctl("now"))

    def loaded(self):
        return self.now() is not None

    def pause(self):
        self.ctl("pause")

    def play(self):
        """Resume the loaded track; False (Hermes picks something) when none is loaded."""
        if not self.loaded():
            return False
        self.ctl("play")
        return True

    resume = play

    def next(self):
        self.ctl("next")

    def previous(self):
        self.ctl("prev")

    def volume(self):
        now = self.now()
        return now.volume if now else None

    def set_volume(self, fraction):
        self.ctl("volume", str(max(0, min(100, round(fraction * 100)))))

    def step_volume(self, sign):
        """Move the volume one step; returns the target in percent. The current volume
        comes from `ctl now`; with nothing loaded there is none, which raises SoloistError."""
        before = self.volume()
        if before is None:
            raise SoloistError("volume unreadable")
        delta = SOLOIST_STEP if sign == "+" else -SOLOIST_STEP
        target = max(0, min(100, round(before * 100) + delta))
        self.set_volume(target / 100)
        return target


class Local:
    """Answers plain commands (iris_intents.match) without Hermes. Handlers are the
    `do_<handler>` methods; each returns the short spoken reply, None for silence, or
    DECLINE to hand the request to Hermes. They run in their own thread so a slow
    player command never holds the relay lock or the spool loop. `runner` and `spawn` can be
    replaced in tests."""

    def __init__(self, relay, runner=subprocess.run):
        self.relay = relay
        self.runner = runner
        self.spawn = spawn_thread
        self.now = datetime.datetime.now
        self.premute = None  # player volume before "mute", for "unmute"

    def dispatch(self, intent, text, started):
        self.spawn(lambda: self.run(intent, text, started))

    def run(self, intent, text, started):
        try:
            reply = getattr(self, "do_" + intent.handler)(intent)
        except Exception as e:  # noqa: BLE001  # a failed command is spoken, never fatal
            log(f"local {intent.name} failed: {type(e).__name__}: {e}")
            reply = failure_reply(e)
        if reply is DECLINE:
            log(f"local {intent.name} declined, sent to Hermes")
            self.relay.hand_to_hermes(text)
            return
        self.finish(text, reply)
        log(f"local {intent.name} ({(time.monotonic() - started) * 1000:.0f} ms)")

    def finish(self, text, reply):
        """Remember the exchange, post the reply and speak it. A local reply is spoken with
        seq 0 ("say now"), not a request number: it must not wait HOLD_S behind a slow
        Hermes run that started earlier, and the speaker still plays one item at a time, so
        it never overlaps another reply, only goes ahead of ones that are held back."""
        self.relay.record_local(text, reply or "(stopped talking)")
        if reply:
            self.relay.voice.post(f"Iris: {reply}")
            self.relay.voice.say(reply)

    def run_cmd(self, cmd):
        return self.runner(
            cmd,
            env=local_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=PLAYER_CMD_S,
            check=False,
        )

    def backend(self):
        """Soloist when it is the active Spotify Connect device, else playerctl."""
        soloist = SoloistPlayer(self.run_cmd)
        return soloist if soloist.active() else PlayerctlPlayer(self.run_cmd)

    def do_time(self, intent):
        now = self.now()
        hour = now.hour % 12 or 12
        if now.minute == 0:
            return f"It's {hour} o'clock."
        return f"It's {hour}:{now.minute:02d}."

    def do_date(self, intent):
        now = self.now()
        return f"It's {now:%A}, {now:%B} {now.day}."

    def do_pause(self, intent):
        self.backend().pause()
        return "Paused."

    def do_play(self, intent):
        """Generic "play music": only a Spotify player with a track loaded plays locally.
        Anything else is Hermes's job (its Spotify tools can pick something to play)."""
        return "Playing." if self.backend().play() else DECLINE

    def do_resume(self, intent):
        """Resume whatever is loaded, in Soloist, Spotify or playerctl's default player."""
        return "Playing." if self.backend().resume() else DECLINE

    def do_next(self, intent):
        self.backend().next()
        return "Skipped."

    def do_previous(self, intent):
        self.backend().previous()
        return "Going back."

    def do_now_playing(self, intent):
        now = self.backend().now()
        if not now:
            return "Nothing is playing."
        what = f"{now.title} by {now.artist}" if now.artist else now.title
        return f"{'Playing' if now.playing else 'Paused on'} {what}."

    def step_volume(self, sign):
        """Move the volume one step and announce the target."""
        target = self.backend().step_volume(sign)
        return "Done." if target is None else volume_reply(target)

    def do_volume_up(self, intent):
        return self.step_volume("+")

    def do_volume_down(self, intent):
        return self.step_volume("-")

    def do_set_volume(self, intent):
        n = int(intent.args["n"])
        self.backend().set_volume(n / 100)
        return volume_reply(n)

    def do_mute(self, intent):
        player = self.backend()
        vol = player.volume()
        if vol:  # already silent: keep the volume remembered by the first mute
            self.premute = vol
        player.set_volume(0)
        return "Muted."

    def do_unmute(self, intent):
        self.backend().set_volume(self.premute or 0.5)
        self.premute = None
        return "Unmuted."

    def do_thanks(self, intent):
        return random.choice(THANKS_REPLIES)

    def do_goodbye(self, intent):
        return "Sleep well." if "night" in intent.text else "Talk soon."

    def do_stop_speech(self, intent):
        self.relay.voice.stop()


class Relay:
    """The relay's shared state (runs, queue, history, open question) behind `lock`."""

    def __init__(self):
        # Process-lifetime lock owned by this object: nothing to close or release.
        self.lock = threading.Lock()  # nosafe: SAFE401
        self.runs = {}  # run_id -> {"session", "text", "seq", "started"} for runs in progress
        self.waiting = []  # requests waiting for a free slot
        self.skipped = set()  # spool files that could neither be handled nor moved
        self.history = []  # recent conversation, OpenAI message dicts, oldest first
        self.yesno = None  # the open question, see new_question()
        self.pending_yes = (
            None  # a "yes" in its grace window: {"q": question, "due": time}
        )
        self.seq = 0  # request order, for speaking replies in order
        self.voice = Voice(self.active_runs)
        self.local = Local(self)

    def active_runs(self):
        with self.lock:
            return [(r["seq"], r["started"]) for r in self.runs.values()]

    def request_body(self, text, session, test):
        """The /v1/runs body. A new request gets a fresh session plus the recent
        conversation; an answer to her own question goes back into the session that asked
        (session=...), which already holds that context."""
        body = {"input": text, "instructions": INSTRUCTIONS}
        others = [r["text"] for r in self.runs.values()]
        if others:
            body["instructions"] += (
                " Other requests from him are being handled in parallel right now, do not do them here: "
                + " | ".join(others)
            )
        stamp = time.time_ns() // 1_000_000
        if test:  # own session per test run, never his history
            body["session_id"] = f"{SESSION}-test-{stamp}"
        elif session:
            body["session_id"] = session
        else:
            body["session_id"] = f"{SESSION}-{stamp}"
            body["conversation_history"] = list(self.history[-HISTORY_MAX:])
        return body

    def start_run(self, text, session=None, test=False, arms=True):
        """Start a Hermes run in a worker thread (caller holds the lock). arms=False: the
        run never opens his answer window, for input that arrived without the wake word."""
        if not test and session is None and len(self.runs) >= MAX_PARALLEL:
            self.waiting.append(text)
            log(f"queued ({len(self.runs)} runs busy)")
            return
        body = self.request_body(text, session, test)
        rid = api("POST", "/v1/runs", body)["run_id"]
        seq = 0 if test else self.register_run(rid, body["session_id"], text)
        log(f"run {rid} ({len(self.runs)} in parallel)")
        watcher = RunWatcher(self, rid, body["session_id"], test, seq, arms)
        threading.Thread(target=watcher.run, daemon=True).start()

    def register_run(self, rid, session, text):
        """Record a started run and his request; returns its order number."""
        self.seq += 1
        self.runs[rid] = {
            "session": session,
            "text": text,
            "seq": self.seq,
            "started": time.time(),
        }
        self.history.append({"role": "user", "content": text})
        return self.seq

    def finish_run(self, rid, session, reply, test, seq):
        """A run ended with `reply`: free its slot, then speak and post the reply."""
        with self.lock:
            self.record_reply(rid, session, reply, test)
        if test:  # test runs are silent: never spoken, never posted
            log(f"test reply: {reply[:200]}")
            return
        if (
            reply.strip().strip(".").upper() == "[IGNORE]"
        ):  # background audio, not meant for her
            log("ignored as background audio")
            self.voice.post("Iris: (ignored, not addressed to me)")
            return
        self.voice.post(f"Iris: {reply}")
        self.voice.say(reply, seq)

    def record_reply(self, rid, session, reply, test):
        """Caller holds the lock."""
        self.runs.pop(rid, None)
        if not test:
            self.history.append({"role": "assistant", "content": reply})
            del self.history[: -HISTORY_MAX * 2]
        if not test and reply.rstrip().lower().endswith("yes or no?"):
            self.yesno = new_question("confirm", rid, session)
        self.drain_waiting()

    def drain_waiting(self):
        """Start waiting requests while a slot is free (caller holds the lock). A request
        that cannot be started is logged and dropped; the others still get their turn."""
        while self.waiting and len(self.runs) < MAX_PARALLEL:
            text = self.waiting.pop(0)
            try:
                self.start_run(text)
            except Exception as e:  # noqa: BLE001  # one bad request must not strand the rest
                log(f"queued request not started: {type(e).__name__}: {e}")

    # ---- sessions from iris-listen ----

    def answer_approval(self, run_id, choice):
        try:
            api("POST", f"/v1/runs/{run_id}/approval", {"choice": choice})
        except urllib.error.HTTPError as e:
            log(f"approval post failed: {e.code}")

    def expire_question(self):
        """An unanswered question lapses as "no" (caller holds the lock)."""
        q = self.yesno
        if not q or time.time() - q["asked_at"] <= YESNO_LAPSE_S:
            return
        log("yes/no question lapsed (no)")
        if q["kind"] == "approval":
            self.answer_approval(q["run_id"], "deny")
        self.yesno = None

    def answer_question(self, ans):
        """Apply "yes" or "no" to the open question (caller holds the lock). A "no" counts
        at once; a "yes" only becomes pending, see flush_pending()."""
        q, self.yesno = self.yesno, None
        if ans == "yes":
            log(f"yes to {q['kind']}, waiting {YES_GRACE_S} s for a veto")
            self.pending_yes = {"q": q, "due": time.time() + YES_GRACE_S}
            return
        self.apply_answer(q, ans)

    def apply_answer(self, q, ans):
        """Deliver the final "yes" or "no" for question `q` (caller holds the lock)."""
        log(f"answer {ans} to {q['kind']}")
        if q["kind"] == "approval":
            self.answer_approval(q["run_id"], "once" if ans == "yes" else "deny")
        else:  # back into the session that asked, which holds that context
            self.start_run("Yes." if ans == "yes" else "No.", session=q["session"])

    def settle_pending(self, ans):
        """Another session arrived while a "yes" waits (caller holds the lock). A "no" (or
        any no-marker, which classify_yes_no maps to "no") turns the yes into a deny; any
        other session lets the yes through now. True when the session was only the
        question's answer ("yes" again, or a veto) and needs no further handling."""
        q, self.pending_yes = self.pending_yes["q"], None
        self.apply_answer(q, "no" if ans == "no" else "yes")
        return ans in ("yes", "no")

    def deliver_due_yes(self):
        """Post the pending "yes" once its grace window is over (caller holds the lock)."""
        p = self.pending_yes
        if p and time.time() >= p["due"]:
            self.pending_yes = None
            self.apply_answer(p["q"], "yes")

    def flush_pending(self):
        """Deliver a pending "yes" whose grace window has passed. Called by the serve loop,
        so nothing waits or sleeps for it. A failure is spoken, never fatal to the loop."""
        try:
            with self.lock:
                self.deliver_due_yes()
        except Exception as e:  # noqa: BLE001  # the serve loop must not die; say so out loud
            log(f"error: {type(e).__name__}: {e}")
            self.voice.say("Sorry, something went wrong reaching Hermes.")

    def record_local(self, text, reply):
        """A request handled locally goes into the history later Hermes runs get."""
        with self.lock:
            self.history.append({"role": "user", "content": text})
            self.history.append({"role": "assistant", "content": reply})
            del self.history[: -HISTORY_MAX * 2]

    def hand_to_hermes(self, text):
        """A local handler declined (called from its thread): start the Hermes run now."""
        try:
            with self.lock:
                self.start_run(text)
        except Exception as e:  # noqa: BLE001  # same as take_job: say so out loud
            log(f"error: {type(e).__name__}: {e}")
            self.voice.say("Sorry, something went wrong reaching Hermes.")

    def try_local(self, text, test=False, origin="wake"):
        """True when a plain command took the request (caller holds the lock). The handler
        runs in its own thread. A test session only logs what would have run: it must never
        touch the player. An "armed" session runs only the intents iris_intents.allowed lets
        through; the rest go to Hermes."""
        started = time.monotonic()
        intent = iris_intents.match(text, origin)
        if intent is None:
            return False
        if not iris_intents.allowed(intent, origin):
            log(f"local {intent.name} not run for origin {origin}, sent to Hermes")
            return False
        if test:
            log(f"test: local {intent.name} would run do_{intent.handler}, not run")
        else:
            self.local.dispatch(intent, text, started)
        return True

    def new_input(self, text, words, origin="wake"):
        """Anything that is not an answer: a request of its own (caller holds the lock)."""
        if not words or all(w in FILLER for w in words):
            log(f"session skipped (filler only, {len(words)} words)")
            return
        if self.yesno and self.yesno["reasks"] == 0:
            self.yesno["reasks"] = (
                1  # not an answer: handle it as input below, remind once
            )
            self.voice.say("Sorry, was that a yes or a no, for my question?")
        log(f"session ({len(text)} chars)")
        if self.try_local(text, origin=origin):
            return
        # its own run, in parallel with anything still going. A session that came in only
        # through the open answer window may be the TV: its run must not hold the window
        # open, or each [IGNORE]d line of dialogue lets the next one in.
        self.start_run(text, arms=origin != "armed")

    def handle_test(self, text, origin="wake"):
        """A test session: a plain command only logs, anything else is a silent test run."""
        log("test session")
        with self.lock:
            if not self.try_local(text, test=True, origin=origin):
                self.start_run(text, test=True)

    def on_session(self, text, wav, test=False, origin="wake"):
        """Called for every finished voice session, as soon as it arrives. Never blocks on him.
        test=True (a spool file with "test": true, written by a person testing the relay, never
        by iris-listen) runs in its own iris-voice-test-<ms> session and is never posted or
        mixed into his. `origin` is the listener's tag, see session_origin()."""
        if test:
            self.handle_test(text, origin)
            return
        words = re.sub(r"[^a-z ]", " ", text.lower()).split()
        self.voice.post(
            f"You: {text}" if text else "You: (no words)",
            media=str(wav) if wav.is_file() else None,
        )
        with self.lock:
            self.expire_question()
            ans = classify_yes_no(text)
            if self.pending_yes and self.settle_pending(ans):
                return
            if self.yesno and ans:
                self.answer_question(ans)
            else:
                self.new_input(text, words, origin)

    def take_job(self, j):
        """Move one spooled session to voice-notes and handle it; errors are spoken, not fatal."""
        try:
            data = json.loads(j.read_text())
            wav = SPOOL / data.get("audio", "")
            j.rename(NOTES / j.name)
            if wav.is_file():
                wav.rename(NOTES / wav.name)
            self.on_session(
                data.get("text", "").strip(),
                NOTES / wav.name,
                test=bool(data.get("test")),
                origin=session_origin(data.get("origin")),
            )
        except Exception as e:  # noqa: BLE001  # keep the relay alive; say so out loud
            log(f"error: {type(e).__name__}: {e}")
            self.quarantine(j)
            self.voice.say("Sorry, something went wrong reaching Hermes.")

    def quarantine(self, j):
        """A spool file that failed before it was moved (malformed JSON, say) would be
        retried every 0.3 s. Move it to voice-notes as <name>.bad, with its recording if
        it has one next to it, so it is reported once. If even that fails, skip it."""
        if not j.exists():
            return
        try:
            j.rename(NOTES / (j.name + ".bad"))
            wav = j.with_suffix(".wav")
            if wav.is_file():
                wav.rename(NOTES / wav.name)
            log(f"unreadable session moved to {NOTES / (j.name + '.bad')}")
        except OSError as e:
            log(f"cannot move {j.name}, skipping it: {e}")
            self.skipped.add(j.name)

    def serve(self):
        """Take spooled sessions, oldest first, forever."""
        while True:
            jobs = [
                j for j in sorted(SPOOL.glob("*.json")) if j.name not in self.skipped
            ]
            if jobs:
                self.take_job(jobs[0])
            else:
                time.sleep(0.3)
            self.flush_pending()


def main():
    api_key()  # fail at start, not on the first session, when the key or the room is missing
    room_id()
    SPOOL.mkdir(parents=True, exist_ok=True)
    NOTES.mkdir(parents=True, exist_ok=True)
    for stale in (SPEAKING, BARGE):  # left behind if the box lost power mid-reply
        stale.unlink(missing_ok=True)
    relay = Relay()
    relay.voice.start()
    log(f"relay up, spool {SPOOL}")
    relay.serve()


if __name__ == "__main__":
    main()
