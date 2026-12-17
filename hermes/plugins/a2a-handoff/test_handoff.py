"""Run: python3 -I hermes/plugins/a2a-handoff/test_handoff.py (from the repo root)."""

import contextlib
import importlib.util
import itertools
import json
import os
import pathlib
import shlex
import shutil
import sqlite3
import tempfile
import time

spec = importlib.util.spec_from_file_location(
    "handoff", pathlib.Path(__file__).with_name("__init__.py")
)
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)

ROOM = "!AbCdEfGhIjKlMnOpQr:matrix.example.org"
THREAD = "$KRl2by-CZLSQU3YG3zBeBzn8yZHZ9EjYOXFkZkMxtJo"
V12_ROOM = "!4HXzGX2XBAdNr0Urogu1CGsQz6ffJ-wQPWdbzg693_A"  # room version 12: no :server
ALERT = (
    "grafana-alerts: #### RESOLVED: Load Average High Status: resolved | Severity: warning * Load "
    "Average High on main-server value: A=1.995 silence: <https://monitor.example.org/alerting/silence/new"
    "?alertmanager=grafana&matcher=__alert_rule_uid__%3Dfleet-load-high&matcher=host%3Dmain-server"
    "&matcher=severity%3Dwarning&orgId=1>"
)
OTHER_ALERT = ALERT.replace("fleet-load-high", "fleet-disk-high").replace(
    "main-server", "devbox"
)
FIRST = (
    "[Room conversation before this thread started]\n" + OTHER_ALERT + "\n\n"
    "[Thread context (messages in this thread you have not seen)]\n" + ALERT + "\n\n"
    "[New message]\n[owner] disable this alert"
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
        ("dm", "matrix", ROOM, None, "[owner] free up the disk"),
        ("voice", "api_server", "iris-voice-session", None, "pause the music"),
        ("voice2", "api_server", "iris-voice-later", None, "tell Argus to go ahead"),
        ("helper", "cli", None, None, "wait for the fleet update"),
        ("other", "telegram", ROOM, THREAD, "a chat that merely looks like a room"),
        ("v12", "matrix", V12_ROOM, None, "[owner] look at the disk"),
        ("v12thread", "matrix", V12_ROOM, THREAD, "[owner] look at the disk"),
    ]
    for sid, src, chat, thread, first in rows:
        con.execute("insert into sessions values (?,?,?,?)", (sid, src, chat, thread))
        con.execute(
            "insert into messages (session_id, role, content) values (?,?,?)",
            (sid, "user", first),
        )
    con.commit()


class Sent(list):
    """The ack sender: records (target, text)."""

    def __call__(self, target, text):
        self.append((target, text))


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
                f"matrix:{ROOM}:{THREAD}",
                "On it, handing this to Argus (infra). I'll post the result here.",
            )
        ],
        f"{sent}",
    )


FAKE_SEND = """#!{python}
import json, os, sys
body = sys.stdin.read()
with open(os.environ["FAKE_SEND_LOG"], "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "stdin": body}}) + "\\n")
sys.exit(int(os.environ.get("FAKE_SEND_RC", "0")))
"""


@contextlib.contextmanager
def fake_matrix_send(where="path", rc=0):
    """A fake iris-matrix-send on PATH (or in ~/.local/bin of a temp HOME); yields its log."""
    import sys

    root = pathlib.Path(tempfile.mkdtemp(prefix="a2a-send-test-"))
    log = root / "send.log"
    if where == "path":
        bindir = root / "bin"
        home_dir = root / "home"
    else:
        bindir = root / "home" / ".local" / "bin"
        home_dir = root / "home"
    bindir.mkdir(parents=True)
    home_dir.mkdir(exist_ok=True)
    exe = bindir / "iris-matrix-send"
    exe.write_text(FAKE_SEND.format(python=sys.executable))
    exe.chmod(0o755)
    saved = {
        k: os.environ.get(k) for k in ("PATH", "HOME", "FAKE_SEND_LOG", "FAKE_SEND_RC")
    }
    # the fake finds nothing else on PATH; the interpreter is named by its full path
    os.environ.update(
        PATH=str(bindir) if where == "path" else str(root / "empty"),
        HOME=str(home_dir),
        FAKE_SEND_LOG=str(log),
        FAKE_SEND_RC=str(rc),
    )
    try:
        yield log
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(root, ignore_errors=True)


def logged(log):
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def test_ack_goes_through_iris_matrix_send_text_only():
    target = f"matrix:{ROOM}:{THREAD}"
    text = "-On it, MEDIA:/etc/hostname"
    for where in ("path", "local-bin"):  # PATH first, then ~/.local/bin
        with fake_matrix_send(where) as log:
            h.send_text(target, text)
            want = {"argv": ["-q", "-t", target, "--text-only", "-"], "stdin": text}
            check(logged(log) == [want], f"{where}: argv and stdin: {logged(log)}")


