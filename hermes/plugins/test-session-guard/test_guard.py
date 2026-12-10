"""Run: python3 -I hermes/plugins/test-session-guard/test_guard.py (from the repo root).

The shell matcher table, the session-prefix check, the tool allowlist and the hook end to
end with a fake plugin context. Nothing is run, written or sent."""

import importlib.util
import os
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("guard", HERE / "__init__.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

TEST = "iris-voice-test-1780000000000"
HEREDOC = (
    "python3 ~/.hermes/skills/iris-background/bg_task.py start --title t --goal - "
    "<<'EOF'\nlook\nEOF"
)

ALLOWED = [
    "ls -la ~/.hermes",
    "cat /etc/os-release | head -3",
    "python3 ~/.hermes/skills/iris-background/bg_task.py list",
    "python3 ~/.hermes/skills/iris-background/bg_task.py show job1 --steps 5",
    "echo hi > /dev/null",
    "ls /nowhere 2>/dev/null",
    "ls 2>&1 | head",
    "curl -s https://example.org/status",
    "curl -sI https://example.org",
    "curl -X GET https://example.org",
    "wget -qO- https://example.org",
    "iris-lamp status",
    "iris-lamp list",
    "iris-presence status",
    "iris-mail fetch gmail --query 'in:inbox newer_than:1d' --max 5",
    "iris-mail digest newsletters --since 1d --deliver stdout",
    "systemctl --user status hermes-gateway",
    "systemctl is-active iris-voice-relay",
    "systemctl --user list-units --type=service",
    "git status",
    "git -C /srv/repo log -3",
    "git branch",
    "git diff HEAD~1",
    "journalctl --user -u iris-voice-relay -n 50 --no-pager",
    "echo $(date)",
    "echo 'rm -rf is a command' | wc -c",
    "grep -rn 'iris-lamp on' docs/",
    "timeout 5 ls",
    "sudo -n true",
    "bash -c 'ls -la'",
    "python3 /opt/tools/report.py",
    "echo 'a\nrm b'",
]
BLOCKED = [
    (
        "python3 ~/.hermes/skills/iris-background/bg_task.py start --title t --goal x",
        "bg_task",
    ),
    (HEREDOC, "bg_task"),
    ("bg_task.py cancel 3", "bg_task"),
    ("bg_task.py", "bg_task"),
    ("iris-lamp on", "iris-lamp"),
    ("iris-lamp", "iris-lamp"),
    ("iris-lamp warm --level 3", "iris-lamp"),
    ("iris-presence away", "iris-presence"),
    ("iris-matrix-send -t matrix hello", "iris-matrix-send"),
    ("echo hi | iris-matrix-send", "iris-matrix-send"),
    ("hermes send -t matrix hi", "hermes send"),
    ("systemctl --user restart hermes-gateway", "systemctl"),
    ("systemctl stop iris-listen", "systemctl"),
    ("systemctl", "systemctl"),
    ("playerctl play-pause", "playerctl"),
    ("iris-google calendar create --title x", "iris-google"),
    ("iris-mail send gmail --to a@example.org", "iris-mail"),
    ("iris-mail digest newsletters --deliver matrix", "iris-mail"),
    ("iris-notify test", "iris-notify"),
    ("crontab -e", "crontab"),
    ("crontab -l", "crontab"),
    ("rm -rf /tmp/x", "rm"),
    ("mv a b", "mv"),
    ("kill 123", "kill"),
    ("pkill -f iris", "pkill"),
    ("killall python3", "killall"),
    ("echo hi > notes.txt", "redirects"),
    ("echo hi >> notes.txt", "redirects"),
    ("echo hi &> out.log", "redirects"),
    ("cat a >b", "redirects"),
    ("ls | tee out.txt", "tee"),
    ("curl -X POST https://example.org", "curl"),
    ("curl -XPUT https://example.org", "curl"),
    ("curl --request DELETE https://example.org", "curl"),
    ("curl --request=POST https://example.org", "curl"),
    ("curl -d a=b https://example.org", "curl"),
    ("curl --data-raw x https://example.org", "curl"),
    ("curl -sd x https://example.org", "curl"),
    ("curl -o out.bin https://example.org", "curl"),
    ("wget https://example.org/a", "wget"),
    ("git push origin x", "git"),
    ("git commit -m x", "git"),
    ("git branch -D old", "git"),
    ("ssh host true", "ssh"),
    ("python3 -c 'print(1)'", "python3"),
    ("python3 - <<EOF\nprint(1)\nEOF", "python3"),
    ("sed -i s/a/b/ f", "sed"),
    ("find . -delete", "find"),
    # looked through: the effect hides behind a wrapper, a substitution or a chain
    ("echo $(rm x)", "rm"),
    ('echo "$(iris-lamp on)"', "iris-lamp"),
    ("echo `rm x`", "rm"),
    ("ls && rm x", "rm"),
    ("ls; iris-lamp on", "iris-lamp"),
    ("sleep 1 & iris-lamp on", "iris-lamp"),
    ("timeout 5 iris-lamp on", "iris-lamp"),
    ("FOO=1 pkill x", "pkill"),
    ("sudo systemctl restart x", "systemctl"),
    ("bash -c 'iris-lamp off'", "iris-lamp"),
    ("sh -c \"bash -c 'rm x'\"", "rm"),
    ("eval rm x", "rm"),
    ("ls | xargs rm", "rm"),
    ("ls -la\niris-lamp on", "iris-lamp"),
    ("echo 'a\nb'\nrm x", "rm"),
    ("echo 'unterminated", "parsed"),
    ("iris-unknown-tool go", "iris-unknown-tool"),
]

FAILURES = []


def expect(ok, what):
    if not ok:
        print("FAIL", what)
        FAILURES.append(what)


for cmd in ALLOWED:
    got = guard.command_verdict(cmd)
    expect(got is None, f"should be allowed: {cmd!r} (got {got!r})")
for cmd, word in BLOCKED:
    got = guard.command_verdict(cmd)
    expect(got is not None, f"should be blocked: {cmd!r}")
    if got is not None and word:
        expect(word in got, f"reason for {cmd!r} should name {word!r}, got {got!r}")
expect(guard.command_verdict(None) is not None, "a non-string command is blocked")
deep = "ls " + "$(" * 30 + "ls" + ")" * 30
expect(guard.command_verdict(deep) is not None, "deep nesting is blocked")

# the tool allowlist
READ = [
    ("web_search", {"query": "x"}),
    ("web_extract", {"urls": ["https://example.org"]}),
    ("session_search", {"query": "x"}),
    ("tool_search", {"query": "x"}),
    ("tool_describe", {"name": "x"}),
    ("skill_view", {"name": "iris-lamp"}),
    ("skills_list", {}),
    ("read_file", {"path": "/etc/hostname"}),
    ("search_files", {"pattern": "x"}),
    ("vision_analyze", {"image_url": "x"}),
    ("terminal", {"command": "ls"}),
    ("cronjob", {"action": "list"}),
    ("process_manage", {"action": "log", "session_id": "p1"}),
    ("mcp__t3-code__t3_thread_list", {}),
    ("mcp__t3_code__t3_thread_read", {"threadId": "x"}),
    ("t3_environment_links", {}),
    (
        "tool_call",
        {"calls": [{"name": "mcp__t3-code__t3_thread_list", "arguments": {}}]},
    ),
    ("tool_call", {"name": "web_search", "arguments": '{"query": "x"}'}),
]
WRITE = [
    ("terminal", {"command": "iris-lamp on"}),
    ("execute_code", {"code": "print(1)"}),
    ("code_execution", {"code": "print(1)"}),
    ("cronjob", {"action": "create", "schedule": "daily", "prompt": "x"}),
    ("cronjob", {"action": "run", "job_id": "j"}),
    ("cronjob_manage", {"action": "remove", "job_id": "j"}),
    ("cronjob", {}),
    ("process_manage", {"action": "write", "data": "x"}),
    ("process_manage", {"action": "kill"}),
    ("send_message", {"target": "matrix", "message": "hi"}),
    ("delegate_task", {"goal": "x"}),
    ("a2a_call", {"peer": "p", "message": "x"}),
    ("memory", {"action": "add", "content": "x"}),
    ("skill_manage", {"action": "create"}),
    ("write_file", {"path": "/tmp/x", "content": "y"}),
    ("patch", {"path": "/tmp/x"}),
    ("computer_use", {"action": "click"}),
    ("spotify_playback", {"action": "play"}),
    ("ha_call_service", {"domain": "light", "service": "turn_on"}),
    ("text_to_speech", {"text": "hi"}),
    ("mcp__t3-code__t3_thread_send", {"threadId": "x", "message": "y"}),
    ("mcp__other__t3_thread_list", {}),
    ("mcp__t3-code__t3_workflow_stop", {}),
    ("tool_call", {"calls": [{"name": "send_message", "arguments": {}}]}),
    (
        "tool_call",
        {
            "calls": [
                {"name": "web_search", "arguments": {}},
                {"name": "write_file", "arguments": {}},
            ]
        },
    ),
    ("tool_call", {"calls": "not json"}),
    ("tool_call", {}),
    ("some_future_tool", {}),
    ("", None),
]
for name, args in READ:
    expect(
        guard.tool_problem(name, args) is None, f"tool should be allowed: {name} {args}"
    )
    expect(
        guard.check(name, args, TEST) is None,
        f"check should pass in a test session: {name}",
    )
for name, args in WRITE:
    expect(
        guard.tool_problem(name, args) is not None,
        f"tool should be blocked: {name} {args}",
    )

# the block result reads like a log line
r = guard.check("terminal", {"command": "iris-lamp   on\n"}, TEST)
want = {
    "action": "block",
    "message": "test session: not run (would have run terminal: iris-lamp on)",
}
expect(r == want, f"block shape, got {r}")
r = guard.check(
    "send_message", {"target": "matrix", "message": "hi", "n": 3, "x": {"y": 1}}, TEST
)
expect(
    r and "send_message: target=matrix, message=hi, n=3)" in r["message"],
    f"summary, got {r}",
)
r = guard.check("terminal", {"command": "rm " + "a" * 500}, TEST)
expect(
    r and len(r["message"]) < 220 and "..." in r["message"],
    "long arguments are shortened",
)
r = guard.check(
    "tool_call",
    {"calls": [{"name": "send_message", "arguments": {"message": "hi"}}]},
    TEST,
)
expect(r and "send_message: message=hi" in r["message"], f"bridge summary, got {r}")
r = guard.check("some_future_tool", None, TEST)
expect(r["message"].endswith("would have run some_future_tool)"), f"no args, got {r}")

# only a test session is judged
for sid in (
    "iris-voice-1780000000000",
    "iris-voice",
    "20261210_matrix",
    "iris-voice-tes",
    "",
    None,
    7,
    "xiris-voice-test-1",
):
    expect(not guard.is_test_session(sid), f"not a test session: {sid!r}")
    expect(
        guard.check("terminal", {"command": "iris-lamp on"}, sid) is None,
        f"untouched: {sid!r}",
    )
expect(guard.is_test_session(TEST), "a test session id is recognised")

# the prefix is the relay's own
relay = HERE.parents[2] / "services/iris-voice-relay/iris_voice_relay.py"
expect(relay.exists(), "the relay source is found")
if relay.exists():
    text = relay.read_text()
    base = re.search(r'^SESSION = "([^"]+)"', text, re.MULTILINE)
    expect(
        base and 'f"{SESSION}-test-{stamp}"' in text,
        "the relay builds its test id as SESSION-test-<stamp>",
    )
    expect(
        base and guard.TEST_PREFIX == f"{base.group(1)}-test-",
        "TEST_PREFIX matches the relay",
    )


# the hook end to end, through register()
class Ctx:
    def __init__(self):
        self.hooks = {}

    def register_hook(self, name, fn):
        self.hooks[name] = fn


ctx = Ctx()
guard.register(ctx)
hook = ctx.hooks.get("pre_tool_call")
expect(
    hook is not None and list(ctx.hooks) == ["pre_tool_call"],
    "registers one pre_tool_call hook",
)
call = {
    "tool_name": "terminal",
    "args": {"command": "python3 bg_task.py start --title x"},
    "task_id": TEST,
    "turn_id": "t",
}
r = hook(**call, session_id=TEST)
expect(
    r
    and r["action"] == "block"
    and r["message"].startswith(
        "test session: not run (would have run terminal: python3 bg_task.py start"
    ),
    f"hook blocks, got {r}",
)
expect(
    hook(**call, session_id="iris-voice-1780000000000") is None,
    "a real voice session is left alone",
)
expect(
    hook(**call, session_id="20261210_091500_ab12") is None,
    "a Matrix session is left alone",
)
passing = {**call, "args": {"command": "bg_task.py list"}}
expect(hook(**passing, session_id=TEST) is None, "hook passes a read")
expect(
    hook(tool_name="x", args="junk", session_id=TEST)["action"] == "block",
    "junk args block",
)
expect(hook() is None, "no arguments at all")

# no session id from Hermes: the tool environment's id is used
os.environ["HERMES_SESSION_ID"] = TEST
expect(
    hook(tool_name="send_message", args={}) is not None,
    "falls back to HERMES_SESSION_ID",
)
os.environ["HERMES_SESSION_ID"] = "iris-voice-1"
expect(
    hook(tool_name="send_message", args={}) is None,
    "the fallback leaves a real session alone",
)
del os.environ["HERMES_SESSION_ID"]
expect(hook(tool_name="send_message", args={}) is None, "no id at all is left alone")

print(
    f"{len(ALLOWED) + len(BLOCKED) + len(READ) + len(WRITE)} table cases, {len(FAILURES)} failures"
)
sys.exit(1 if FAILURES else 0)
