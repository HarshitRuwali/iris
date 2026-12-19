"""Fakes for the iris-notify tests: the clock, presence, the spool, Matrix, iris-mail, the
T3 digest and the journal. Nothing here touches the live data directory, the voice spool,
the gateway's Matrix socket or iris-mail: every file lives in a temporary directory."""

import datetime
import json
import os
import pathlib
import shutil
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
# The latency percentiles come from the relay's iris_latency.py, installed beside the
# notifier on the box. In a checkout it is the sibling program's folder.
os.environ.setdefault(
    "IRIS_NOTIFY_LATENCY_DIR", str(HERE.parent.parent / "iris-voice-relay")
)
# Whatever a test forgets to fake must not reach the live gateway socket.
os.environ["HERMES_MATRIX_OUTBOX"] = "/nonexistent/iris-notify-test.sock"

# The owner's always-work terms, a made-up organisation in a temporary file (never the real one).
SITE_TERMS = pathlib.Path(tempfile.mkdtemp(prefix="iris-notify-site-")) / "work-terms"
SITE_TERMS.write_text("acmecorp\n")
os.environ["IRIS_SITE_WORK_TERMS"] = str(SITE_TERMS)

import iris_notify_config as config
import iris_notify_core as core

LOCAL = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
NOTES_ROOM = "!notes:example.org"
WORK_ROOM = "!work:example.org"


def at(text):
    """A local (LOCAL) datetime from "YYYY-MM-DD HH:MM[:SS]"."""
    fmt = "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M"
    return datetime.datetime.strptime(text, fmt).replace(tzinfo=LOCAL)


class FakeClock:
    def __init__(self, when="2026-11-27 12:00"):
        self.when = at(when)

    def now(self):
        return self.when.timestamp()

    def local(self, ts=None):
        return self.when if ts is None else datetime.datetime.fromtimestamp(ts, LOCAL)

    def set(self, when):
        self.when = at(when)

    def advance(self, seconds):
        self.when += datetime.timedelta(seconds=seconds)


class FakeDeps:
    """The Deps of iris_notify_deps, recording what the notifier does."""

    def __init__(self, when="2026-11-27 12:00"):
        self.clock = FakeClock(when)
        self.presence_data = {}
        self.spoken = []
        self.posts = []  # (target, text)
        self.matrix_ok = True
        self.speak_ok = True
        self.notes = NOTES_ROOM
        self.work = WORK_ROOM
        self.mail_result = (1, "", "iris-mail: error: not authorised yet")
        self.mail_calls = []
        self.digest_data = None
        self.terms = []
        self.terms_dir = pathlib.Path(tempfile.mkdtemp(prefix="iris-test-terms-"))
        self.journals = {}  # unit -> text, or None for "journalctl failed"
        self.journal_calls = []
        self.speaker_answer = ("ok", "")  # what the speaker check says: (verdict, text)

    def speaker(self):
        return self.speaker_answer

    # presence ---------------------------------------------------------------------
    def set_presence(self, state, checked_ago=0, voice_ago=None):
        now = self.clock.now()
        self.presence_data = {"state": state, "checked": now - checked_ago}
        if voice_ago is not None:
            self.presence_data["last_voice"] = now - voice_ago

    def presence(self):
        return self.presence_data

    # outputs ----------------------------------------------------------------------
    def speak(self, text):
        if self.speak_ok:
            self.spoken.append(text)
        return self.speak_ok

    def matrix(self, target, text):
        if self.matrix_ok:
            self.posts.append((target, text))
        return self.matrix_ok

    def notes_room(self):
        return self.notes

    def work_room(self):
        return None if self.work in (None, self.notes) else self.work

    def personal_posts(self):
        return [t for target, t in self.posts if target != f"matrix:{WORK_ROOM}"]

    def work_posts(self):
        return [t for target, t in self.posts if target == f"matrix:{WORK_ROOM}"]

    # inputs -----------------------------------------------------------------------
    def mail(self, args):
        self.mail_calls.append(list(args))
        return self.mail_result

    def digest(self):
        return self.digest_data

    def work_pattern(self):
        """The compiled work terms of `self.terms`, by the relay's own rules (iris_work)."""
        path = self.terms_dir / "work-terms.json"
        path.write_text(json.dumps({"terms": self.terms}))
        return core.relay_module("iris_work").work_terms_regex(
            path, {"mtime": False, "regex": None}, lambda _text: None
        )

    def journal(self, unit, since, grep):
        self.journal_calls.append((unit, since, grep))
        return self.journals.get(unit, "")


class Sandbox:
    """A temporary data directory, a Config on it and a State file inside it."""

    def __init__(self, env=None):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="iris-test-notify-"))
        base = {
            "IRIS_DATA_DIR": str(self.dir),
            "IRIS_NOTIFY_LATENCY_DIR": os.environ["IRIS_NOTIFY_LATENCY_DIR"],
        }
        self.cfg = config.Config({**base, **(env or {})}, home=self.dir)
        self.state = core.State(self.cfg.state_file)

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def meeting_json(*events):
    """What `iris-mail calendar upcoming --json` prints for the given events, each a
    (id, start ISO, title) or a dict."""
    import json

    out = []
    for event in events:
        if isinstance(event, dict):
            out.append(event)
            continue
        ident, start, title = event
        out.append(
            {
                "account": "personal",
                "id": ident,
                "start": start,
                "end": start,
                "all_day": False,
                "title": title,
                "location": "",
            }
        )
    return json.dumps(
        {"accounts": ["personal"], "events": out, "notes": [], "errors": []}
    )


def digest(*envs):
    """A t3-digest dict. Each env is (label, work, [(project, threads)]) and a thread is
    (id, title, state) or (id, title, state, updated_at)."""
    return {
        "generated_at": "2026-11-27T09:30:22Z",
        "environments": [
            {
                "label": label,
                "work": work,
                "reachable": True,
                "projects": [
                    {
                        "title": project,
                        "threads": [
                            {
                                "id": tid,
                                "title": title,
                                "state": state,
                                "updated_at": (rest or ["2026-11-27T09:00:00Z"])[0],
                            }
                            for tid, title, state, *rest in threads
                        ],
                    }
                    for project, threads in projects
                ],
            }
            for label, work, projects in envs
        ],
    }
