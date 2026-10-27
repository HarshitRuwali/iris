"""Run: python3 -I hermes/plugins/a2a-handoff/test_handoff.py (from the repo root)."""

import contextlib
import importlib.util
import json
import os
import pathlib
import sqlite3
import tempfile
import time

spec = importlib.util.spec_from_file_location(
    "handoff", pathlib.Path(__file__).with_name("__init__.py")
)
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)

ROOM = "!fjDieFtQnkdODWmSxd:matrix.example.org"
THREAD = "$KRl2by-CZLSQU3YG3zBeBzn8yZHZ9EjYOXFkZkMxtJo"
ALERT = (
    "grafana-alerts: #### RESOLVED: Load Average High Status: resolved | Severity: warning * Load "
    "Average High on main-server value: A=1.995 silence: <https://monitor.example.org/alerting/silence/new"
    "?alertmanager=grafana&matcher=__alert_rule_uid__%3Dfleet-load-high&matcher=host%3Dmain-server"
    "&matcher=severity%3Dwarning&orgId=1>"
)
OTHER_ALERT = ALERT.replace("fleet-load-high", "fleet-disk-high").replace(
    "main-server", "ubuntu-dev"
)
FIRST = (
    "[Room conversation before this thread started]\n" + OTHER_ALERT + "\n\n"
    "[Thread context (messages in this thread you have not seen)]\n" + ALERT + "\n\n"
    "[New message]\n[harshit] disable this alert"
)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def home():
    d = pathlib.Path(tempfile.mkdtemp(prefix="a2a-handoff-test-"))
    os.environ["HERMES_HOME"] = str(d)
    # closing() closes the connection on every exit path.
    with contextlib.closing(sqlite3.connect(d / "state.db")) as con:  # nosafe: SAFE401
        fill(con)
    h._acked.clear()
    return d


def fill(con):
    con.execute(
        "create table sessions (id text, source text, chat_id text, thread_id text)"
    )
    con.execute(
        "create table messages (id integer primary key, session_id text, role text, content text)"
    )
    rows = [
        ("thread", "matrix", ROOM, THREAD, FIRST),
        ("dm", "matrix", ROOM, None, "[harshit] free up the disk"),
        ("voice", "api_server", "iris-voice-session", None, "pause the music"),
        ("voice2", "api_server", "iris-voice-later", None, "tell Argus to go ahead"),
        ("helper", "cli", None, None, "wait for the fleet update"),
    ]
    for sid, src, chat, thread, first in rows:
        con.execute("insert into sessions values (?,?,?,?)", (sid, src, chat, thread))
        con.execute(
            "insert into messages (session_id, role, content) values (?,?,?)",
            (sid, "user", first),
        )
    con.commit()


class Sent(list):
    def __call__(self, tool, args):
        self.append((tool, args))
        return "{}"


def new():
    sent = Sent()
    return h.Handoff(sent, spawn=lambda fn: fn()), sent


def call(hooks, session, turn, message="Disable fleet-load-high", **extra):
    args = {"agent": "infra", "message": message, **extra}
    return args, hooks.pre_tool_call(
        tool_name="a2a_call", args=args, session_id=session, turn_id=turn
    )


def reply(hooks, session, ctx, state="completed", agent="infra"):
    hooks.post_tool_call(
        tool_name="a2a_call",
        args={"agent": agent, "message": "x"},
        result=f"[{agent} · context {ctx} · {state}]\nDone.",
        session_id=session,
    )


def test_first_handoff_carries_the_alert_and_acks_the_thread():
    home()
    hooks, sent = new()
    _, out = call(hooks, "thread", "t1")
    check(out and out["action"] == "modify", f"{out}")
    msg = out["args"]["message"]
    check(msg.startswith("Disable fleet-load-high\n\n" + h.ALERT_LINE), msg)
    check("rule uid fleet-load-high, host main-server, severity warning" in msg, msg)
    check(
        "fleet-disk-high" not in msg,
        "took the room conversation's alert, not the thread root",
    )
    check("context_id" not in out["args"], f"{out}")
    check(
        sent
        == [
            (
                "send_message",
                {
                    "action": "send",
                    "target": f"matrix:{ROOM}:{THREAD}",
                    "message": "On it, handing this to Argus (infra). I'll post the result here.",
                },
            )
        ],
        f"{sent}",
    )


def test_follow_up_continues_the_context_and_acks_once_per_turn():
    home()
    hooks, sent = new()
    call(hooks, "thread", "t1")
    reply(hooks, "thread", "ctx-8b1ce0a1811a438c", "input-required")
    _, out = call(hooks, "thread", "t2", "Only for main-server")
    check(
        out == {"action": "modify", "args": {"context_id": "ctx-8b1ce0a1811a438c"}},
        f"{out}",
    )
    _, again = call(hooks, "thread", "t2", "second call in the same turn")
    check(
        again == {"action": "modify", "args": {"context_id": "ctx-8b1ce0a1811a438c"}},
        f"{again}",
    )
    check(len(sent) == 2, f"one ack per turn: {sent}")
    _, other = call(
        hooks, "dm", "t1"
    )  # another session never sees this thread's context
    check(other is None or "context_id" not in other["args"], f"{other}")


def test_model_given_context_is_kept():
    home()
    hooks, _ = new()
    reply(hooks, "thread", "ctx-old")
    _, out = call(hooks, "thread", "t1", context_id="ctx-mine")
    check(out is None, f"a given context_id was changed: {out}")