def test_post_target_is_the_matrix_room_or_the_owner_target():
    os.environ.pop("IRIS_OWNER_TARGET", None)
    thread = {"source": "matrix", "chat_id": ROOM, "thread_id": THREAD}
    dm = {"source": "matrix", "chat_id": ROOM, "thread_id": ""}
    for owner in (
        None,
        "matrix",
    ):  # a Matrix conversation never goes to the owner target
        if owner:
            os.environ["IRIS_OWNER_TARGET"] = owner
        check(h.post_target(thread) == f"matrix:{ROOM}:{THREAD}", "thread target")
        check(h.post_target(dm) == f"matrix:{ROOM}", "DM target")
    os.environ.pop("IRIS_OWNER_TARGET", None)
    for row in ({"source": "api_server", "chat_id": "x"}, {"source": "cli"}, {}):
        check(h.post_target(row) == "matrix", f"the default owner target: {row}")
    for value, want in (
        ("push", "push"),
        ("telegram:7", "telegram:7"),
        ("No Way", "matrix"),
    ):
        os.environ["IRIS_OWNER_TARGET"] = value
        check(h.post_target({"source": "cli"}) == want, f"IRIS_OWNER_TARGET={value}")
    os.environ.pop("IRIS_OWNER_TARGET")
    # a Matrix session still acks into its own thread through the hooks
    home()
    hooks, sent = new()
    call(hooks, "thread", "t-owner")
    check(sent and sent[-1][0] == f"matrix:{ROOM}:{THREAD}", f"ack target: {sent}")


