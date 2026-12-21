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
    "ls ~/.hermes/skills/*/SKILL.md",
    "cat /etc/os-release | head -3",
    "python3 ~/.hermes/skills/iris-background/bg_task.py list",
    "python3 ~/.hermes/skills/iris-background/bg_task.py show job1 --steps 5",
    "bg_task.py list",
    "echo hi > /dev/null",
    "ls /nowhere 2>/dev/null",
    "ls 2>&1 | head",
    "ls &>/dev/null",
    "wc -l < /etc/hostname",
    "curl -s https://example.org/status",
    "curl -sSL -m 10 -H 'Accept: text/plain' https://example.org",
    "curl -sI https://example.org",
    "iris-lamp status",
    "iris-lamp list",
    "~/.local/bin/iris-lamp status",
    "iris-presence status",
    "iris-latency --since '2 hours ago'",
    "systemctl --user status hermes-gateway",
    "systemctl is-active iris-voice-relay",
    "systemctl --user list-units --type=service",
    "systemctl --user show hermes-gateway -p ActiveState",
    "git status",
    "git -C /srv/repo log -3",
    "git branch",
    "git branch --list 'feat/*'",
    "git diff HEAD~1",
    "git log --oneline -5",
    "journalctl --user -u iris-voice-relay -n 50 --no-pager",
    "journalctl -p err --since '1 hour ago'",
    "echo $(date)",
    'echo "now: $(date +%F)"',
    "echo 'rm -rf is a command' | wc -c",
    "grep -rn 'iris-lamp on' docs/",
    "rg -n foo docs",
    "find . -name '*.md' -newer x",
    "date +%FT%T",
    "date -u",
    "uname -a; id; whoami; hostname; uptime; free -m; df -h",
    "ps aux | grep iris",
    "command -v iris-lamp",
    "ip -br a",
    "ip route get 1.1.1.1",
    "ss -tlnp",
    "ping -c 1 example.org",
    "dig +short example.org",
    "sort -u list.txt | uniq -c | head",
    "jq .name package.json",
    "test -f x && echo yes",
    "[ -d /tmp ] && echo dir",
    "cd /tmp && ls",
    "echo 'a\nrm b'",
    'echo "it\'s fine"',
    'echo "it\'s $(date)"',
    "cat <(date)",
    "ls /usr/bin/ls",
]
# (command, a word its reason must hold)
BLOCKED = [
    (
        "python3 ~/.hermes/skills/iris-background/bg_task.py start --title t --goal x",
        "bg_task",
    ),
    ("bg_task.py cancel 3", "bg_task"),
    ("bg_task.py", "bg_task"),
    ("iris-lamp on", "iris-lamp"),
    ("iris-lamp", "iris-lamp"),
    ("iris-lamp warm --level 3", "iris-lamp"),
    ("iris-lamp --json on", "iris-lamp"),
    ("iris-presence away", "iris-presence"),
    ("iris-matrix-send -t matrix hello", "iris-matrix-send"),
    ("echo hi | iris-matrix-send", "iris-matrix-send"),
    ("hermes send -t matrix hi", "hermes"),
    ("systemctl --user restart hermes-gateway", "systemctl"),
    ("systemctl stop iris-listen", "systemctl"),
    ("systemctl", "systemctl"),
    ("playerctl play-pause", "playerctl"),
    ("iris-google calendar create --title x", "iris-google"),
    ("iris-mail send gmail --to a@example.org", "iris-mail"),
    ("iris-mail digest newsletters --deliver=matrix", "iris-mail"),
    ("iris-notify test", "iris-notify"),
    ("crontab -l", "crontab"),
    ("rm -rf /tmp/x", "rm"),
    ("mv a b", "mv"),
    ("kill 123", "kill"),
    ("echo hi > notes.txt", "redirects"),
    ("echo hi >> notes.txt", "redirects"),
    ("echo hi &> out.log", "redirects"),
    ("echo hi >| /tmp/f", "redirects"),
    ("echo hi>/tmp/f", "redirects"),
    ("cat a >b", "redirects"),
    ("ls | tee out.txt", "tee"),
    ("curl -X POST https://example.org", "curl"),
    ("curl -sX POST https://example.org", "curl"),
    ("curl -dstate=on https://example.org", "curl"),
    ("curl -s https://example.org -d@f", "curl"),
    ("curl --data=x https://example.org", "curl"),
    ("curl -o out.bin https://example.org", "curl"),
    ("curl -sSo /tmp/x https://example.org", "curl"),
    ("curl -sSLo /tmp/f https://example.org", "curl"),
    ("curl -T f https://example.org", "curl"),
    ("curl file:///etc/hostname", "curl"),
    ("wget -qO- https://example.org", "wget"),
    ("git push origin x", "git"),
    ("git commit -m x", "git"),
    ("git branch -D old", "git"),
    ("git diff --output=/tmp/f", "git"),
    ("git log --out=/tmp/f", "git"),
    ("git -c core.pager=x log", "git"),
    ("ssh host true", "ssh"),
    ("python3 -c 'print(1)'", "interpreter"),
    ("sed -i s/a/b/ f", "sed"),
    ("find . -delete", "find"),
    ("find . -fls out", "find"),
    ("find . -fprint0 out", "find"),
    ("find . -name x -exec rm '{}' +", "find"),
    ("journalctl --user --vacuum-time=1d", "journalctl"),
    # looked through: the effect hides behind a substitution or a chain
    ("echo $(rm x)", "rm"),
    ('echo "$(iris-lamp on)"', "iris-lamp"),
    ("echo `rm x`", "rm"),
    ("ls && rm x", "rm"),
    ("ls; iris-lamp on", "iris-lamp"),
    ("sleep 1 & iris-lamp on", "iris-lamp"),
    ("true |& iris-lamp on", "iris-lamp"),
    ("ls -la\niris-lamp on", "iris-lamp"),
    ("echo 'a\nb'\nrm x", "rm"),
    ("echo 'unterminated", "parsed"),
    ("iris-unknown-tool go", "iris-unknown-tool"),
    ("ir\\\nis-lamp on", "iris-lamp"),
]
# Every command here must be blocked (reason not checked). The first groups are the
# reproductions from the review of the earlier denylist matcher; each one passed it.
LEAKS = [
    # flag clusters and inline code
    "bash -lc 'iris-lamp on'",
    "sh -ec 'iris-lamp on'",
    "bash -xc 'rm -rf /tmp/x'",
    "fish -c 'rm x'",
    "python3 -Ic 'import os; os.remove(\"x\")'",
    "perl -ne 'unlink \"x\"'",
    "perl -pi.bak -e s/a/b/ f",
    "awk 'BEGIN{system(\"rm -rf /tmp/x\")}'",
    "uv run python -c 'x'",
    "uv run --script foo.py",
    "python3 -m pip install x",
    "cd ~/.hermes/skills/iris-background && python3 -m bg_task start x",
    # wrappers with options that take values
    "sudo -u someuser iris-lamp on",
    "env -u FOO iris-lamp on",
    "env -C /tmp rm -rf x",
    "env -S 'rm -rf /tmp/x'",
    "timeout -s KILL 5 iris-lamp on",
    "timeout 5 ls",
    "sudo -n true",
    "flock /tmp/l rm -rf x",
    "flock -n /tmp/l rm -rf x",
    "stdbuf -o L rm -rf /tmp/x",
    "xargs -I {} rm {}",
    "ls | xargs -d '\\n' rm",
    "ls | xargs rm",
    "watch -n1 'rm -rf /tmp/x'",
    "nohup bash script.sh &",
    "nice -n 5 iris-lamp on",
    "command rm x",
    "exec rm x",
    "eval rm x",
    # unlisted wrappers and stdin-fed shells
    "systemd-run --user --collect iris-lamp on",
    "systemd-run --user python3 bg_task.py start x",
    "tmux new -d 'iris-lamp on'",
    "script -qc 'iris-lamp on' /dev/null",
    "su -c 'iris-lamp on'",
    "busybox rm x",
    "coproc rm -rf /tmp/x",
    "trap 'rm -rf /tmp/x' EXIT",
    "echo 'iris-lamp on' | bash",
    "echo 'import os' | python3",
    "bash <<< 'iris-lamp on'",
    "python3 <<EOF\nimport os\nos.remove('x')\nEOF",
    "python3 - <<EOF\nprint(1)\nEOF",
    "cat <<EOF\nrm x\nEOF",
    "bash script.sh",
    "sh -c 'ls'",
    # substitutions and quoting
    'echo "it\'s $(rm -rf /tmp/x)"',
    'echo "it\'s `rm -rf /tmp/x`"',
    "cat <(rm -rf /tmp/x)",
    "diff <( rm -rf /tmp/x ) /dev/null",
    "echo <(iris-lamp on)",
    "tee >(iris-lamp on)",
    "echo $(echo ')'; rm x)",
    "echo ${x:-$(rm y)}",
    "echo $[1+1]",
    # computed program names, functions, assignments
    "a=rm; $a -rf /tmp/x",
    "$'\\x72m' -rf /tmp/x",
    "{rm,-rf,/tmp/x}",
    "/bin/r? -rf /tmp/x",
    "r\\m x",
    "'rm' x",
    "function f { rm -rf x; }; f",
    "f() { rm -rf x; }; f",
    "( rm x )",
    "{ rm x; }",
    "if true; then rm x; fi",
    "for f in a; do rm $f; done",
    "! rm x",
    "FOO=1 pkill x",
    "FOO=1 ls",
    "ls # ; rm x",
    "sort $x",
    "find . $(echo -delete)",
    "git status $(echo --output=x)",
    "curl $(echo -o) x",
    # redirections
    "echo hi 1>/tmp/f",
    "echo hi 2>>/tmp/f",
    "exec 3>/tmp/f",
    "echo hi >/dev/stderr",
    "echo hi > $f",
    "echo hi >&/tmp/f",
    "echo hi <>/tmp/f",
    "cat < /dev/tcp/example.org/80",
    "echo hi >",
    "[[ 3 > 2 ]] && echo y",
    # programs that write or act
    "cp -t /tmp f",
    "gzip /tmp/f",
    "tar -xf a.tar",
    "sort -o out in",
    "sort -ro out in",
    "sort --output=out in",
    "uniq in out",
    "file -C -m x",
    "rg --pre 'rm x' foo",
    "sed 's/a/b/w /tmp/out' f",
    "sed -n -e 1p f",
    "less f",
    "date -s '2026-01-01'",
    "date 010100002026",
    "hostname newname",
    "ping example.org",
    "ping -f -c 1 example.org",
    "ip addr add 10.0.0.1/24 dev lo",
    "ip route flush all",
    "ss -K",
    "dig -f batch.txt",
    "busctl --user call org.bluez /x y.z WriteValue",
    "pw-cli set-param 1 Props '{mute:false}'",
    "pw-metadata 0 default.audio.source x",
    "wpctl set-mute @DEFAULT_AUDIO_SOURCE@ 0",
    "wpctl status",
    "gh pr merge 1",
    "gh issue create",
    "hermes chat -q 'turn the lamp on'",
    "hermes -p iris send hi",
    "hermes --profile x send hi",
    "hermes gateway restart",
    "hermes skills install x",
    "hermes cron add x",
    "hermes --version",
    "claude -p 'do it'",
    "printf '{}' | socat - UNIX-CONNECT:/run/user/1000/matrix-outbox.sock",
    "printf '{}' | nc -U /tmp/outbox.sock",
    "make",
    "at now",
    "kill -0 123",
    "iris-dash",
]

