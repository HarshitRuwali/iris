"""What iris-notify touches outside itself, in one place so the tests can fake all of it.

`Deps` holds the clock, the presence file, the voice spool, the Matrix post (always
iris-matrix-send, never `hermes send`), the two Matrix room ids, iris-mail, the T3 digest, the work terms
and the journal. `real(cfg)` builds the real ones; `DryDeps` wraps them so a dry run prints what
would happen and changes nothing.
"""

import datetime
import json
import pathlib
import re
import subprocess
import time

from iris_notify_core import ANNOUNCE_MAX_CHARS, log, relay_module

MATRIX_TIMEOUT_S = 130
MAIL_TIMEOUT_S = 60
JOURNAL_TIMEOUT_S = 40
SPEAKER_TIMEOUT_S = 5
ROOM_ID = re.compile(r"![\w.=+/-]+(:[\w.-]+(:\d+)?)?")


class RealClock:
    def now(self):
        return time.time()

    def local(self, ts=None):
        return datetime.datetime.fromtimestamp(
            self.now() if ts is None else ts
        ).astimezone()


def read_json(path):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def room_from_file(path):
    """The room id on the first line of `path`, or None when it is missing or not an id."""
    try:
        line = pathlib.Path(path).read_text(encoding="utf-8").strip().splitlines()[0]
    except (OSError, IndexError):
        return None
    return line.strip() if ROOM_ID.fullmatch(line.strip()) else None


class Deps:
    """The real things. Every method answers a failure with a value, never an exception."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.clock = RealClock()
        self.work_cache = {"mtime": False, "regex": None}

    def presence(self):
        data = read_json(self.cfg.presence_file)
        return data if isinstance(data, dict) else {}

    def speak(self, text):
        if not text.strip() or len(text) > ANNOUNCE_MAX_CHARS:
            log("not spoken: empty or over the announcement limit")
            return False
        try:
            # The morning brief's writer: a spool file is published with a hard link and
            # never replaces one another writer made.
            path = relay_module("iris_morning").write_announce(self.cfg.spool, text)
        except (OSError, ImportError) as err:
            log(f"spool write failed: {err}")
            return False
        log(f"announcement written: {path.name} ({len(text)} chars)")
        return True

    def matrix(self, target, text):
        """Post through iris-matrix-send. True when it was sent or queued by the gateway for a
        retry (the homeserver is unreachable; the client exits 0 with a `queued:` line)."""
        try:
            # The text goes on stdin, never in argv, so it cannot be read as an option, and
            # it is posted as it is: a MEDIA: tag inside it uploads nothing (--text-only).
            done = subprocess.run(
                [self.cfg.matrix_bin, "-q", "--to", target, "--text-only", "-"],
                input=text,
                text=True,
                timeout=MATRIX_TIMEOUT_S,
                check=False,
                capture_output=True,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            log(f"matrix post failed: {type(err).__name__}")
            return False
        if done.returncode != 0:
            log(f"matrix post failed: iris-matrix-send exited {done.returncode}")
        elif done.stderr.startswith("queued:"):
            log("matrix post queued by the gateway for a retry")
        return done.returncode == 0

    def notes_room(self):
        return room_from_file(self.cfg.data / "voice-notes-room")

    def work_room(self):
        """The work room, or None: no file, an empty one, or one that names the personal
        room (the relay's rule for the same file)."""
        room = room_from_file(self.cfg.data / "work-room")
        return None if room is None or room == self.notes_room() else room

    def mail(self, args):
        """(returncode, stdout, stderr) of iris-mail, (127, "", reason) when it cannot run."""
        try:
            done = subprocess.run(
                [self.cfg.mail_bin, *args],
                stdin=subprocess.DEVNULL,
                timeout=MAIL_TIMEOUT_S,
                check=False,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.TimeoutExpired) as err:
            return 127, "", f"iris-mail could not run: {type(err).__name__}"
        return done.returncode, done.stdout, done.stderr

    def digest(self):
        data = read_json(self.cfg.digest_file)
        return data if isinstance(data, dict) else None

    def work_pattern(self):
        """The compiled work terms, by the relay's rules (iris_work): the owner's site
        file (IRIS_SITE_WORK_TERMS) and work-terms.json, read again when either changes."""
        return relay_module("iris_work").work_terms_regex(
            self.cfg.work_terms_file, self.work_cache, log
        )

    def speaker(self):
        """(verdict, text) of the desk speaker by the relay's reader (iris_speaker): verdict
        "ok", "silent", "risk" (audible now, silent at a lower sink volume) or "unknown" (it
        could not be read, which includes the module being absent). The text names what is wrong
        and the fix. Read only."""
        try:
            reader = relay_module("iris_speaker")
            found = reader.diagnose(self.cfg.sink, timeout=SPEAKER_TIMEOUT_S)
        except (ImportError, OSError, ValueError) as err:
            log(f"speaker check failed: {type(err).__name__}: {err}")
            return "unknown", ""
        return found.state, reader.describe_problems(
            found.problems
        ) if found.problems else ""

    def journal(self, unit, since, grep):
        """The unit's user journal since `since` ("YYYY-MM-DD HH:MM:SS", local time) with
        lines matching `grep`, as short-iso text. None when journalctl fails."""
        cmd = [
            self.cfg.journalctl,
            "--user",
            "-u",
            unit,
            "--since",
            since,
            "-o",
            "short-iso",
            "--no-pager",
            "-g",
            grep,
        ]
        try:
            done = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                timeout=JOURNAL_TIMEOUT_S,
                check=False,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        # journalctl --grep exits 1 when nothing matched: that is an empty answer
        if done.returncode not in (0, 1):
            return None
        return done.stdout


class DryDeps:
    """Wraps real deps for a dry run: reads go through, the two outputs are printed."""

    def __init__(self, real, out=print):
        self.real = real
        self.out = out

    def __getattr__(self, name):
        return getattr(self.real, name)

    def speak(self, text):
        self.out(f"  would speak: {text}")
        return True

    def matrix(self, target, text):
        work = self.real.work_room()
        where = (
            "the work room"
            if work and target == f"matrix:{work}"
            else "the personal room"
        )
        first, *rest = text.splitlines() or [""]
        self.out(f"  would post to {where}: {first}")
        for line in rest:
            self.out(f"      {line}")
        return True
