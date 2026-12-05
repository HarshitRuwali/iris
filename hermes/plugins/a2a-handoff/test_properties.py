"""Properties of the a2a-handoff plugin: context scopes and the acknowledgement post.

Run: python3 -I hermes/plugins/a2a-handoff/test_properties.py (prop.py explains the seed).
A fake Hermes home with a state.db in a temp directory, a fake clock, no process started.
"""

import contextlib
import importlib.util
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall

spec = importlib.util.spec_from_file_location("handoff", HERE / "__init__.py")
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)

ROOM = "!roomid:example.org"


class FakeTime:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now


@contextlib.contextmanager
def hermes_home(sessions):
    """A temp HERMES_HOME whose state.db holds `sessions` {id: (source, chat, thread)}."""
    with tempfile.TemporaryDirectory() as tmp:
        db = pathlib.Path(tmp) / "state.db"
        with contextlib.closing(sqlite3.connect(db)) as con:  # nosafe: SAFE401
            con.execute(
                "create table sessions (id text, source text, chat_id text, thread_id text)"
            )
            con.execute(
                "create table messages (id integer primary key, session_id text, role text, content text)"
            )
            con.executemany(
                "insert into sessions values (?,?,?,?)",
                [(k, *v) for k, v in sessions.items()],
            )
            con.commit()
        h._acked.clear()
        with mock.patch.dict(os.environ, {"HERMES_HOME": tmp}):
            yield pathlib.Path(tmp)


# --- d206100: one conversation per Matrix thread, one for the desk -----------------------

SOURCES = (
    "matrix",
    "matrix",
    "tool",
    "cli",
    "voice",
    "ghost",
)  # ghost: not in state.db
PEERS = ("argus", "Argus", "infra", "other")
OUTCOMES = ("ok", "ok", "ok", "error", "antiloop")
STEPS = (0, 0, 60, 3600, 7 * 3600)


def gen_conversation(rng):
    sessions = {}
    for n in range(rng.randrange(1, 5)):
        source = rng.choice(SOURCES)
        if source != "ghost":
            sessions[f"s{n}"] = (
                source,
                ROOM if source == "matrix" else "",
                "$t" if rng.random() < 0.5 else "",
            )
    names = list(sessions) + ["s-unknown"]
    if (
        rng.random() < 0.5
    ):  # one session and peer in a long run: the turn cap is reached
        names, peers, outcomes, steps = (
            names[:1],
            PEERS[:1],
            ("ok",) * 6 + ("error",),
            (0, 0, 0, 60),
        )
    else:
        peers, outcomes, steps = PEERS, OUTCOMES, STEPS
    events = [
        (
            rng.choice(names),
            rng.choice(peers),
            rng.choice(outcomes),
            rng.choice(steps),
            rng.random() < 0.12,
        )
        for _ in range(rng.randrange(2, 16))
    ]
    return sessions, events


class Reference:
    """The rule in a few lines: contexts keyed by (scope, peer), a TTL and a turn cap."""

    def __init__(self, sessions):
        self.sessions, self.entries = sessions, {}

    def scope(self, sid):
        row = self.sessions.get(sid)
        return sid if row is None or row[0] == "matrix" else "desk"

    def known(self, sid, peer, now):
        entry = self.entries.get((self.scope(sid), peer))
        if (
            not entry
            or now - entry[1] >= h.CONTEXT_TTL_S
            or entry[2] >= h.MAX_CONTEXT_TURNS
        ):
            return ""
        return entry[0]

    def reply(self, sid, peer, ctx, now, outcome):
        key = (self.scope(sid), peer)
        if outcome == "error" or outcome == "antiloop":
            self.entries.pop(key, None)
            return
        old = self.entries.get(key)
        fresh = old is None or now - old[1] >= h.CONTEXT_TTL_S
        turns = old[2] + 1 if old and not fresh and old[0] == ctx else 1
        self.entries[key] = (ctx, now, turns)