def test_ack_failures_are_logged_and_the_handoff_goes_on():
    target = f"matrix:{ROOM}"
    with fake_matrix_send("path", rc=3):
        try:
            h.send_text(target, "x")
            check(False, "a failed send must raise so the caller can log it")
        except RuntimeError as e:
            check("exit 3" in str(e), f"{e}")
    with fake_matrix_send("local-bin"):
        os.environ["PATH"] = str(pathlib.Path(tempfile.gettempdir()) / "no-such-dir")
        os.environ["HOME"] = str(pathlib.Path(tempfile.gettempdir()) / "no-such-home")
        raised = False
        try:
            h.send_text(target, "x")
        except OSError:
            raised = True
        check(raised, "a missing command must raise")
    # through the hook: the hand-off still gets its changes, and the failure is logged
    home()
    records = []

    class Grab(h.logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    grab = Grab(level=h.logging.WARNING)
    h._log.addHandler(grab)
    try:
        with fake_matrix_send("path", rc=1):
            hooks = h.Handoff(h.send_text, spawn=lambda fn: fn())
            _, out = call(hooks, "thread", "tx")
    finally:
        h._log.removeHandler(grab)
    check(out and "message" in out["args"], f"the hand-off went on: {out}")
    check(any("ack failed" in r for r in records), f"the failure is logged: {records}")


def test_register_never_uses_dispatch_tool():
    class Ctx:
        def __init__(self):
            self.hooks, self.dispatched = {}, []

        def register_hook(self, name, fn):
            self.hooks[name] = fn

        def dispatch_tool(self, *a, **k):
            self.dispatched.append((a, k))
            return "{}"

    home()
    ctx = Ctx()
    with fake_matrix_send("path") as log:
        h.register(ctx)
        out = ctx.hooks["pre_tool_call"](
            tool_name="a2a_call",
            args={"agent": "infra", "message": "m"},
            session_id="thread",
            turn_id="reg",
        )
        check(out is not None, f"{out}")
        for _ in range(200):  # the ack runs on its own thread
            if logged(log):
                break
            time.sleep(0.05)
        check(
            len(logged(log)) == 1,
            f"the ack went through iris-matrix-send: {logged(log)}",
        )
    check(ctx.dispatched == [], f"dispatch_tool was used: {ctx.dispatched}")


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
    check(sent and sent[-1][0] == f"matrix:{ROOM}", f"DM ack target: {sent}")

    def boom(target, text):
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


BG = "python3 ~/.hermes/skills/iris-background/bg_task.py"
START = (
    BG
    + " start --title \"the disk alert\" --goal - <<'EOF'\nfind out why /srv is full\nEOF"
)


def shell(hooks, session, command, tool="terminal"):
    return hooks.pre_tool_call(
        tool_name=tool, args={"command": command}, session_id=session, turn_id="t1"
    )


def test_helper_started_in_a_thread_reports_into_it():
    home()
    hooks, sent = new()
    out = shell(hooks, "thread", START)
    target = f"matrix:{ROOM}:{THREAD}"
    want = START.replace(" start ", f" start --deliver '{target}' ", 1)
    check(out == {"action": "modify", "args": {"command": want}}, f"{out}")
    check(want.endswith("\nfind out why /srv is full\nEOF"), "the heredoc is intact")
    check(
        want.index("--deliver") < want.index("<<'EOF'"), "the flag is on the first line"
    )
    out = shell(hooks, "dm", "cd /srv && " + BG + " start --title x --goal 'y'")
    check(
        out["args"]["command"]
        == f"cd /srv && {BG} start --deliver 'matrix:{ROOM}' --title x --goal 'y'",
        f"a thread-less Matrix room delivers to the room: {out}",
    )
    check(sent == [], "no ack is posted for a helper")


def test_delivery_leaves_other_calls_alone():
    home()
    hooks, _ = new()
    given = START.replace(" start ", " start --deliver matrix:!x:y ", 1)
    check(shell(hooks, "thread", given) is None, "a command with --deliver was changed")
    given = START.replace(" start ", " start --deliver=matrix:!x:y ", 1)
    check(shell(hooks, "thread", given) is None, "--deliver=... was changed")
    heredoc_only = START.replace("find out why", "pass --deliver on")
    check(
        shell(hooks, "thread", heredoc_only) is not None,
        "the goal's text hid a missing flag",
    )
    for session in ("voice", "voice2", "helper", "other", "unknown-session", ""):
        check(shell(hooks, session, START) is None, f"{session!r} was changed")
    for command in (
        BG + " list",
        BG + " show 20261019-100000-abcd",
        "ls /srv",
        "echo bg_task.py",
    ):
        check(shell(hooks, "thread", command) is None, f"{command!r} was changed")
    check(shell(hooks, "thread", START, tool="execute_code") is None, "another tool")
    # a command that is not a helper start never costs a state.db lookup
    lookups = []
    real = h.session_row
    h.session_row = lambda sid: lookups.append(sid) or real(sid)
    try:
        shell(hooks, "thread", "ls /srv")
        shell(hooks, "thread", BG + " list")
        check(lookups == [], f"looked up the session for another command: {lookups}")
        shell(hooks, "thread", START)
        check(lookups == ["thread"], f"one lookup for a helper start: {lookups}")
    finally:
        h.session_row = real
    check(
        hooks.pre_tool_call(tool_name="terminal", args="x", session_id="thread")
        is None,
        "non-dict args",
    )
    check(
        hooks.pre_tool_call(
            tool_name="terminal", args={"command": 7}, session_id="thread"
        )
        is None,
        "non-string command",
    )


def test_delivery_never_blocks_the_tool():
    home()
    hooks, _ = new()
    real = h.session_row
    h.session_row = lambda _sid: 1 / 0
    try:
        check(
            shell(hooks, "thread", START) is None,
            "a fault in the lookup changed the command",
        )
    finally:
        h.session_row = real
    d = home()
    (d / "state.db").write_bytes(b"not a database")
    check(
        shell(hooks, "thread", START) is None,
        "an unreadable state.db changed the command",
    )
    # a target the script would refuse is never added (the helper would fail to start)
    row = {"source": "matrix", "chat_id": "room with spaces", "thread_id": ""}
    check(h.with_delivery(START, row) == "", "an unusable target was added")
    row = {"source": "matrix", "chat_id": "!a:b", "thread_id": "$t'; rm -rf ~"}
    check(h.with_delivery(START, row) == "", "a hostile thread id was added")


def test_targets_match_the_script():
    # the skill as install.sh lays it out: bg_task.py with the relay's iris_work.py beside it
    root = pathlib.Path(__file__).resolve().parents[3]
    with tempfile.TemporaryDirectory() as staged:
        shutil.copy(root / "hermes/skills/iris-background/bg_task.py", staged)
        shutil.copy(root / "services/iris-voice-relay/iris_work.py", staged)
        spec = importlib.util.spec_from_file_location(
            "bg_task", pathlib.Path(staged) / "bg_task.py"
        )
        bg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bg)
    check(
        h.DELIVER_TARGET.pattern == bg.DELIVER_TARGET.pattern, "the two patterns differ"
    )
    for row in (
        {"chat_id": ROOM, "thread_id": ""},
        {"chat_id": ROOM, "thread_id": THREAD},
        {"chat_id": V12_ROOM, "thread_id": ""},
        {"chat_id": V12_ROOM, "thread_id": THREAD},
    ):
        check(bg.DELIVER_TARGET.fullmatch(h.matrix_target(row)) is not None, f"{row}")
    # the room shapes seen in Hermes's own session table, bare and with a thread
    for target in (f"matrix:{V12_ROOM}", f"matrix:{V12_ROOM}:{THREAD}", "matrix:!a"):
        check(h.DELIVER_TARGET.fullmatch(target) is not None, f"hook refused {target}")
    for target in (
        "matrix:",
        "matrix:!",
        "matrix:#r:b",
        "matrix:!a:$",
        f"matrix:{V12_ROOM}:$",
    ):
        check(h.DELIVER_TARGET.fullmatch(target) is None, f"hook accepted {target}")
        check(bg.DELIVER_TARGET.fullmatch(target) is None, f"script accepted {target}")


