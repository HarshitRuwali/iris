# ruff: noqa: N999  (Hermes plugin directories are hyphenated by convention)
"""Keep a relay test session from changing anything outside its own run.

A voice relay test session (a spool file with ``"test": true``, see "The spool directory"
in docs/voice/data-flow.md) is meant to only log what would have run. The relay keeps that
promise for its own local commands, but a test session still starts a real Hermes run, and
Hermes can call tools that act: start a background helper that announces its result out
loud, switch the lamp, post to Matrix, write a file. This plugin closes that gap from a
``pre_tool_call`` hook.

In a session whose id starts with ``iris-voice-test-`` (the id the relay gives a test run:
``f"{SESSION}-test-{ms}"``) every tool call is checked against an allowlist of read-only
tools. A call that is not on it is blocked with a result that reads like a log line, so the
model can still answer with what it would have done::

    test session: not run (would have run terminal: iris-lamp on)

Allowed: web search and extract, session search, tool search and describe, skill listing and
viewing, file read and search, vision and video analysis, process listing and logs, cron job
listing, read-only T3 MCP calls (thread, project, environment and issue reads), and
``terminal`` commands that ``command_verdict`` finds free of side effects. Everything else is
blocked, including a tool this plugin has never heard of: when unsure, block.
``execute_code`` is always blocked, because arbitrary code cannot be judged from its text.

Any other session (a real voice session ``iris-voice-<ms>``, a Matrix session, a cron run)
is untouched: the hook returns after one string comparison.

This is a guard inside the agent, not a sandbox: a shell command the matcher does not
recognise (an unknown script that writes a file) still runs. The shell matcher is a
denylist of the commands Iris is known to use for effects.

Config (``~/.hermes/config.yaml``)::

    plugins:
      enabled:
        - test-session-guard
"""

from __future__ import annotations

import json
import os
import re
import shlex
from typing import Any

# The relay's test session id is f"{SESSION}-test-{stamp}" with SESSION = "iris-voice".
TEST_PREFIX = "iris-voice-test-"

# Tools with no effect outside the run.
READ_ONLY_TOOLS = frozenset(
    {
        "web_search",
        "web_extract",
        "session_search",
        "tool_search",
        "tool_describe",
        "skills_list",
        "skill_view",
        "read_file",
        "search_files",
        "vision_analyze",
        "video_analyze",
    }
)

# Read-only calls of the T3 Code MCP server, by tool name without the server prefix
# (Hermes names an MCP tool ``mcp__<server>__<tool>``).
T3_READ_ONLY = frozenset(
    {
        "t3_thread_list",
        "t3_thread_read",
        "t3_thread_search",
        "t3_thread_wait",
        "t3_environment_links",
        "t3_environment_read",
        "t3_project_list",
        "t3_project_read",
        "t3_worktree_list",
        "t3_worktree_status",
        "t3_mcp_servers_read",
        "t3_theme_read",
        "t3_preview_list",
        "list_issues",
        "read_issue",
        "list_thread_issues",
        "list_thread_pull_requests",
        "pull_request_list",
        "pull_request_read",
        "task_status",
        "list_scheduled_tasks",
        "orchestrator_capabilities",
    }
)

CRON_TOOLS = frozenset({"cronjob", "cronjob_manage"})
CRON_READ_ACTIONS = frozenset({"list"})
PROCESS_READ_ACTIONS = frozenset({"list", "poll", "log", "status"})
SHELL_TOOLS = frozenset({"terminal"})
# Never judged from their text.
ALWAYS_BLOCKED = frozenset({"execute_code", "code_execution"})

_MAX_SUMMARY = 120
_MAX_DEPTH = 4  # nested substitutions and `bash -c` payloads


# ---- the shell matcher ----------------------------------------------------------------

