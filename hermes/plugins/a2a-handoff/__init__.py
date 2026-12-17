# ruff: noqa: N999  (Hermes plugin directories are hyphenated by convention)
"""Iris's hand-offs to Argus over A2A, without the friction.

Three fixes on the ``a2a_call`` tool (the owner, 2026-10-18), and a fourth on background
helpers:

* **One conversation per thread, and one per desk.** ``a2a_call`` continues an
  exchange only when it gets the ``context_id`` of the previous reply, and the
  model often leaves it out, so every follow-up started a fresh session on the
  peer, which then re-discovered the whole task. A ``post_tool_call`` hook
  remembers the context id each peer replied with, per scope; the
  ``pre_tool_call`` hook fills it in when the call has none. A Matrix session
  (one thread) is a scope of its own. Every other session on this box (a voice
  request, which runs in a fresh Hermes session each time, a background helper,
  a CLI chat) shares the one scope ``desk``: that is how "tell Argus to go
  ahead", said by voice a minute after his plan was read out, reaches the same
  conversation on the peer (the owner, 2026-10-20).
* **The alert travels with the task.** When a thread is about a Grafana alert,
  the first hand-off of that thread gets one line with the alert's own labels
  (rule uid, host, severity, mount), read from the thread root that
  matrix-thread-context stored in the session, so "this alert" means that rule
  on that host.
* **No silent thread.** ``a2a_call`` blocks until the peer answers, which took
  one to two minutes. On a Matrix session the hook posts "On it, handing this
  to Argus (infra)." into the same room and thread at once, from a background
  thread so the call is not delayed. Once per turn. It is posted with ``iris-matrix-send
  --text-only`` (the matrix-outbox client, found on PATH, then ``~/.local/bin``), never
  through the ``send_message`` tool: from a thread that is not the gateway's loop that tool
  builds a second Matrix connection, which damages the gateway's end-to-end encryption
  device. A failed post is logged and the hand-off goes on. A message for a conversation
  that did not come from Matrix goes to the owner target (``IRIS_OWNER_TARGET``, ``matrix`` by
  default) instead of a room; the ack itself is posted for Matrix sessions only, so a voice
  or app conversation gets no extra notice.

* **A helper reports where it was asked.** A background helper started from a Matrix
  session (``bg_task.py start`` run through the ``terminal`` tool) gets ``--deliver
  matrix:<room>[:<thread>]`` added to its command, so its result is posted into that
  room and thread instead of the voice notes room (the iris-background skill). A command
  that already has ``--deliver``, and every non-Matrix session, is left alone: the result
  of a voice request is posted to the voice notes room by the skill itself.
  Only the ``terminal`` tool is covered (``execute_code`` is not rewritten), and only a
  command that is exactly one ``bg_task.py start`` at a command position: a start named
  inside an echo, a heredoc body or quotes, or a second mention, is left as written.

The context map lives in ``$HERMES_HOME/cache/a2a-handoff/contexts.json``; an
entry older than CONTEXT_TTL_S is ignored, so a thread picked up again a day
later starts a fresh conversation. Failures never block the call: every path
logs and lets the tool run as the model wrote it.

Config (``~/.hermes/config.yaml``)::

    plugins:
      enabled:
        - a2a-handoff
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from typing import Any

_log = logging.getLogger(__name__)

TOOL = "a2a_call"
SHELL_TOOL = "terminal"
# The start of a helper job; the command may run on after it (a heredoc holds the goal).
# `start` must end at a blank or the end, so `start-all` is not a start.
BG_START = re.compile(r"(?:python3?[ \t]+)?[\w./~-]*bg_task\.py[ \t]+start(?=[ \t]|$)")
# What may stand before a start for it to be a command and not text: the command's own
# start, a line start, or a shell separator.
COMMAND_LEAD = (";", "&&", "||", "|", "\n")
DELIVER_FLAG = re.compile(r"(?:^|\s)--deliver(?:\s|=|$)")
# The targets bg_task.py --deliver accepts (DELIVER_TARGET there); one the script would
# refuse must not be added, or the helper would not start.
DELIVER_TARGET = re.compile(r"matrix:![\w.=+/-]+(:[\w.-]+(:\d+)?)?(:\$[\w.=+/-]+)?")
SEND_TIMEOUT_S = 120  # iris-matrix-send waits at most this long for the gateway
CONTEXT_TTL_S = 6 * 3600  # a thread idle longer than this starts a new conversation
# The peer's A2A server refuses a context after A2A_MAX_PINGPONG_TURNS messages (default 5),
# so a context is reused for this many hand-offs and then a new one starts.
MAX_CONTEXT_TURNS = 4
DESK_SCOPE = "desk"  # the scope every non-Matrix session on this box shares
ARGUS_PEERS = frozenset(
    {"argus", "infra", "dev", "jobs"}
)  # served by the Argus process
ALERT_LINE = "The alert this thread is about (from the thread root):"
LABELS = ("__alert_rule_uid__", "host", "instance", "mountpoint", "severity", "device")
REPLY_CONTEXT = re.compile(r"^\[([^\]·]+?) · context ([A-Za-z0-9_.:-]+)")
THREAD_SECTION = "[Thread context"
SILENCE_LINK = re.compile(r"/alerting/silence/new\?[^>\s)]+")

# Process-lifetime lock guarding the json file: nothing to release.
_lock = threading.Lock()  # nosafe: SAFE401
_acked: dict[str, float] = {}  # "session|turn" -> when the ack was posted


def hermes_home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("HERMES_HOME") or "~/.hermes").expanduser()


def contexts_file() -> pathlib.Path:
    return hermes_home() / "cache" / "a2a-handoff" / "contexts.json"


def matrix_send_command() -> str:
    """The matrix-outbox client: on PATH, else ~/.local/bin (as bg_task.py looks for it)."""
    return shutil.which("iris-matrix-send") or str(
        pathlib.Path.home() / ".local/bin/iris-matrix-send"
    )


def send_text(target: str, text: str) -> None:
    """Post `text` to a Matrix target through the running gateway, text only (no MEDIA:
    line is read) and on stdin (a leading dash is data). Raises OSError, TimeoutExpired or
    RuntimeError when it did not go out: the caller logs it."""
    done = subprocess.run(
        [matrix_send_command(), "-q", "-t", target, "--text-only", "-"],
        input=text,
        capture_output=True,
        text=True,
        timeout=SEND_TIMEOUT_S,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"iris-matrix-send exit {done.returncode}: {done.stderr.strip()[-200:]}"
        )


def peer_key(args: dict) -> str:
    """The peer as the tool resolves it: the agent name, lower case."""
    return (
        str(args.get("agent") or args.get("agent_name") or args.get("name") or "")
        .strip()
        .lower()
    )


def load_contexts() -> dict:
    try:
        data = json.loads(contexts_file().read_text())
    except (OSError, ValueError) as e:
        _log.debug("a2a-handoff: no context map yet (%s)", type(e).__name__)
        return {}
    return data if isinstance(data, dict) else {}


def save_contexts(data: dict) -> None:
    """Write the map atomically, dropping entries past CONTEXT_TTL_S."""
    now = time.time()
    fresh = {k: v for k, v in data.items() if now - v.get("at", 0) < CONTEXT_TTL_S}
    path = contexts_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(fresh, indent=1))
    tmp.replace(path)


def context_scope(session_id: str, row: dict) -> str:
    """The key the context map uses for a session: the session itself for a Matrix session
    (one thread is one conversation) and for a session state.db does not know, else the
    shared DESK_SCOPE (a voice request, a background helper, a CLI chat)."""
    if not row or row.get("source") == "matrix":
        return session_id
    return DESK_SCOPE


def remembered_context(scope: str, peer: str) -> str:
    """The context id `peer` last replied with in this scope, or "" when there is none, it
    is older than CONTEXT_TTL_S, or it has carried MAX_CONTEXT_TURNS hand-offs already."""
    with _lock:
        entry = load_contexts().get(f"{scope}|{peer}")
    if not entry or time.time() - entry.get("at", 0) >= CONTEXT_TTL_S:
        return ""
    if entry.get("turns", 1) >= MAX_CONTEXT_TURNS:
        return ""
    return str(entry.get("context_id") or "")


def remember_context(scope: str, peer: str, context_id: str) -> None:
    """Record the context `peer` replied with; the same context again counts one more turn."""
    key = f"{scope}|{peer}"
    with _lock:
        data = load_contexts()
        old = data.get(key) or {}
        turns = old.get("turns", 0) + 1 if old.get("context_id") == context_id else 1
        data[key] = {"context_id": context_id, "at": time.time(), "turns": turns}
        save_contexts(data)


def forget_context(scope: str, peer: str) -> None:
    with _lock:
        data = load_contexts()
        if data.pop(f"{scope}|{peer}", None) is not None:
            save_contexts(data)


def session_row(session_id: str) -> dict:
    """source, chat_id, thread_id and the first user message of a session, read-only."""
    db = hermes_home() / "state.db"
    try:
        uri = f"file:{db}?mode=ro"
        # closing() closes the connection on every exit path.
        with contextlib.closing(
            sqlite3.connect(uri, uri=True, timeout=2)  # nosafe: SAFE401
        ) as con:
            row = con.execute(
                "select source, chat_id, thread_id from sessions where id=?",
                (session_id,),
            ).fetchone()
            first = con.execute(
                "select content from messages where session_id=? and role='user' order by id limit 1",
                (session_id,),
            ).fetchone()
    except sqlite3.Error as e:
        _log.warning("a2a-handoff: session lookup failed: %s", e)
        return {}
    if row is None:
        return {}
    return {
        "source": row[0] or "",
        "chat_id": row[1] or "",
        "thread_id": row[2] or "",
        "first": (first[0] if first else "") or "",
    }


def alert_labels(first_message: str) -> dict:
    """The labels of the alert at the thread root: the silence link's matchers in the first
    line of the thread-context section matrix-thread-context writes. {} when there is none."""
    start = first_message.find(THREAD_SECTION)
    if start < 0:
        return {}
    lines = first_message[start:].splitlines()[1:]
    root = next((line for line in lines if line.strip()), "")
    link = SILENCE_LINK.search(root)
    if not link:
        return {}
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(link.group(0)).query)
    labels = {}
    for matcher in query.get("matcher", []):
        name, _, value = matcher.partition("=")
        if name in LABELS and value:
            labels[name] = value
    return labels


def alert_line(labels: dict) -> str:
    parts = [
        f"{'rule uid' if k == '__alert_rule_uid__' else k} {labels[k]}"
        for k in LABELS
        if k in labels
    ]
    return f'{ALERT_LINE} {", ".join(parts)}. "This alert" means this rule on this host unless he says otherwise.'


def ack_text(peer: str) -> str:
    who = (
        "Argus"
        if peer == "argus"
        else f"Argus ({peer})"
        if peer in ARGUS_PEERS
        else peer
    )
    return f"On it, handing this to {who}. I'll post the result here."


def matrix_target(row: dict) -> str:
    target = f"matrix:{row['chat_id']}"
    return f"{target}:{row['thread_id']}" if row.get("thread_id") else target


def owner_target() -> str:
    """Where a message for the owner goes: IRIS_OWNER_TARGET when it fits the outbox's target
    grammar (matrix, matrix:<room>[:<thread>], push, <platform>, <platform>:<chat_id>), else
    `matrix` (the Matrix home room; an invalid value is logged once)."""
    value = os.environ.get("IRIS_OWNER_TARGET", "").strip()
    if not value:
        return "matrix"
    if re.fullmatch(r"[a-z][a-z0-9_]{0,31}(:[^\s\x00-\x1f\x7f]+)?", value):
        return value
    if not getattr(owner_target, "said", False):
        owner_target.said = True
        _log.warning(
            "a2a-handoff: IRIS_OWNER_TARGET is not a valid target, using matrix"
        )
    return "matrix"


def post_target(row: dict) -> str:
    """Where a hand-off message is posted: the room and thread of a conversation that came
    from Matrix, else the owner target."""
    if row.get("source") == "matrix" and row.get("chat_id"):
        return matrix_target(row)
    return owner_target()


def should_ack(session_id: str, turn_id: str) -> bool:
    """True once per turn (per session when the turn id is unknown)."""
    key = f"{session_id}|{turn_id or 'no-turn'}"
    now = time.time()
    with _lock:
        for k in [k for k, at in _acked.items() if now - at > 3600]:
            del _acked[k]
        if key in _acked:
            return False
        _acked[key] = now
    return True


class Handoff:
    """The two hooks; `send(target, text)` posts a message (send_text in Hermes, a fake in
    tests) and `spawn` runs it in the background."""

    def __init__(self, send, spawn=None):
        self.send = send
        self.spawn = spawn or (
            lambda fn: threading.Thread(target=fn, daemon=True).start()
        )

    def pre_tool_call(
        self,
        tool_name: str = "",
        args: Any = None,
        session_id: str = "",
        turn_id: str = "",
        **_: Any,
    ):
        """Fill in the thread's context id, add the alert line to a first hand-off, post the
        ack. Returns a modify directive, or None to leave the call as the model wrote it."""
        if tool_name == SHELL_TOOL:
            return self.deliver_directive(args, session_id)
        peer = handoff_peer(tool_name, args, session_id)
        if not peer:
            return None
        row = session_row(session_id)
        changes = context_changes(args, context_scope(session_id, row), peer, row)
        if (
            row.get("source") == "matrix"
            and row.get("chat_id")
            and should_ack(session_id, turn_id)
        ):
            self.post_ack(post_target(row), ack_text(peer))
        return {"action": "modify", "args": changes} if changes else None

    def deliver_directive(self, args: Any, session_id: str):
        """A modify directive that adds --deliver to a helper started from a Matrix session,
        else None. Never raises: a fault here must not stop the command."""
        if not isinstance(args, dict) or not session_id:
            return None
        command = args.get("command")
        if not isinstance(command, str) or not BG_START.search(command):
            return None
        try:
            changed = with_delivery(command, session_row(session_id))
        except Exception as e:  # noqa: BLE001  # the command runs as the model wrote it
            _log.warning("a2a-handoff: deliver hook failed: %s", e)
            return None
        return {"action": "modify", "args": {"command": changed}} if changed else None

    def post_ack(self, target: str, text: str) -> None:
        def run():
            try:
                self.send(target, text)
            except Exception as e:  # noqa: BLE001  # an ack must never break the hand-off
                _log.warning("a2a-handoff: ack failed: %s: %s", type(e).__name__, e)

        self.spawn(run)

    def post_tool_call(
        self,
        tool_name: str = "",
        args: Any = None,
        result: Any = None,
        session_id: str = "",
        **_: Any,
    ):
        """Remember the context the peer replied with; forget it after an error or a refusal."""
        if not isinstance(result, str) or not handoff_peer(tool_name, args, session_id):
            return
        try:
            scope = context_scope(session_id, session_row(session_id))
            record_reply(scope, peer_key(args), result)
        except OSError as e:
            _log.warning("a2a-handoff: could not store context: %s", e)


def start_end(command: str) -> int:
    """Where the `start` of the one helper start in `command` ends, or -1 when the command
    is not exactly one start at a command position. A second mention (an echo, a heredoc
    body), a start inside quotes or after a heredoc, and `$( )` are all left alone: the flag
    must never land in text that is not the command."""
    found = list(BG_START.finditer(command))
    if len(found) != 1:
        return -1
    before = command[: found[0].start()]
    lead = before.rstrip(" \t")
    if "<<" in before or before.count("'") % 2 or before.count('"') % 2:
        return -1
    if lead and not lead.endswith(COMMAND_LEAD):
        return -1
    return found[0].end()


def with_delivery(command: str, row: dict) -> str:
    """`command` with --deliver <this session's Matrix target> added to its bg_task.py
    start, or "" when nothing is to change: not a Matrix session, no usable target, no
    single start at a command position, or the start already says where to deliver. The
    flag goes right after `start`, on the first line, because the goal's heredoc follows it."""
    if row.get("source") != "matrix" or not row.get("chat_id"):
        return ""
    target = matrix_target(row)
    end = start_end(command)
    if not DELIVER_TARGET.fullmatch(target) or end < 0:
        return ""
    line_end = command.find("\n", end)
    line = command[end : line_end if line_end >= 0 else len(command)]
    if DELIVER_FLAG.search(line):
        return ""
    flag = f" --deliver {shlex.quote(target)}"
    return command[:end] + flag + command[end:]


