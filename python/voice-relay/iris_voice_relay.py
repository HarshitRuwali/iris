#!/usr/bin/env python3
"""iris-voice-relay: voice sessions from iris-listen -> Hermes (the brain) -> spoken replies.

iris-listen writes each finished voice session to SPOOL as <ms>.wav plus <ms>.json
({"text": ..., "audio": ..., "origin": ...}). Nothing here blocks on him: sessions are
taken as they arrive, and every request starts its own Hermes run at once (POST /v1/runs,
its own session "iris-voice-<ms>"), in parallel with any runs still going (up to
MAX_PARALLEL; more wait for a free slot, keeping their origin); each run gets the recent
conversation as conversation_history and the list of other requests in flight, so "pause
the music" does not wait behind "check the Matrix rooms".

Basic mode. The microphone is not an open conversation: the listener tags every session
with where it came from, and only a wake phrase ("Iris" or "Friday") makes it a request.
  - "wake" (a wake phrase) and "follow" (speech in the window right after one): the
    request. Plain commands (time, date, music transport and volume, "play some music",
    thanks, stop) never reach Hermes: iris_intents.match recognises them and the Local
    handlers answer in well under a second; a play request with nothing loaded to play
    goes to Hermes after all. Everything else is a Hermes run.
  - "heard" (one short utterance with a media word and no wake phrase, said outside a
    conversation): runs locally only when it is a music or volume command that also holds a
    media word ("stop the song", "next song", "louder"); a bare "pause" never runs.
  - "armed" (speech in the ANSWER_WINDOW_S window after a question was put to him): answers
    a question of Iris's own when it is a short yes or no, else is handled like "heard". It
    never answers a Hermes approval: that takes "Iris, yes" (a wake or follow session).
  Every other "heard" or "armed" session is dropped silently: no post, no history, no
  Hermes run, nothing spoken, and its json and wav are deleted. It may be the TV. No such
  session ever starts a Hermes run, whoever asks (start_run drops it). A missing or unknown
  origin counts as "heard", the most restricted; only a test file ("test": true) without
  one counts as "wake".
Test sessions ("test": true) only log what would have run, and never open the mic.

Yes/no questions. A Hermes approval request, or a reply of Iris's ending in "Yes or no?",
is a question. Questions queue first in, first out; only the oldest is open, so a second
one never replaces it: when the first is answered or lapses, the next is spoken ("Also,
...") and becomes answerable. A yes or no answers a question only once its prompt has been
spoken (a prompt still queued behind another reply or question cannot be answered, so an
unheard approval is never approved). The relay arms the mic (touches SPOOL/.arm) only when
a question has just been put to him: after the question is spoken, and again when the
"was that a yes or a no" reminder is spoken (never for a question whose prompt is still
queued). A plain "yes" or "no" from a wake or follow session answers the open question
until it lapses; an "armed" one must be at most ANSWER_WINDOW_S after the question was
spoken, and answers only Iris's own question, never an approval (which she asks with "Say
Iris, yes to approve."). A music command ("stop the song") is a request, never an answer.
A question lapses as "no" (an approval is denied) YESNO_LAPSE_S after it was last spoken,
or YESNO_LAPSE_S plus HOLD_S after it was asked while its prompt has not been spoken yet;
a lapsed question's queued prompt is skipped. Checked on every pass of the serve loop, in
silence too. A "no" applies at once; a "yes" waits YES_GRACE_S for a "but don't ..."
fragment.

Conversation history. A request and its reply are added to the history as one pair when
the run finishes (a local command's pair when it ran); "[IGNORE]" replies and test runs add
nothing, and pairs older than HISTORY_TTL_S are not sent to Hermes.

Replies. Hermes replies are spoken one at a time, in request order; a later reply waits for
an earlier request only while that request is younger than HOLD_S (20 s, counted from when
it started). Local replies are spoken right away, never overlapping another reply. A run
still working after 6 s gets the short "on it" clip, once. The "Iris voice notes" Matrix
room only gets handled sessions: his words ("You:", with the recording) and Iris's reply
together when a local command ran, a question was answered or a Hermes run finished with a
reply; a run that replies "[IGNORE]" posts nothing and its recording is deleted.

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
  SOLOIST_BIN      the `soloist` binary, default ~/.local/bin/soloist
  SOLOIST_DEVICE_ID_FILE
                   file holding the Spotify Connect device id of the desk speaker, default
                   ~/.local/share/soloist/.device_id; its id goes into the Hermes
                   instructions (the device name "Iris" when the file is missing)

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
from typing import NamedTuple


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
ANSWER_WINDOW_S = 20  # an "armed" session answers a question only this soon after it
ANSWER_MAX_WORDS = 6  # ... and only when it is this short
# where a session came from, set by iris-listen
ORIGINS = ("wake", "follow", "armed", "heard")
WAKE_ORIGINS = ("wake", "follow")  # origins that carry a wake phrase
LEAST_TRUSTED = "heard"  # what a missing or unknown origin counts as
# Ends a spoken approval prompt. Never contains a wake word: if the echo canceller leaks
# her own voice, "Iris ... yes" would wake her or count as an answer.
APPROVE_HINT = "To approve, say my name, then yes."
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
DEVICE_NAME = "Iris"  # the Spotify Connect device name, used when its id is unknown
DEVICE_ID_OK = re.compile(r"[A-Za-z0-9_.-]{1,128}")
INSTRUCTIONS = (
    "This request came by voice from Harshit at his desk. Your reply is read aloud by text to speech, "
    "so answer in one to three short plain sentences: no markdown, lists, code, URLs or emoji. "
    "The input is a voice transcript from a desk microphone in a room where a TV may be on, so "
    "background speech can be merged into his words. Unless the text holds a clear request addressed "
    "to Iris, or answers a question you just asked, reply with exactly [IGNORE] and nothing else; "
    "if it does, act only on the part addressed to her. Iris is your name. Friday is another name he uses to call you, "
    "but you are still Iris, and you must never start a reply with the word Friday (your own voice could wake you). "
    "Just do routine things without asking: music and volume, timers, lookups, reading and checking "
    "(alerts, rooms, mail, calendar, logs, status), notes and drafts, opening apps, anything easy to undo. "
    "Ask first only for critical actions: deleting or overwriting data, anything hard or impossible to undo, "
    "restarting or stopping services or hosts, infrastructure, network, firewall, DNS or security changes, "
    "pushing, merging or deploying code, sending messages or mail to other people, and spending money. "
    "For those, say in one sentence what you are about to do and end your reply with exactly: Yes or no? "
    "Then do nothing until he answers; he answers yes or no, maybe in a full sentence. "
    "He may give several requests at once; each one runs separately and in parallel, so handle only this one. "
    "For long work, say you have started and that the result will be posted in the Iris voice notes room. "
    "For music use the Spotify tools and play on the Spotify Connect device {device} (the desk speaker) "
    "unless he names another device or something is already playing elsewhere. "
    "To play a specific song, search for it and start that track's URI; "
    "never just resume."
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
HISTORY_TTL_S = 900  # ... and only those from this recent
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


def device_id_file():
    """The file holding the desk speaker's Spotify Connect device id: env
    SOLOIST_DEVICE_ID_FILE, default ~/.local/share/soloist/.device_id."""
    path = (
        os.environ.get("SOLOIST_DEVICE_ID_FILE") or "~/.local/share/soloist/.device_id"
    )
    return pathlib.Path(path).expanduser()


def device_id():
    """The desk speaker's Spotify Connect device id from device_id_file(), or None when the
    file is missing or holds anything but one plain token. Read on each call, so an id
    that appears after the relay started is picked up. It is never logged."""
    try:
        text = device_id_file().read_text().strip()
    except OSError:
        return None
    return text if DEVICE_ID_OK.fullmatch(text) else None


def spotify_device():
    """How the Hermes instructions name the Spotify Connect device to play on."""
    dev = device_id()
    return f"with id {dev}" if dev else f"named {DEVICE_NAME}"


def instructions():
    """The Hermes instructions for one request."""
    return INSTRUCTIONS.replace("{device}", spotify_device())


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
    """What is read aloud: markup stripped, no sentence starting with the wake word "Friday"
    (if the echo canceller leaks her voice, "Friday, ..." would wake or interrupt her; it
    is read as "On Friday, ..."), and long replies cut to three sentences."""
    text = re.sub(r"[*_`#>\[\]]", "", text).strip()
    text = re.sub(r"(^|[.!?]\s+)(friday)\b", r"\1On \2", text, flags=re.IGNORECASE)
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


def question_asked(question):
    """A yes/no question has just been put to him: note when (the answer window and the
    lapse both run from here), and arm the mic (touch SPOOL/.arm) so his answer needs no
    wake word. This is the only thing that arms it. A question that was answered or lapsed
    while its prompt was being said is left alone."""
    if question["closed"]:
        return
    question["spoken_at"] = time.time()
    ARM.touch()


def post_messages(text, media):
    """The Matrix messages for one post: the text, then the recording if there is one."""
    return [text] + ([f"MEDIA:{media}"] if media else [])


class Voice:
    """Everything that makes sound or writes to the room. Hermes replies are spoken in
    request order, local replies (seq 0) right away, and never two at once; `active()`
    returns (seq, started) for runs still going. A reply that puts a yes/no question to
    him carries it (`question`); once it is spoken the mic is armed for his answer."""

    def __init__(self, active):
        self.active = active
        # Process-lifetime locks owned by this object: nothing to close or release.
        self._speech = threading.Lock()  # nosafe: SAFE401
        self._cv = threading.Condition()
        self._q = []  # (seq, text, question) waiting to be spoken; seq 0 = say now
        self._posts = queue.Queue()

    def start(self):
        threading.Thread(target=self._poster, daemon=True).start()
        threading.Thread(target=self._speaker, daemon=True).start()

    def say(self, text, seq=0, question=None):
        with self._cv:
            self._q.append((seq, text, question))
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
            # lowest request number first, first in first out among equals
            item = min(self._q, key=lambda it: it[0], default=None)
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
                self.speak(item[1], item[2])
        except Exception as e:  # noqa: BLE001  # the speaker thread must never die
            log(f"speaker error: {type(e).__name__}: {e}")
            time.sleep(0.3)  # no hot loop if the failure repeats

    def speak(self, text, question=None):
        text = speech_text(text)
        if not text:
            return
        if question is not None and question["closed"]:
            log("prompt skipped (its question is no longer open)")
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
        if question is not None:
            question_asked(question)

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
        while p.poll() is None:
            # he talked over her: stop, his words arrive as the next session
            if BARGE.exists():
                p.terminate()
                log("barge-in: stopped speaking")
                self.post("Iris (interrupted)")
                break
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


def session_origin(value, test=False):
    """The session's origin: "wake" (a wake phrase was in it), "follow" (follow-up window),
    "armed" (answer window opened by the relay's question) or "heard" (a short media command
    with no wake phrase). A missing or unknown value is treated as "heard", the most
    restricted: a spool file with no origin may be anything. The exception is a test file
    ("test": true, written by a person), where a missing origin means "wake" so the test
    tooling keeps working."""
    if value is None and test:
        return "wake"
    return value if value in ORIGINS else LEAST_TRUSTED


class Utterance(NamedTuple):
    """One voice session from the listener: his words, where they came from, and the
    files kept in voice-notes (the recording and the session's json)."""

    text: str
    origin: str = "wake"
    wav: pathlib.Path | None = None
    note: pathlib.Path | None = None

    def post_you(self, voice):
        """Post his words with the recording; `voice` is the Voice that posts."""
        wav = self.wav
        voice.post(
            f"You: {self.text}" if self.text else "You: (no words)",
            media=str(wav) if wav and wav.is_file() else None,
        )

    def discard(self, audio_only=False):
        """Delete the recording from voice-notes, and the json too unless audio_only."""
        for path in (self.wav,) if audio_only else (self.wav, self.note):
            if path and path.is_file():
                path.unlink(missing_ok=True)


def is_ignore(reply):
    """True when Hermes found the input was not meant for her."""
    return reply.strip().strip(".").upper() == "[IGNORE]"


def new_question(kind, run_id, session, prompt=""):
    """An open yes/no question: kind is "approval" (Hermes asked) or "confirm" (Iris asked).
    `prompt` is what is spoken to ask it again. `spoken_at` is set each time it has been
    said (nothing can answer it before, and its lapse runs from it); `closed` is set once
    it was answered or lapsed, so a prompt still waiting to be spoken is skipped."""
    return {
        "kind": kind,
        "run_id": run_id,
        "session": session,
        "prompt": prompt,
        "asked_at": time.time(),
        "spoken_at": None,
        "announced": False,
        "reasks": 0,
        "closed": False,
    }


class RunWatcher:
    """Follows one Hermes run to its end and hands the reply to the relay."""

    def __init__(self, relay, rid, session, test, seq):
        self.relay = relay
        self.rid = rid
        self.session = session
        self.test = test
        self.seq = seq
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
        """Nothing arrived for a second: say "on it" once the run is 6 s old."""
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
        self.relay.ask(
            new_question(
                "approval",
                self.rid,
                self.session,
                f"Hermes needs your approval to run: {what}. Yes or no? {APPROVE_HINT}",
            ),
            self.seq,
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
SPOTIFY_PLAYER = "spotify"  # the MPRIS player (by name prefix) playerctl prefers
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
    """The first of `names` starting with spotify, else None (playerctl's default)."""
    return next((n for n in names if n.startswith(SPOTIFY_PLAYER)), None)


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
    """The MPRIS path: `playerctl` on a spotify* player, else the default player."""

    def __init__(self, run):
        self.run = run  # Local.run_cmd: argv -> CompletedProcess

    def players(self):
        """(names playerctl lists, the one to control or None for playerctl's default):
        a spotify* player when there is one."""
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
        worked out from the volume before the step (a player can update MPRIS later than
        the command returns, so reading it back would give the old value), None if
        unreadable."""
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

    def dispatch(self, intent, req, started):
        self.spawn(lambda: self.run(intent, req, started))

    def run(self, intent, req, started):
        try:
            reply = getattr(self, "do_" + intent.handler)(intent)
        except Exception as e:  # noqa: BLE001  # a failed command is spoken, never fatal
            log(f"local {intent.name} failed: {type(e).__name__}: {e}")
            reply = failure_reply(e)
        if reply is DECLINE:
            log(f"local {intent.name} declined")
            self.relay.hand_to_hermes(req)
            return
        self.finish(req, reply)
        log(f"local {intent.name} ({(time.monotonic() - started) * 1000:.0f} ms)")

    def finish(self, req, reply):
        """The command ran: remember the exchange, post his words and the reply, and speak
        the reply. A local reply is spoken with seq 0 ("say now"), not a request number: it
        must not wait HOLD_S behind a slow Hermes run that started earlier, and the speaker
        still plays one item at a time, so it never overlaps another reply, only goes ahead
        of ones that are held back."""
        self.relay.record_local(req.text, reply or "(stopped talking)")
        req.post_you(self.relay.voice)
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


QUESTION_TAIL = re.compile(r"\s*yes or no\?\s*$", re.IGNORECASE)
REMINDER = "Sorry, was that a yes or a no, for my question?"


def reminder_for(question):
    """What is said to ask `question` again. An approval also says how to approve it: an
    "armed" yes does not answer one."""
    if question["kind"] == "approval":
        return f"{REMINDER} {APPROVE_HINT}"
    return REMINDER


def lapse_at(question):
    """When an unanswered question lapses as "no": YESNO_LAPSE_S after it was last said
    (a reminder says it again), or, while its prompt has not been said yet, YESNO_LAPSE_S
    plus one HOLD_S of grace after it was asked."""
    if question["spoken_at"] is not None:
        return question["spoken_at"] + YESNO_LAPSE_S
    return question["asked_at"] + YESNO_LAPSE_S + HOLD_S


def spoken_answer(text):
    """The answer in what he said: "yes", "no" or None. A music command ("stop the song")
    is never an answer, although "stop" alone is a no."""
    if iris_intents.heard_command(text):
        return None
    return classify_yes_no(text)


class Relay:
    """The relay's shared state (runs, queue, history, open questions) behind `lock`."""

    def __init__(self):
        # Process-lifetime lock owned by this object: nothing to close or release.
        self.lock = threading.Lock()  # nosafe: SAFE401
        # run_id -> {"session", "text", "seq", "started", "you"} for runs in progress;
        # "you" is the Utterance to post as "You:" when the run finishes, None if already posted
        self.runs = {}
        self.waiting = []  # Sessions waiting for a free slot, each with its origin
        self.skipped = set()  # spool files that could neither be handled nor moved
        self.history = []  # finished exchanges, oldest first: (time, his words, her reply)
        self.questions = []  # open yes/no questions, oldest first, see new_question()
        self.pending_yes = (
            None  # a "yes" in its grace window: {"q": question, "due": time}
        )
        self.seq = 0  # request order, for speaking replies in order
        self.voice = Voice(self.active_runs)
        self.local = Local(self)

    @property
    def yesno(self):
        """The oldest open question, or None. It is the only one that can be answered, and
        only once its prompt has been said, see `asked`."""
        return self.questions[0] if self.questions else None

    @property
    def asked(self):
        """The question a yes or no can answer now: the oldest open one when its prompt has
        been spoken, else None. A "yes" to a prompt he has not heard approves nothing."""
        q = self.yesno
        return q if q and q["spoken_at"] is not None else None

    def active_runs(self):
        with self.lock:
            return [(r["seq"], r["started"]) for r in self.runs.values()]

    def recent_history(self):
        """The conversation handed to a new run: OpenAI message dicts, oldest first, from
        exchanges at most HISTORY_TTL_S old, at most HISTORY_MAX messages. Each exchange
        is one user and one assistant message, always together (caller holds the lock)."""
        cutoff = time.time() - HISTORY_TTL_S
        messages = []
        for at, said, reply in self.history:
            if at >= cutoff:
                messages.append({"role": "user", "content": said})
                messages.append({"role": "assistant", "content": reply})
        return messages[-HISTORY_MAX:]

    def add_exchange(self, said, reply):
        """Remember one finished exchange (caller holds the lock)."""
        self.history.append((time.time(), said, reply))
        del self.history[: -(HISTORY_MAX // 2)]

    def request_body(self, text, session, test):
        """The /v1/runs body. A new request gets a fresh session plus the recent
        conversation; an answer to her own question goes back into the session that asked
        (session=...), which already holds that context."""
        body = {"input": text, "instructions": instructions()}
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
            body["conversation_history"] = self.recent_history()
        return body

    def start_run(self, req, session=None, test=False):
        """Start a Hermes run for the Utterance `req` in a worker thread (caller holds the
        lock). With `session` it answers her own question in the session that asked; his
        answer was posted when he gave it, so the run posts no "You:" of its own. A request
        with no wake phrase (heard, armed, unknown) never starts a run of its own: it may be
        the TV, so it is dropped here, whoever called."""
        if not test and session is None and req.origin not in WAKE_ORIGINS:
            self.drop(req, "no wake phrase, no run")
            return
        if not test and session is None and len(self.runs) >= MAX_PARALLEL:
            self.waiting.append(req)
            log(f"queued ({len(self.runs)} runs busy, origin {req.origin})")
            return
        body = self.request_body(req.text, session, test)
        rid = api("POST", "/v1/runs", body)["run_id"]
        seq = (
            0
            if test
            else self.register_run(rid, body["session_id"], req, session is None)
        )
        log(f"run {rid} ({len(self.runs)} in parallel)")
        watcher = RunWatcher(self, rid, body["session_id"], test, seq)
        threading.Thread(target=watcher.run, daemon=True).start()

    def register_run(self, rid, session, req, post_you=True):
        """Record a started run and his request; returns its order number."""
        self.seq += 1
        self.runs[rid] = {
            "session": session,
            "text": req.text,
            "seq": self.seq,
            "started": time.time(),
            "you": req if post_you else None,
        }
        return self.seq

    def finish_run(self, rid, session, reply, test, seq):
        """A run ended with `reply`: free its slot, then post and speak the reply. His
        words ("You:", with the recording) are posted now, just before it, and only for a
        reply that is not "[IGNORE]"; that one posts nothing and its recording goes."""
        with self.lock:
            run, question = self.record_reply(rid, session, reply, test)
        if test:  # test runs are silent: never spoken, never posted
            log(f"test reply: {reply[:200]}")
            return
        req = run.get("you")
        if is_ignore(reply):  # background audio, not meant for her
            log("ignored as background audio")
            if req:
                req.discard(audio_only=True)
            return
        if req:
            req.post_you(self.voice)
        self.voice.post(f"Iris: {reply}")
        if question is None:
            self.voice.say(reply, seq)
        elif question["announced"]:
            self.voice.say(reply, seq, question)
        else:  # another question is open: hers waits for its turn, see announce_head()
            self.voice.say(QUESTION_TAIL.sub("", reply), seq)

    def record_reply(self, rid, session, reply, test):
        """Caller holds the lock. Frees the run's slot and, for a real reply, adds the
        exchange to the history and queues the question the reply may end with. Returns
        the run's entry and that question (or None)."""
        run = self.runs.pop(rid, {})
        question = None
        if not test and not is_ignore(reply):
            if run.get("text") is not None:
                self.add_exchange(run["text"], reply)
            if reply.rstrip().lower().endswith("yes or no?"):
                question = new_question("confirm", rid, session, reply)
                self.add_question(question)
        self.drain_waiting()
        return run, question

    def drain_waiting(self):
        """Start waiting requests while a slot is free (caller holds the lock). A request
        that cannot be started is logged and dropped; the others still get their turn."""
        while self.waiting and len(self.runs) < MAX_PARALLEL:
            req = self.waiting.pop(0)
            try:
                self.start_run(req)
            except Exception as e:  # noqa: BLE001  # one bad request must not strand the rest
                log(f"queued request not started: {type(e).__name__}: {e}")

    # ---- yes/no questions ----

    def add_question(self, q):
        """Queue a yes/no question behind any open one (caller holds the lock); it never
        replaces one. True when it is the question to ask now (the caller speaks it, with
        the question attached); False when it waits its turn, see announce_head()."""
        self.questions.append(q)
        q["announced"] = self.questions[0] is q and not self.pending_yes
        return q["announced"]

    def ask(self, q, seq):
        """Put an approval question to him (from a run watcher): spoken at once when no
        other question is open, else when its turn comes."""
        with self.lock:
            now = self.add_question(q)
        if now:
            self.voice.say(q["prompt"], seq, q)

    def announce_head(self):
        """Speak the oldest question when it has not been asked yet, the next in line once
        the one before it was answered or lapsed (caller holds the lock). The mic is armed
        again when it has been said."""
        q = self.yesno
        if q is None or q["announced"] or self.pending_yes:
            return
        q["announced"] = True
        self.voice.say(f"Also, {q['prompt']}", 0, q)

    def answer_approval(self, run_id, choice):
        try:
            api("POST", f"/v1/runs/{run_id}/approval", {"choice": choice})
        except urllib.error.HTTPError as e:
            log(f"approval post failed: {e.code}")

    def expire_questions(self):
        """Questions left unanswered for YESNO_LAPSE_S lapse as "no" (caller holds the
        lock). Each runs on its own clock, see lapse_at(): from when it was last said, so a
        question asked late ("Also, ...") or asked again gets its full time. A lapsed
        question is closed, so a prompt of it still waiting to be spoken is skipped and
        arms nothing. Then the next in line is asked."""
        now = time.time()
        for q in [q for q in self.questions if now > lapse_at(q)]:
            self.questions.remove(q)  # first: a failing deny must not repeat every pass
            q["closed"] = True
            log("yes/no question lapsed (no)")
            if q["kind"] == "approval":
                self.answer_approval(q["run_id"], "deny")
        self.announce_head()

    def answer_question(self, ans):
        """Apply "yes" or "no" to the open question (caller holds the lock). A "no" counts
        at once; a "yes" only becomes pending, see flush_pending()."""
        q = self.questions.pop(0)
        q["closed"] = True  # a reminder of it still waiting to be spoken is skipped
        if ans == "yes":
            log(f"yes to {q['kind']}, waiting {YES_GRACE_S} s for a veto")
            self.pending_yes = {"q": q, "due": time.time() + YES_GRACE_S}
            return
        self.apply_answer(q, ans)

    def apply_answer(self, q, ans):
        """Deliver the final "yes" or "no" for question `q` (caller holds the lock), then
        ask the next question."""
        log(f"answer {ans} to {q['kind']}")
        try:
            if q["kind"] == "approval":
                self.answer_approval(q["run_id"], "once" if ans == "yes" else "deny")
            else:  # back into the session that asked, which holds that context
                self.start_run(
                    Utterance("Yes." if ans == "yes" else "No."), session=q["session"]
                )
        finally:
            self.announce_head()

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

    def housekeeping(self, step):
        """Run one serve-loop `step` under the lock. A failure is spoken, never fatal to
        the loop."""
        try:
            with self.lock:
                step()
        except Exception as e:  # noqa: BLE001  # the serve loop must not die; say so out loud
            log(f"error: {type(e).__name__}: {e}")
            self.voice.say("Sorry, something went wrong reaching Hermes.")

    def flush_pending(self):
        """Deliver a pending "yes" whose grace window has passed. Called by the serve loop,
        so nothing waits or sleeps for it."""
        self.housekeeping(self.deliver_due_yes)

    def lapse_questions(self):
        """Lapse the questions that stayed unanswered too long. Called on every pass of the
        serve loop, so an approval is denied in silence too."""
        self.housekeeping(self.expire_questions)

    # ---- sessions from iris-listen ----

    def record_local(self, text, reply):
        """A request handled locally goes into the history later Hermes runs get."""
        with self.lock:
            self.add_exchange(text, reply)

    def hand_to_hermes(self, req):
        """A local handler declined (called from its thread): start the Hermes run now. A
        session with no wake phrase may be the TV, so it is dropped instead."""
        if req.origin not in WAKE_ORIGINS:
            self.drop(req, "declined")
            return
        try:
            with self.lock:
                self.start_run(req)
        except Exception as e:  # noqa: BLE001  # same as take_job: say so out loud
            log(f"error: {type(e).__name__}: {e}")
            self.voice.say("Sorry, something went wrong reaching Hermes.")

    def drop(self, req, why="no media command"):
        """Forget a session with no wake phrase that was neither an answer nor a media
        command: nothing posted, spoken or remembered, its json and recording deleted. The
        log line carries no transcript."""
        log(f"{req.origin} session dropped ({why}, {len(req.text.split())} words)")
        req.discard()

    def try_local(self, req, test=False):
        """True when a plain command took the request (caller holds the lock). The handler
        runs in its own thread. A test session only logs what would have run: it must never
        touch the player. A session with no wake phrase takes only a music or volume
        command that holds a media word (iris_intents.heard_command); the rest of what
        iris_intents knows needs a wake or follow session."""
        started = time.monotonic()
        if req.origin not in WAKE_ORIGINS:
            intent = iris_intents.heard_command(req.text)
        else:
            intent = iris_intents.match(req.text, req.origin)
        if intent is None:
            return False
        if test:
            log(f"test: local {intent.name} would run do_{intent.handler}, not run")
        else:
            self.local.dispatch(intent, req, started)
        return True

    def new_input(self, req):
        """Anything that is not an answer, from a wake or follow session: a request of its
        own (caller holds the lock)."""
        words = re.sub(r"[^a-z ]", " ", req.text.lower()).split()
        if not words or all(w in FILLER for w in words):
            log(f"session skipped (filler only, {len(words)} words)")
            return
        q = self.asked  # never remind about a prompt that is still waiting to be spoken
        if q and q["reasks"] == 0:
            q["reasks"] = 1  # not an answer: handle it as input below, remind once
            self.voice.say(reminder_for(q), 0, q)
        log(f"session ({len(req.text)} chars)")
        if self.try_local(req):
            return
        self.start_run(req)  # its own run, in parallel with anything still going

    def handle_conversation(self, req):
        """A wake or follow session (caller holds the lock): an answer to the open
        question whenever it is a yes or no and the question has been spoken, else a
        request. A music command ("stop the song") is a request, never an answer."""
        ans = spoken_answer(req.text)
        if self.pending_yes and self.settle_pending(ans):
            req.post_you(self.voice)
        elif self.asked and ans:
            req.post_you(self.voice)
            self.answer_question(ans)
        else:
            self.new_input(req)

    def answers_open_question(self, req):
        """True when an "armed" session answered the open question (caller holds the
        lock): a short yes or no, at most ANSWER_WINDOW_S after the question was spoken.
        Only to a question of Iris's own ("confirm"). A Hermes approval needs a wake or
        follow session: an armed one might be the TV, and the approval lapses as a deny."""
        q = self.pending_yes["q"] if self.pending_yes else self.yesno
        ans = spoken_answer(req.text)
        if q is None or ans is None or len(req.text.split()) > ANSWER_MAX_WORDS:
            return False
        if q["kind"] != "confirm":
            return False
        if q["spoken_at"] is None or time.time() - q["spoken_at"] > ANSWER_WINDOW_S:
            return False
        req.post_you(self.voice)
        if self.pending_yes:
            self.settle_pending(ans)
        else:
            self.answer_question(ans)
        return True

    def handle_no_wake(self, req):
        """A heard or armed session (caller holds the lock). It may be the TV, so it acts
        only as the answer to a question just asked (armed) or as a media command; any
        other session is dropped."""
        if req.origin == "armed" and self.answers_open_question(req):
            return
        if not self.try_local(req):
            self.drop(req)

    def handle_test(self, req):
        """A test session: a plain command only logs, anything else is a silent test run."""
        log("test session")
        with self.lock:
            if self.try_local(req, test=True):
                return
            if req.origin not in WAKE_ORIGINS:
                log(f"test: {req.origin} session would be dropped")
            else:
                self.start_run(req, test=True)

    def on_session(self, text, wav, test=False, origin="wake", note=None):
        """Called for every finished voice session, as soon as it arrives. Never blocks on him.
        test=True (a spool file with "test": true, written by a person testing the relay, never
        by iris-listen) runs in its own iris-voice-test-<ms> session and is never posted or
        mixed into his. `origin` is the listener's tag, see session_origin(); `wav` and
        `note` are the session's recording and json in voice-notes. His words are posted to
        the room only once the session is handled, see Utterance.post_you()."""
        req = Utterance(text, origin, wav, note)
        if test:
            self.handle_test(req)
            return
        with self.lock:
            self.expire_questions()
            if origin in WAKE_ORIGINS:
                self.handle_conversation(req)
            else:
                self.handle_no_wake(req)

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
                origin=session_origin(data.get("origin"), test=bool(data.get("test"))),
                note=NOTES / j.name,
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

    def serve_once(self):
        """One pass of the serve loop: take the oldest spooled session, or wait a moment
        when there is none; then deliver a due "yes" and lapse questions that stayed
        unanswered, which happens in silence too."""
        jobs = [j for j in sorted(SPOOL.glob("*.json")) if j.name not in self.skipped]
        if jobs:
            self.take_job(jobs[0])
        else:
            time.sleep(0.3)
        self.flush_pending()
        self.lapse_questions()

    def serve(self):
        """Take spooled sessions, oldest first, forever."""
        while True:
            self.serve_once()


def main():
    api_key()  # fail at start, not on the first session, when the key or the room is missing
    room_id()
    SPOOL.mkdir(parents=True, exist_ok=True)
    NOTES.mkdir(parents=True, exist_ok=True)
    for stale in (SPEAKING, BARGE):  # left behind if the box lost power mid-reply
        stale.unlink(missing_ok=True)
    relay = Relay()
    relay.voice.start()
    found = (
        "found"
        if device_id()
        else f"missing, playing on the device named {DEVICE_NAME}"
    )
    log(f"relay up, spool {SPOOL}, speaker device id {found}")
    relay.serve()


if __name__ == "__main__":
    main()