# Programs that change something whatever their arguments.
_BLOCKED_PROGRAMS = frozenset(
    {
        "rm", "rmdir", "mv", "cp", "ln", "touch", "mkdir", "chmod", "chown", "chgrp",
        "truncate", "dd", "shred", "install", "rsync", "tee", "sponge",
        "kill", "pkill", "killall", "crontab", "at", "ssh", "scp", "sftp", "playerctl",
        "spotify", "spotifyd", "spt", "iris-matrix-send", "iris-tts", "iris-notify",
        "iris-phone", "sendmail", "mail", "notify-send", "wall", "paplay", "aplay",
        "pactl", "amixer", "wpctl", "nmcli", "reboot", "shutdown", "poweroff", "halt",
        "apt", "apt-get", "dpkg", "snap", "pip", "pip3", "npm", "pnpm", "yarn", "gem",
        "source", ".", "docker", "podman", "mount", "umount", "useradd", "usermod",
        "passwd", "ufw", "iptables", "nft",
    }
)  # fmt: skip
# Interpreters: running a script file is not judged, inline code is blocked.
_INTERPRETERS = frozenset(
    {
        "python",
        "python3",
        "perl",
        "ruby",
        "node",
        "php",
        "lua",
        "bash",
        "sh",
        "zsh",
        "dash",
    }
)
_INLINE_FLAGS = frozenset({"-c", "-e", "-E", "-r", "-"})
# Programs that run the command that follows them; the matcher looks through them.
_WRAPPERS = frozenset(
    {
        "sudo", "doas", "env", "nohup", "nice", "ionice", "timeout", "time", "command",
        "exec", "setsid", "stdbuf", "xargs", "watch", "flock", "builtin", "chronic",
    }
)  # fmt: skip
_KEYWORDS = frozenset(
    {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}"}
)
_SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_NUMBER_RE = re.compile(r"^\d+(\.\d+)?[smhd]?$")
_FD_DUP_RE = re.compile(r"^(\d+|-)$")
_OPERATOR_CHARS = set("();<>|&")

_SYSTEMCTL_READ = frozenset(
    {"status", "is-active", "is-enabled", "is-failed", "show", "cat", "help"}
)
_GIT_READ = frozenset(
    {
        "status", "log", "diff", "show", "ls-files", "rev-parse", "describe", "blame",
        "grep", "shortlog", "ls-remote", "cat-file", "rev-list", "name-rev",
    }
)  # fmt: skip
# Verbs that make `iris-google` or `iris-mail` act, anywhere in the arguments.
_GOOGLE_MAIL_EFFECT = frozenset(
    {
        "create", "add", "insert", "update", "patch", "edit", "delete", "remove", "rm",
        "send", "reply", "forward", "move", "trash", "archive", "label", "mark", "write",
        "set", "accept", "decline", "import", "draft", "unsubscribe",
    }
)  # fmt: skip
# iris-* commands judged above (or known read-only); any other is blocked.
_IRIS_CHECKED = frozenset({"iris-lamp", "iris-presence", "iris-latency"})
_HERMES_EFFECT = frozenset({"send", "cron", "plugins", "config", "update"})
_BG_READ = frozenset({"list", "show"})
_LAMP_READ = frozenset({"status", "list"})
_HTTP_WRITE_FLAGS = frozenset(
    {
        "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii",
        "-F", "--form", "--form-string", "-T", "--upload-file", "--json",
    }
)  # fmt: skip
_HTTP_WRITE_PREFIXES = ("--data", "--form", "--json", "--upload", "--post")
_HTTP_METHODS_OK = frozenset({"GET", "HEAD", "OPTIONS"})