FAILURES = []


def expect(ok, what):
    if not ok:
        print("FAIL", what)
        FAILURES.append(what)


for cmd in ALLOWED:
    got = guard.command_verdict(cmd)
    expect(got is None, f"should be allowed: {cmd!r} (got {got!r})")
for cmd in LEAKS:
    expect(guard.command_verdict(cmd) is not None, f"should be blocked: {cmd!r}")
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

# the tool environment's HERMES_SESSION_ID is process-wide and no longer consulted
os.environ["HERMES_SESSION_ID"] = TEST
expect(
    hook(tool_name="send_message", args={}) is None,
    "HERMES_SESSION_ID is not a way to find a test session",
)
del os.environ["HERMES_SESSION_ID"]
expect(hook(tool_name="send_message", args={}) is None, "no id at all is left alone")

# context compression renames the session; the conversation id is the lineage root
RENAMED = "20261211_101500_ab12cd"
r = hook(**call, session_id=RENAMED, conversation_id=TEST)
expect(r and r["action"] == "block", f"a renamed test session is still guarded, {r}")
expect(
    hook(**passing, session_id=RENAMED, conversation_id=TEST) is None,
    "a renamed test session may still read",
)
expect(
    hook(**call, session_id=RENAMED, conversation_id="iris-voice-1780000000000")
    is None,
    "a real session with a conversation id is left alone",
)
expect(
    hook(**call, session_id=RENAMED, conversation_id=None) is None,
    "a renamed session with no conversation id is left alone (documented limit)",
)

