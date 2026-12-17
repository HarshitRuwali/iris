"""The shared parts of iris-notify: notices, the state file and where a notice goes.

A source (meetings, T3, the wraps, alerts) returns `Notice`s. `flush` decides for each one
whether it is spoken, posted to the personal Matrix room, posted to the work room or
dropped, and does it through the `Deps` it is given (the real ones in iris_notify_deps, fakes
in the tests). The routing rules are `route` and nothing else decides.

Routing, in this order:
  1. a work notice goes to the work room, or nowhere: never spoken (the relay posts every
     announcement to the personal room) and never to the personal room
  2. a notice that is not speakable (T3 results, the wraps), speaking switched off, quiet
     hours (QUIET_FROM to QUIET_TO) and an owner who is away: Matrix
  3. home: spoken. Unknown: spoken only if his voice or a command was seen in the last
     UNKNOWN_VOICE_S, else Matrix.
Spoken notices are at most one announcement per SPEAK_GAP_S: a burst is merged into one
announcement of at most 300 characters, and what is left waits. A notice held longer than
HOLD_S is posted to the owner target instead.
"""

import contextlib
import dataclasses
import fcntl
import importlib.util
import json
import os
import pathlib
import sys
import time

SPEAK, MATRIX, WORK, DROP = "speak", "matrix", "work", "drop"
_RELAY_MODULES = {}
SPEAKABLE_KINDS = frozenset({"meeting", "alert"})
ANNOUNCE_MAX_CHARS = 300  # the relay's limit for one announcement
PRESENCE_STALE_S = 6 * 3600  # a presence.json not re-checked this long is not believed
EXPIRE_S = 6 * 3600  # a Matrix post that kept failing is given up after this long
MAX_TRIES = 40


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)


def relay_module(name):
    """One of the relay's modules (iris_morning for the announce writer, iris_work for the
    work rules), so there is one copy of each. It sits beside this file once installed
    (`install.sh notify` copies it to ~/.local/bin), else in the relay's folder of a
    checkout. Loaded once. Raises ImportError when it is in neither place."""
    if name not in _RELAY_MODULES:
        here = pathlib.Path(__file__).resolve().parent
        for folder in (here, here.parent / "iris-voice-relay"):
            path = folder / f"{name}.py"
            if path.is_file():
                spec = importlib.util.spec_from_file_location(name, path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                _RELAY_MODULES[name] = module
                break
        else:
            raise ImportError(
                f"{name}.py is not beside iris-notify or in the relay folder"
            )
    return _RELAY_MODULES[name]


@dataclasses.dataclass
class Notice:
    """One thing to tell him. `work` notices are never spoken and never reach the
    personal room."""

    kind: str
    text: str
    key: str = ""
    work: bool = False
    created: float = 0.0
    tries: int = 0

    @property
    def speakable(self):
        return self.kind in SPEAKABLE_KINDS

    def to_dict(self):
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data):
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in names})


# ---- the state file ----------------------------------------------------------------------


class State:
    """notify-state.json: one dict, one section per source plus the outbox. Written through
    a 0600 temporary file and a rename."""

    def __init__(self, path, data=None):
        self.path = pathlib.Path(path)
        self.data = data if data is not None else self.read()

    def read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def section(self, name):
        found = self.data.get(name)
        if not isinstance(found, dict):
            found = self.data[name] = {}
        return found

    @property
    def queue(self):
        found = self.data.get("queue")
        if not isinstance(found, list):
            found = self.data["queue"] = []
        return found

    def copy(self):
        return State(self.path, json.loads(json.dumps(self.data)))

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.unlink(missing_ok=True)
        tmp.touch(mode=0o600)
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(self.data, indent=1, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)