def handoff_peer(tool_name: str, args: Any, session_id: str) -> str:
    """The peer of an a2a_call made in a session, or "" for any other call."""
    if tool_name != TOOL or not isinstance(args, dict) or not session_id:
        return ""
    return peer_key(args)


def context_changes(args: dict, scope: str, peer: str, row: dict) -> dict:
    """The argument changes for one hand-off: the remembered context id when the model gave
    none, else (a new conversation) the alert line when the thread is about an alert."""
    if str(args.get("context_id") or args.get("contextId") or "").strip():
        return {}
    known = remembered_context(scope, peer)
    if known:
        _log.info("a2a-handoff: %s continues context %s", peer, known)
        return {"context_id": known}
    labels = alert_labels(row.get("first", ""))
    message = str(args.get("message") or "")
    if not labels or ALERT_LINE in message:
        return {}
    return {"message": f"{message}\n\n{alert_line(labels)}"}


def record_reply(scope: str, peer: str, result: str) -> None:
    m = REPLY_CONTEXT.match(result)
    if m and "Anti-loop protection" not in result:
        remember_context(scope, peer or m.group(1).strip().lower(), m.group(2))
    elif peer:  # an error or a refused context: the next hand-off starts afresh
        forget_context(scope, peer)


def register(ctx) -> None:
    hooks = Handoff(send_text)
    ctx.register_hook("pre_tool_call", hooks.pre_tool_call)
    ctx.register_hook("post_tool_call", hooks.post_tool_call)