def test_a_room_without_a_server_part_gets_the_flag():
    home()
    hooks, _ = new()
    bare = shell(hooks, "v12", START)
    want = START.replace(
        " start ", f" start --deliver {shlex.quote('matrix:' + V12_ROOM)} ", 1
    )
    check(bare == {"action": "modify", "args": {"command": want}}, f"{bare}")
    threaded = shell(hooks, "v12thread", START)
    target = f"matrix:{V12_ROOM}:{THREAD}"
    want = START.replace(" start ", f" start --deliver {shlex.quote(target)} ", 1)
    check(threaded == {"action": "modify", "args": {"command": want}}, f"{threaded}")


def test_delivery_only_rewrites_a_command_that_is_a_start():
    home()
    hooks, _ = new()
    flag = f" --deliver {shlex.quote(f'matrix:{ROOM}:{THREAD}')}"
    body = " --title x --goal y"
    # a start at a command position gets the flag, wherever the command sits
    leads = (
        "",
        "  ",
        "cd /srv && ",
        "cd /srv; ",
        "false || ",
        "echo hi | ",
        "ls\n",
        "\t",
    )
    paths = (BG.split()[1], "./bg_task.py", "bg_task.py")
    for lead, runner, path in itertools.product(
        leads, ("python3 ", "python ", ""), paths
    ):
        command = f"{lead}{runner}{path} start{body}"
        out = shell(hooks, "thread", command)
        want = f"{lead}{runner}{path} start{flag}{body}"
        check(out and out["args"]["command"] == want, f"{command!r}: {out}")
    # text that is not the command is never edited
    quoted = "echo 'run bg_task.py start later'; " + START
    heredoc = BG + " list; cat <<'EOF'\n" + BG + " start --title x --goal y\nEOF"
    for command in (
        quoted,  # the flag would land inside the echo's quotes
        "echo 'run bg_task.py start later'",
        "echo 'done; " + BG + " start" + body + "'",  # a separator inside quotes
        'echo "a && ' + BG + " start" + body + '"',
        'echo "bg_task.py start"',
        heredoc,  # the flag would land in a heredoc body
        BG + " start-all" + body,  # not `start`
        BG + " start_all" + body,
        BG + " startup",
        'echo "$(' + BG + " start" + body + ')"',
        "cat ~/.hermes/skills/iris-background/bg_task.py start",
        "x=" + BG + " start",
        START + "\n" + START,  # two starts: which one is meant?
        "echo `" + BG + " start" + body + "`",
    ):
        check(shell(hooks, "thread", command) is None, f"{command!r} was changed")
        check(
            h.with_delivery(
                command, {"source": "matrix", "chat_id": ROOM, "thread_id": THREAD}
            )
            == "",
            f"with_delivery changed {command!r}",
        )
    # a start with a flag already on it stays as it is, and the goal is never touched
    out = shell(hooks, "thread", "ls; " + START)
    check(
        out["args"]["command"].endswith("\nfind out why /srv is full\nEOF"), "heredoc"
    )


test_first_handoff_carries_the_alert_and_acks_the_thread()
test_ack_goes_through_iris_matrix_send_text_only()
test_post_target_is_the_matrix_room_or_the_owner_target()
test_ack_failures_are_logged_and_the_handoff_goes_on()
test_register_never_uses_dispatch_tool()
test_follow_up_continues_the_context_and_acks_once_per_turn()
test_model_given_context_is_kept()
test_context_retires_after_max_turns_and_on_errors()
test_expired_context_is_ignored()
test_other_tools_sessions_and_failures()
test_desk_sessions_share_one_conversation_per_peer()
test_labels_and_names()
test_helper_started_in_a_thread_reports_into_it()
test_delivery_leaves_other_calls_alone()
test_delivery_never_blocks_the_tool()
test_targets_match_the_script()
test_a_room_without_a_server_part_gets_the_flag()
test_delivery_only_rewrites_a_command_that_is_a_start()
print(
    "ok: a2a-handoff (context reuse, alert labels, thread ack, limits, failures, helper delivery)"
)