@contextlib.contextmanager
def locked(lock_file):
    """An exclusive lock so two ticks never interleave. Yields False when it is held."""
    lock_file = pathlib.Path(lock_file)
    lock_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(lock_file, "w", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


# ---- the routing rules -------------------------------------------------------------------


def in_quiet(local, start, end):
    """True when the local time of day is within [start, end), which may cross midnight.
    `start` and `end` are (hour, minute)."""
    now = (local.hour, local.minute)
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end


def presence_of(raw, now):
    """(state, last_voice) from the parsed presence.json: "home", "away" or "unknown".
    A file that is missing, unreadable or not re-checked for PRESENCE_STALE_S is "unknown",
    so a dead presence timer can neither keep the room quiet nor claim he is home."""
    try:
        state, checked = raw["state"], float(raw["checked"])
    except (KeyError, TypeError, ValueError):
        return "unknown", None
    try:
        voice = float(raw["last_voice"]) if raw.get("last_voice") else None
    except (TypeError, ValueError):
        voice = None
    if now - checked > PRESENCE_STALE_S or state not in ("home", "away"):
        return "unknown", voice
    return state, voice


def route(notice, cfg, presence, voice, now, local):
    """(target, reason) for one notice: SPEAK, MATRIX or WORK. Pure."""
    if notice.work:
        return WORK, "work content"
    if not notice.speakable:
        return MATRIX, "Matrix-only kind"
    if not cfg.speak:
        return MATRIX, "speaking is off"
    if in_quiet(local, cfg.quiet_from, cfg.quiet_to):
        return MATRIX, "quiet hours"
    if presence == "home":
        return SPEAK, "home"
    if presence == "away":
        return MATRIX, "away"
    if voice is not None and now - voice <= cfg.unknown_voice_s:
        return SPEAK, "unknown, his voice was heard recently"
    return MATRIX, "unknown, no recent voice"


def sentence(text):
    text = " ".join(text.split())
    return text if text[-1:] in ".!?" else text + "."


def merge_spoken(texts, limit=ANNOUNCE_MAX_CHARS):
    """(announcement, used): the first `used` texts joined as sentences into at most `limit`
    characters. A first text that is too long on its own is cut at a word."""
    parts = []
    for text in texts:
        candidate = " ".join([*parts, sentence(text)])
        if len(candidate) > limit:
            break
        parts.append(sentence(text))
    if not parts and texts:
        cut = sentence(texts[0])[: limit - 1].rsplit(" ", 1)[0]
        return cut.rstrip(".,;:") + ".", 1
    return " ".join(parts), len(parts)


# ---- delivery ----------------------------------------------------------------------------


def post(notice, target, cfg, deps):
    """Post a notice: to the work room for WORK (a Matrix room), else to the owner target
    (IRIS_OWNER_TARGET, `push` by default; `matrix` is the voice notes room, else the home
    room). True when it was sent or is deliberately sent nowhere (a work notice with no
    work room)."""
    if target == WORK:
        room = deps.work_room()
        if not room:
            log(f"work notice ({notice.kind}) dropped: no work room")
            return True
        return deps.matrix(f"matrix:{room}", notice.text)
    if cfg.owner_target != "matrix":
        return deps.matrix(cfg.owner_target, notice.text)
    room = deps.notes_room()
    return deps.matrix(f"matrix:{room}" if room else "matrix", notice.text)


def flush(state, new, cfg, deps):
    """Add `new` to the outbox and deliver what can be delivered now. Returns a list of
    (action, kind, reason) lines for status and tests."""
    now = deps.clock.now()
    local = deps.clock.local()
    for notice in new:
        notice.created = notice.created or now
        state.queue.append(notice.to_dict())
    presence, voice = presence_of(deps.presence(), now)
    out, keep, spoken = [], [], []
    for raw in state.queue:
        notice = Notice.from_dict(raw)
        target, why = route(notice, cfg, presence, voice, now, local)
        if target == SPEAK:
            spoken.append(notice)
            continue
        if deliver(notice, target, why, now, cfg, deps, out):
            continue
        keep.append(notice)
    leftover = speak_batch(spoken, state, now, cfg, deps, out)
    state.data["queue"] = [n.to_dict() for n in [*keep, *leftover]]
    return out


def deliver(notice, target, why, now, cfg, deps, out):
    """Post one notice. True when it is finished (sent, or given up on), False to retry."""
    if post(notice, target, cfg, deps):
        out.append((target, notice.kind, why))
        return True
    notice.tries += 1
    if now - notice.created > EXPIRE_S or notice.tries >= MAX_TRIES:
        log(f"giving up on a {notice.kind} notice after {notice.tries} failed posts")
        out.append((DROP, notice.kind, "the Matrix post kept failing"))
        return True
    out.append(("retry", notice.kind, "the Matrix post failed"))
    return False


def post_if_held(notice, now, cfg, deps, out):
    """True when a notice that waited past HOLD_S was posted to the owner target instead; otherwise
    it keeps waiting for the gap to end."""
    held = now - notice.created > cfg.hold_s
    if held and deliver(notice, MATRIX, "held too long", now, cfg, deps, out):
        return True
    out.append(("hold", notice.kind, "one announcement per gap"))
    return False


def speak_batch(spoken, state, now, cfg, deps, out):
    """Say the notices that are to be spoken, merged into one announcement, once the gap
    since the last one is over. Returns the ones that must wait. A notice held past HOLD_S
    is posted to the owner target instead."""
    if not spoken:
        return []
    last = state.data.get("last_spoken", 0)
    if now - last < cfg.speak_gap_s:
        return [n for n in spoken if not post_if_held(n, now, cfg, deps, out)]
    text, used = merge_spoken([n.text for n in spoken])
    if not deps.speak(text):
        out.append(("retry", spoken[0].kind, "the spool write failed"))
        return spoken
    state.data["last_spoken"] = now
    for notice in spoken[:used]:
        out.append((SPEAK, notice.kind, "spoken"))
    return spoken[used:]