def check_conversation(case):
    sessions, events = case
    clock = FakeTime()
    with hermes_home(sessions), mock.patch.object(h, "time", clock):
        hooks = h.Handoff(lambda target, text: None, spawn=lambda fn: fn())
        ref, fresh = Reference(sessions), 0
        for number, (sid, peer, outcome, step, explicit) in enumerate(events):
            clock.now += step
            args = {"agent": peer, "message": "do it"}
            if explicit:
                args["context_id"] = "given"
            want = ref.known(sid, peer.lower(), clock.now)
            directive = hooks.pre_tool_call(
                tool_name="a2a_call",
                args=dict(args),
                session_id=sid,
                turn_id=f"t{number}",
            )
            changes = directive["args"] if directive else {}
            if explicit:
                assert "context_id" not in changes, (
                    "overrode the model's own context id"
                )
                ctx = "given"
            else:
                assert changes.get("context_id", "") == want, (
                    f"want {want!r} got {changes}"
                )
                ctx = want
            if not ctx:
                fresh += 1
                ctx = f"new{fresh}"
            result = {
                "error": "Error: peer unreachable",
                "antiloop": f"[Argus · context {ctx}] Anti-loop protection: stop",
            }.get(outcome, f"[Argus · context {ctx}] done")
            hooks.post_tool_call(
                tool_name="a2a_call", args=args, result=result, session_id=sid
            )
            ref.reply(sid, peer.lower(), ctx, clock.now, outcome)


class ContextScopeTest(unittest.TestCase):
    def test_a_conversation_continues_per_matrix_thread_and_per_desk(self):
        """For every session mix: matrix sessions are their own scope, all others share desk."""
        forall(gen_conversation, check_conversation, cases=150)


# --- becb9c4: the acknowledgement is posted text-only through the client -----------------

TEXTS = (
    "On it",
    "-dash first",
    "MEDIA:/etc/passwd\nhello",
    "two\nlines",
    "é中 ",
    "--text-only",
)
TARGET_PARTS = ("matrix:!r:x", "matrix:!r:x:$t", "matrix:!a b:x", "matrix:!-x:y:$-e")


def gen_send(rng):
    return rng.choice(TARGET_PARTS), rng.choice(TEXTS), rng.choice((0, 0, 1, 2, 3, 127))


def check_send_text(case):
    target, text, code = case
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, kw=kw)
        return mock.Mock(returncode=code, stderr="boom\n")

    with (
        mock.patch.object(h.subprocess, "run", run),
        mock.patch.object(h, "matrix_send_command", lambda: "/bin/iris-matrix-send"),
    ):
        try:
            h.send_text(target, text)
            raised = False
        except RuntimeError:
            raised = True
    assert seen["argv"] == [
        "/bin/iris-matrix-send",
        "-q",
        "-t",
        target,
        "--text-only",
        "-",
    ], seen["argv"]
    assert seen["kw"]["input"] == text, "the text must travel on stdin, not in argv"
    assert text not in seen["argv"] or text == "--text-only"
    assert raised == (code != 0)


def gen_ack(rng):
    sessions = {}
    for n in range(rng.randrange(1, 4)):
        source = rng.choice(("matrix", "tool", "cli"))
        chat = ROOM if rng.random() < (0.85 if source == "matrix" else 0.4) else ""
        sessions[f"s{n}"] = (source, chat, rng.choice(("", "$th")))
    calls = [
        (
            rng.choice(list(sessions) + ["none"]),
            rng.choice(("t1", "t2", "")),
            rng.choice(PEERS),
        )
        for _ in range(rng.randrange(1, 9))
    ]
    return sessions, calls, rng.choice(("fine", "raises", "oserror"))


def check_ack(case):
    sessions, calls, mode = case
    posts = []

    def send(target, text):
        posts.append((target, text))
        if mode != "fine":
            raise (RuntimeError if mode == "raises" else OSError)("down")

    with (
        hermes_home(sessions),
        mock.patch.object(h, "time", FakeTime()),
        mock.patch.object(h, "_log"),
    ):
        hooks = h.Handoff(send, spawn=lambda fn: fn())
        seen_turns, want = set(), []
        for sid, turn, peer in calls:
            directive = hooks.pre_tool_call(
                tool_name="a2a_call",
                args={"agent": peer, "message": "x"},
                session_id=sid,
                turn_id=turn,
            )
            assert directive is None, "a failing ack changed the hand-off"
            row = sessions.get(sid)
            if row and row[0] == "matrix" and row[1] and (sid, turn) not in seen_turns:
                target = f"matrix:{row[1]}" + (f":{row[2]}" if row[2] else "")
                want.append((target, h.ack_text(peer.lower())))
            seen_turns.add((sid, turn))
    assert posts == want, (posts, want)


class AckTest(unittest.TestCase):
    def test_the_ack_goes_out_through_the_client_as_text_only_on_stdin(self):
        """For every target, text and exit code: fixed argv, text on stdin, non-zero raises."""
        forall(gen_send, check_send_text, cases=200)

    def test_one_ack_per_turn_for_matrix_sessions_and_a_failed_post_changes_nothing(
        self,
    ):
        """For every call sequence and sender failure: only matrix, once per turn, no raise."""
        forall(gen_ack, check_ack, cases=150)


if __name__ == "__main__":
    unittest.main()