def _basename(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _substitutions(command: str) -> list[str]:
    """The text inside every ``$(...)`` and backtick pair, outside single quotes."""
    found: list[str] = []
    i, n, single = 0, len(command), False
    while i < n:
        c = command[i]
        if c == "\\" and not single:
            i += 2
            continue
        if c == "'":
            single = not single
        elif not single and command.startswith("$(", i):
            depth, j = 1, i + 2
            while j < n and depth:
                depth += (command[j] == "(") - (command[j] == ")")
                j += 1
            found.append(command[i + 2 : j - 1 if depth == 0 else j])
            i += 2  # keep scanning inside, so a nested one is found by recursion too
            continue
        elif not single and c == "`":
            j = command.find("`", i + 1)
            end = n if j < 0 else j
            found.append(command[i + 1 : end])
            i = end + 1
            continue
        i += 1
    return found


def _newlines_to_semicolons(command: str) -> str:
    """``command`` with each newline outside quotes turned into ``;``, since a newline ends
    a simple command like a semicolon does (shlex would read it as plain whitespace). A
    heredoc body is read as commands too: over-blocking, the safe side."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        c = command[i]
        if c == "\\" and quote != "'" and i + 1 < len(command):
            out.append(command[i : i + 2])
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "\n":
            c = ";"
        out.append(c)
        i += 1
    return "".join(out)


def _split(command: str) -> list[list[str]] | None:
    """Simple commands of ``command`` as word lists, operators kept as their own words
    inside ``_redirect_problem``'s view; None when it cannot be tokenised."""
    lexer = shlex.shlex(
        _newlines_to_semicolons(command), posix=True, punctuation_chars=True
    )
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return None
    commands: list[list[str]] = [[]]
    for word in words:
        chars = set(word)
        if word and chars <= _OPERATOR_CHARS and not chars & {"<", ">"}:
            commands.append([])  # ; | || && & ( ) end a simple command
        else:
            commands[-1].append(word)
    return [c for c in commands if c]


def _redirect_problem(words: list[str]) -> str | None:
    """Why a redirection in this simple command writes to a file, else None."""
    for i, word in enumerate(words):
        if not word or not set(word) <= {"<", ">", "&"} or ">" not in word:
            continue
        target = words[i + 1] if i + 1 < len(words) else ""
        if word.endswith("&") and _FD_DUP_RE.match(target):
            continue  # 2>&1, >&-
        if target == "/dev/null":
            continue
        return f"redirects output to {target or 'a file'}"
    return None


def _skip_wrapper(words: list[str]) -> list[str]:
    """``words`` without its wrapper, the wrapper's options and its VAR=value or number
    arguments."""
    rest = words[1:]
    while rest and (
        rest[0].startswith("-")
        or _ASSIGN_RE.match(rest[0])
        or _NUMBER_RE.match(rest[0])
    ):
        rest = rest[1:]
    return rest


def _first_arg(words: list[str]) -> str:
    """The first word that is not an option."""
    return next((w for w in words if not w.startswith("-")), "")


def _method_problem(name: str, args: list[str]) -> str | None:
    """Why a curl or wget call sends a method other than GET, HEAD or OPTIONS, else None."""
    for i, arg in enumerate(args):
        flag, _, inline = arg.partition("=")
        if arg in {"-X", "--request", "--method"} or flag in {"--request", "--method"}:
            method = inline or (args[i + 1] if i + 1 < len(args) else "")
        elif arg.startswith("-X") and len(arg) > 2:
            method = arg[2:]
        else:
            continue
        if method.upper() not in _HTTP_METHODS_OK:
            return f"{name} uses method {method or '?'}"
    return None


def _wget_problem(args: list[str]) -> str | None:
    """wget saves a file unless it writes to standard output (``-O -``, ``-qO-``)."""
    to_stdout = any(re.fullmatch(r"-[A-Za-z]*O-", a) for a in args) or any(
        a == "-" and re.fullmatch(r"-[A-Za-z]*O", args[i - 1])
        for i, a in enumerate(args)
    )
    if not (to_stdout or "--spider" in args):
        return "wget writes a file"
    if any(a in {"--output-document", "-P", "-r", "-m", "-b"} for a in args):
        return "wget writes a file"
    return None


def _curl_problem(args: list[str]) -> str | None:
    """curl with a body or an output file."""
    for arg in args:
        flag = arg.partition("=")[0]
        if re.fullmatch(r"-[A-Za-z]*[dFT]", arg):
            return "curl sends a body"
        if arg in {"-o", "-O", "--output", "--remote-name"}:
            return "curl writes a file"
        if arg in _HTTP_WRITE_FLAGS or flag.startswith(_HTTP_WRITE_PREFIXES):
            return "curl sends a body"
    return None


def _http_problem(name: str, args: list[str]) -> str | None:
    """Why a curl or wget call is not a plain GET, else None."""
    own = _wget_problem(args) if name == "wget" else _curl_problem(args)
    return own or _method_problem(name, args)


def _bg_task_problem(words: list[str]) -> str | None:
    """A ``bg_task.py`` word anywhere (it is often the argument of ``python3``) starts or
    changes a job unless its subcommand is ``list`` or ``show``."""
    for i, word in enumerate(words):
        if _basename(word) == "bg_task.py":
            sub = _first_arg(words[i + 1 :])
            if sub not in _BG_READ:
                return f"bg_task.py {sub or '(no subcommand)'} starts or changes a background job"
    return None


def _iris_problem(name: str, rest: list[str]) -> str | None:
    """The ``iris-*`` commands: lamp, presence, Google and mail judged by subcommand, any
    other one blocked."""
    sub = _first_arg(rest)
    if name == "iris-lamp":
        return None if sub in _LAMP_READ else "iris-lamp changes the lamp"
    if name == "iris-presence":
        return None if sub == "status" else "iris-presence changes the presence state"
    if name in {"iris-google", "iris-mail"}:
        return _account_problem(name, rest)
    return None if name in _IRIS_CHECKED else f"{name} is not known to be read-only"


def _account_problem(name: str, rest: list[str]) -> str | None:
    effect = next((w for w in rest if w.lower() in _GOOGLE_MAIL_EFFECT), "")
    if effect:
        return f"{name} {effect} acts on the account"
    if name == "iris-mail" and _first_arg(rest) not in {"fetch", "digest"}:
        return "iris-mail subcommand is not a read"
    if "--deliver" in rest and rest[rest.index("--deliver") + 1 :][:1] != ["stdout"]:
        return "iris-mail --deliver posts the result"
    return None


def _systemctl_problem(rest: list[str]) -> str | None:
    sub = _first_arg([w for w in rest if w not in {"--user", "--system", "--now"}])
    if sub in _SYSTEMCTL_READ or sub.startswith("list-"):
        return None
    return f"systemctl {sub or '(no subcommand)'} changes units"


def _git_problem(rest: list[str]) -> str | None:
    rest = _git_args(rest)
    sub = rest[0] if rest else ""
    if sub in _GIT_READ:
        return None
    if sub in {"branch", "remote", "config", "tag"} and not _write_flags(rest):
        return None
    return f"git {sub or '(no subcommand)'} changes things"


def _file_tool_problem(name: str, rest: list[str]) -> str | None:
    """``sed -i`` and ``find`` with an action."""
    if name == "sed" and any(
        re.fullmatch(r"-[A-Za-z]*i.*|--in-place.*", w) for w in rest
    ):
        return "sed -i edits a file"
    acts = {"-delete", "-exec", "-execdir", "-ok", "-fprint", "-fprintf"}
    if name == "find" and any(w in acts for w in rest):
        return "find acts on the files it finds"
    return None


def _program_problem(words: list[str], depth: int) -> str | None:
    """Why this simple command has an effect, else None."""
    while words and (_ASSIGN_RE.match(words[0]) or words[0] in _KEYWORDS):
        words = words[1:]
    if not words:
        return None
    name = _basename(words[0])
    rest = words[1:]
    if name in _WRAPPERS:
        inner = _skip_wrapper(words)
        return _program_problem(inner, depth) if inner else None
    if name == "eval":
        return _command_problem(" ".join(rest), depth + 1)
    if name in _SHELLS and "-c" in rest[:3] and rest.index("-c") + 1 < len(rest):
        return _command_problem(rest[rest.index("-c") + 1], depth + 1)
    return _bg_task_problem(words) or _named_problem(name, rest)


def _named_problem(name: str, rest: list[str]) -> str | None:
    """Why the program ``name`` with arguments ``rest`` has an effect, else None."""
    if name in _BLOCKED_PROGRAMS:
        return f"{name} changes things"
    if name in _INTERPRETERS and any(w in _INLINE_FLAGS for w in rest):
        return f"{name} runs inline code"
    if name == "hermes" and _first_arg(rest) in _HERMES_EFFECT:
        return f"hermes {_first_arg(rest)} changes things"
    if name.startswith("iris-"):
        return _iris_problem(name, rest)
    simple = {
        "systemctl": lambda: _systemctl_problem(rest),
        "git": lambda: _git_problem(rest),
        "curl": lambda: _http_problem("curl", rest),
        "wget": lambda: _http_problem("wget", rest),
    }
    own = simple[name]() if name in simple else None
    return own or _file_tool_problem(name, rest)


def _git_args(args: list[str]) -> list[str]:
    """``args`` of a git call without the global options that precede the subcommand."""
    rest = list(args)
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in {"-C", "-c"} else rest[1:]
    return rest


def _write_flags(args: list[str]) -> bool:
    """For ``git branch|remote|config|tag``: any argument beyond a read flag or a
    list-style subcommand means the call may create, delete or set something."""
    plain = [a for a in args[1:] if not a.startswith("-")]
    flags = [a for a in args[1:] if a.startswith("-")]
    if args[0] in {"remote"}:
        return bool(plain) and plain[0] not in {"show", "get-url"}
    if args[0] == "config":
        return not any(f in {"--get", "--list", "-l", "--get-all"} for f in flags)
    if args[0] == "tag":
        return bool(plain) or any(f in {"-d", "-a", "-s", "-f", "-m"} for f in flags)
    return bool(plain) or any(
        f in {"-d", "-D", "-m", "-M", "-c", "-C", "-f"} for f in flags
    )


def _command_problem(command: str, depth: int = 0) -> str | None:
    if depth > _MAX_DEPTH:
        return "nested too deeply to judge"
    simple = _split(command)
    if simple is None:
        return "cannot be parsed"
    for words in simple:
        problem = _redirect_problem(words) or _program_problem(words, depth)
        if problem:
            return problem
    for inner in _substitutions(command):
        problem = _command_problem(inner, depth + 1)
        if problem:
            return problem
    return None


def command_verdict(command: str) -> str | None:
    """Why a shell command may change something outside the run, or None when it looks
    read-only. Pure: the same text always gives the same answer."""
    if not isinstance(command, str):
        return "command is not text"
    return _command_problem(command)


# ---- tool calls -----------------------------------------------------------------------


def _mcp_tool(tool_name: str) -> tuple[str, str] | None:
    """(server, tool) of ``mcp__<server>__<tool>``, else None."""
    if not tool_name.startswith("mcp__"):
        return None
    server, sep, tool = tool_name[5:].partition("__")
    return (server, tool) if sep and server and tool else None


def _args(args: Any) -> dict:
    return args if isinstance(args, dict) else {}


def _bridge_calls(args: dict) -> list[tuple[str, dict]] | None:
    """The (name, arguments) pairs of a ``tool_call`` bridge call, None when malformed."""
    raw = args.get("calls")
    if raw is None:
        raw = [{"name": args.get("name"), "arguments": args.get("arguments")}]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw, strict=False)
        except ValueError:
            return None
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        return None
    calls: list[tuple[str, dict]] = []
    for entry in raw:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            return None
        inner = entry.get("arguments")
        if isinstance(inner, str):
            try:
                inner = json.loads(inner, strict=False)
            except ValueError:
                return None
        calls.append((entry["name"], inner if isinstance(inner, dict) else {}))
    return calls