def test_context_retires_after_max_turns_and_on_errors():
    home()
    hooks, _ = new()
    for _ in range(h.MAX_CONTEXT_TURNS):
        reply(hooks, "thread", "ctx-long")
    _, out = call(hooks, "thread", "t9")
    check("context_id" not in out["args"], f"reused past the cap: {out}")
    home()
    hooks, _ = new()
    reply(hooks, "thread", "ctx-a")
    hooks.post_tool_call(
        tool_name="a2a_call",
        args={"agent": "infra"},
        result="Error: call to 'infra' failed: timed out.",
        session_id="thread",
    )
    _, out = call(hooks, "thread", "t2")
    check("context_id" not in out["args"], f"kept a context after an error: {out}")
    reply(hooks, "thread", "ctx-b")
    hooks.post_tool_call(
        tool_name="a2a_call",
        args={"agent": "infra"},
        result="[infra · context ctx-b · rejected]\nAnti-loop protection: context ctx-b exceeded 5 turns.",
        session_id="thread",
    )
    _, out = call(hooks, "thread", "t3")
    check("context_id" not in out["args"], f"kept a refused context: {out}")


def test_expired_context_is_ignored():
    d = home()
    hooks, _ = new()
    reply(hooks, "thread", "ctx-stale")
    f = d / "cache/a2a-handoff/contexts.json"
    data = json.loads(f.read_text())
    data["thread|infra"]["at"] = time.time() - h.CONTEXT_TTL_S - 1
    f.write_text(json.dumps(data))
    _, out = call(hooks, "thread", "t2")
    check("context_id" not in out["args"], f"{out}")


def test_other_tools_sessions_and_failures():
    home()
    hooks, sent = new()
    check(
        hooks.pre_tool_call(
            tool_name="terminal", args={"command": "ls"}, session_id="thread"
        )
        is None,
        "other tool",
    )
    _, out = call(hooks, "voice", "t1")
    check(
        out is None and sent == [],
        f"voice session got an ack or a change: {out} {sent}",
    )
    _, out = call(hooks, "dm", "t1")
    check(out is None, f"a DM without an alert root changed the message: {out}")
    check(sent and sent[-1][1]["target"] == f"matrix:{ROOM}", f"DM ack target: {sent}")

    def boom(tool, args):
        raise RuntimeError("matrix down")

    quiet = h.Handoff(boom, spawn=lambda fn: fn())
    h._acked.clear()
    out = quiet.pre_tool_call(
        tool_name="a2a_call",
        args={"agent": "infra", "message": "m"},
        session_id="thread",
        turn_id="x",
    )
    check(out and "message" in out["args"], "a failed ack must not stop the hand-off")
    os.environ["HERMES_HOME"] = "/nonexistent/hermes"
    h._acked.clear()
    _, out = call(hooks, "thread", "t5")
    check(out is None, f"no state.db must mean no change: {out}")


def test_desk_sessions_share_one_conversation_per_peer():
    """A voice request runs in a fresh Hermes session every time, so the context a peer
    replied with is kept per desk, not per session: the next voice request, or a background
    helper (a CLI session), continues it. A Matrix thread keeps its own, and an error
    forgets the desk's."""
    home()
    hooks, _ = new()
    reply(hooks, "voice", "c-desk")
    _, out = call(hooks, "voice2", "t1")
    check(
        out and out["args"] == {"context_id": "c-desk"},
        f"the next voice session did not continue the desk's conversation: {out}",
    )
    _, out = call(hooks, "helper", "t1")
    check(
        out and out["args"] == {"context_id": "c-desk"},
        f"a background helper did not continue the desk's conversation: {out}",
    )
    check(
        h.context_scope("voice2", h.session_row("voice2")) == h.DESK_SCOPE
        and h.context_scope("thread", h.session_row("thread")) == "thread"
        and h.context_scope("unknown", {}) == "unknown",
        "scopes",
    )
    # a Matrix thread has its own conversation: the desk's context is not its
    _, out = call(hooks, "thread", "t1")
    check(
        out and "context_id" not in out["args"],
        f"a Matrix thread picked up the desk's context: {out}",
    )
    reply(hooks, "thread", "c-thread")
    _, out = call(hooks, "voice", "t2")
    check(
        out["args"] == {"context_id": "c-desk"}, f"the thread's context leaked: {out}"
    )
    # another peer on the desk has its own conversation
    reply(hooks, "voice2", "c-dev", agent="dev")
    _, out = call(hooks, "helper", "t2")
    check(out["args"] == {"context_id": "c-desk"}, f"peers mixed: {out}")
    # an error from the peer forgets the desk's conversation, for every desk session
    hooks.post_tool_call(
        tool_name="a2a_call",
        args={"agent": "infra", "message": "x"},
        result="Error: peer unreachable",
        session_id="helper",
    )
    _, out = call(hooks, "voice", "t3")
    check(out is None, f"a failed hand-off did not forget the desk's context: {out}")


def test_labels_and_names():
    check(h.alert_labels("no thread here") == {}, "no section")
    check(
        h.alert_labels("[Thread context (x)]\nplain message without a link") == {},
        "no link",
    )
    check(
        h.ack_text("argus")
        == "On it, handing this to Argus. I'll post the result here.",
        "argus",
    )
    check(
        h.ack_text("research")
        == "On it, handing this to research. I'll post the result here.",
        "other peer",
    )


test_first_handoff_carries_the_alert_and_acks_the_thread()
test_follow_up_continues_the_context_and_acks_once_per_turn()
test_model_given_context_is_kept()
test_context_retires_after_max_turns_and_on_errors()
test_expired_context_is_ignored()
test_other_tools_sessions_and_failures()
test_desk_sessions_share_one_conversation_per_peer()
test_labels_and_names()
print("ok: a2a-handoff (context reuse, alert labels, thread ack, limits, failures)")