# an error while judging blocks inside a test session and stays silent outside one
real = guard.tool_problem
guard.tool_problem = lambda *a, **k: 1 / 0
try:
    r = guard.check("terminal", {"command": "ls"}, TEST)
    expect(r and r["action"] == "block", f"an error blocks in a test session, {r}")
    expect(
        guard.check("terminal", {"command": "ls"}, "iris-voice-1") is None,
        "an error outside a test session changes nothing",
    )
finally:
    guard.tool_problem = real
real = guard._judge
guard._judge = lambda *a, **k: 1 / 0
expect(
    "ZeroDivisionError" in (guard.command_verdict("ls") or ""),
    "an error in the matcher is a block",
)
guard._judge = real
expect(guard.command_verdict("ls") is None, "the matcher works again")

# nesting too deep for the lexer is a block, not a RecursionError
for text in ("echo " + "$(" * 3000 + ")" * 3000, "echo " + '"$(' * 700 + '"' * 700):
    expect(guard.command_verdict(text) is not None, "very deep nesting is blocked")
expect(
    guard.check("terminal", {"command": "$(" * 200 + ")" * 200}, TEST) is not None,
    "deep nesting blocks through the hook",
)
expect(
    guard.tool_problem("terminal", {}) is not None
    and guard.tool_problem("terminal", {"cmd": "rm x"}) is not None,
    "a terminal call with no command is blocked",
)

print(
    f"{len(ALLOWED) + len(BLOCKED) + len(LEAKS) + len(READ) + len(WRITE)} table cases, {len(FAILURES)} failures"
)
sys.exit(1 if FAILURES else 0)