def _bridge_problem(args: dict, depth: int) -> str | None:
    """Tool Search's ``tool_call`` runs other tools: each one it names is judged too, and a
    bridge inside a bridge is not followed."""
    calls = _bridge_calls(args) if depth == 0 else None
    if calls is None:
        return "tool_call could not be read"
    for name, inner in calls:
        problem = tool_problem(name, inner, depth + 1)
        if problem:
            return problem
    return None


def tool_problem(tool_name: str, args: Any, depth: int = 0) -> str | None:
    """Why a tool call may have an effect outside the run, or None when it is read-only.
    ``""`` is never returned: an unknown tool gets a reason of its own."""
    a = _args(args)
    if tool_name in READ_ONLY_TOOLS:
        return None
    if tool_name == "tool_call":
        return _bridge_problem(a, depth)
    if tool_name in SHELL_TOOLS:
        return command_verdict(a.get("command", ""))
    if tool_name in CRON_TOOLS:
        return (
            None
            if a.get("action") in CRON_READ_ACTIONS
            else "it changes or runs a cron job"
        )
    if tool_name == "process_manage":
        return (
            None if a.get("action") in PROCESS_READ_ACTIONS else "it acts on a process"
        )
    mcp = _mcp_tool(tool_name)
    server, tool = mcp if mcp else ("t3", tool_name)
    if re.fullmatch(r"t3[-_]?(code)?", server.lower()) and tool in T3_READ_ONLY:
        return None
    if tool_name in ALWAYS_BLOCKED:
        return "its effect cannot be judged"
    return "it is not known to be read-only"


def _summary(tool_name: str, args: Any) -> str:
    """A short one-line account of the call's arguments."""
    a = _args(args)
    if tool_name == "tool_call":
        calls = _bridge_calls(a) or []
        text = "; ".join(f"{n}: {_summary(n, i)}" for n, i in calls)
    elif isinstance(a.get("command"), str):
        text = a["command"]
    else:
        text = ", ".join(
            f"{k}={v}" for k, v in a.items() if isinstance(v, (str, int, float, bool))
        )
    text = " ".join(text.split())
    return text if len(text) <= _MAX_SUMMARY else text[:_MAX_SUMMARY] + " ..."


def is_test_session(session_id: Any) -> bool:
    return isinstance(session_id, str) and session_id.startswith(TEST_PREFIX)


def check(tool_name: str, args: Any, session_id: Any = "") -> dict | None:
    """A block directive for a side-effecting call in a test session, else None."""
    if not is_test_session(session_id):
        return None
    if tool_problem(tool_name, args) is None:
        return None
    what = _summary(tool_name, args)
    shown = f"{tool_name}: {what}" if what else tool_name
    return {
        "action": "block",
        "message": f"test session: not run (would have run {shown})",
    }


def _pre_tool_call(
    tool_name: str = "", args: Any = None, session_id: str = "", **_: Any
) -> dict | None:
    # Hermes hands the hook the session id; the tool environment carries the same value.
    return check(tool_name, args, session_id or os.environ.get("HERMES_SESSION_ID", ""))


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _pre_tool_call)
