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

The shell check is an allowlist and fails closed: a ``terminal`` command passes only when
every simple command in it is a program on a short read-only list (``cat``, ``ls``, ``grep``,
``git status``, ``systemctl status``, a plain ``curl`` GET, ``iris-lamp status``, ...) called
with arguments the matcher proves harmless, and it redirects output nowhere but /dev/null.
Wrappers (``sudo``, ``env``, ``xargs``, ``timeout`` ...), interpreters (``python3``, ``bash``,
``sed``, ``awk`` ...), heredocs, shell functions, computed program names and anything the
matcher cannot parse with confidence are blocked. If the check itself raises, the call is
blocked, not let through.

A test session is recognised by the session id Hermes passes to the hook or by the
conversation id (the root of the compression lineage, which Hermes keeps when it renames a
session on context compression). This is a guard inside the agent, not a sandbox: a tool on
the allowlist runs with its own effects (``git status`` may refresh the index; a GET of a
URL that acts on GET acts), and a Hermes that passes neither id for a renamed session would
not be recognised.

Config (``~/.hermes/config.yaml``)::

    plugins:
      enabled:
        - test-session-guard
"""

from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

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
_MAX_DEPTH = 4  # nested `$(...)`, backtick and `<(...)` bodies
_MAX_COMMAND = 4000  # characters; a longer command is not judged


# ---- the shell matcher ----------------------------------------------------------------
#
# The matcher is an allowlist and fails closed. A command passes only when it lexes with
# confidence into simple commands, every one of which is a program on `_PROGRAMS` called
# with arguments its checker proves read-only, with no redirection except to /dev/null.
# Anything else is blocked: an unknown program, a wrapper (sudo, env, xargs, ...), an
# interpreter, a shell function, a heredoc, a program name the shell would compute, text it
# cannot parse. The reason names what stopped it.


class _Block(Exception):
    """The command cannot be shown to be read-only; the message says why."""


class _Word(NamedTuple):
    text: str
    dyn: bool  # the shell decides its value: $var, $(...), a glob or a brace
    tilde: bool  # starts with an unquoted ~


_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
_REDIRECT_OPS = (">>", ">&", ">|", ">", "<<<", "<<-", "<<", "<>", "<&", "<")
_SYSTEM_BIN = re.compile(r"^/(usr/)?(local/)?s?bin/[^/]+$")
_USER_BIN = re.compile(r"^(~|/home/[A-Za-z0-9_.-]+)/\.local/bin/[^/]+$")
_BG_TASK = re.compile(
    r"^(~|/home/[A-Za-z0-9_.-]+)/\.hermes/skills/iris-background/bg_task\.py$"
)
_NETWORK_DEVICE = ("/dev/tcp/", "/dev/udp/")


class _Lexer:
    """Splits a command into simple commands of literal words, and judges each
    substitution body on the way (see `_judge`). Raises `_Block` on anything it is not
    sure of: unbalanced quotes, ``${``, a comment, a subshell, a heredoc, nesting past
    `_MAX_DEPTH`."""

    def __init__(self, text: str, depth: int):
        if depth > _MAX_DEPTH:
            raise _Block("nested too deeply to judge")
        self.s, self.n, self.i, self.depth = text, len(text), 0, depth
        self.commands: list[list[_Word]] = []
        self.words: list[_Word] = []
        self.redirect: str | None = None  # operator waiting for its target word
        self._reset_word()

    def _reset_word(self) -> None:
        self.buf: list[str] = []
        self.started = self.dyn = self.glob = self.tilde = self.quoted = False

    # -- words and commands

    def add(self, text: str) -> None:
        self.buf.append(text)
        self.started = True

    def end_word(self) -> None:
        if not self.started:
            return
        text = "".join(self.buf)
        glob = self.glob and text not in {"[", "]"}  # `[ -f x ]` is the test program
        word = _Word(text, self.dyn or glob, self.tilde)
        self._reset_word()
        if self.redirect is None:
            self.words.append(word)
        else:
            op, self.redirect = self.redirect, None
            self.check_target(op, word)

    def end_command(self) -> None:
        self.end_word()
        if self.redirect is not None:
            raise _Block("redirection without a target")
        if self.words:
            self.commands.append(self.words)
        self.words = []

    def check_target(self, op: str, word: _Word) -> None:
        if "<" in op:
            if word.text.startswith(_NETWORK_DEVICE):
                raise _Block("redirects input from a network device")
            if op == "<&" and not re.fullmatch(r"\d+|-", word.text):
                raise _Block("redirects input from a descriptor it cannot judge")
            return
        if word.dyn:
            raise _Block("redirects output to a file named by the shell")
        if op == ">&" and re.fullmatch(r"\d+|-", word.text):
            return  # 2>&1, >&-
        if word.text != "/dev/null":
            raise _Block(f"redirects output to {word.text or 'a file'}")

    # -- the scan

    def run(self) -> list[list[_Word]]:
        while self.i < self.n:
            self.step(self.s[self.i])
        self.end_command()
        return self.commands

    def step(self, c: str) -> None:
        if c in " \t":
            self.end_word()
            self.i += 1
        elif c in "\n;":
            self.end_command()
            self.i += 1
        elif c in "|&":
            self.operator(c)
        elif c in "<>":
            self.redirection()
        elif c in "()":
            raise _Block("a subshell, group or function is not judged")
        elif c == "#" and not self.started:
            raise _Block("a comment hides text from the matcher")
        elif c in "\\'\"`$":
            self.quoted_or_expanded(c)
        else:
            self.plain(c)

    def operator(self, c: str) -> None:
        if c == "&":
            self.ampersand()
        else:
            self.end_command()
            self.i += 2 if self.s[self.i + 1 : self.i + 2] in {"|", "&"} else 1

    def quoted_or_expanded(self, c: str) -> None:
        if c == "\\":
            self.escape()
        elif c == "'":
            end = self.s.find("'", self.i + 1)
            if end < 0:
                raise _Block("cannot be parsed (unbalanced quote)")
            self.add(self.s[self.i + 1 : end])
            self.quoted = True
            self.i = end + 1
        elif c == '"':
            self.double_quoted()
        elif c == "`":
            self.backtick()
        else:
            self.dollar()

    def plain(self, c: str) -> None:
        if c == "~" and not self.started:
            self.tilde = True
        elif c in "*?[{}":
            self.glob = True
        self.add(c)
        self.i += 1

    def escape(self) -> None:
        if self.i + 1 >= self.n:
            raise _Block("cannot be parsed (trailing backslash)")
        nxt = self.s[self.i + 1]
        if nxt != "\n":  # backslash-newline joins lines
            self.add(nxt)
            self.quoted = True
        self.i += 2

    def ampersand(self) -> None:
        s, i = self.s, self.i
        if s.startswith("&>", i):  # &> and &>> send both streams to a file
            self.end_word()
            op = "&>>" if s.startswith("&>>", i) else "&>"
            self.redirect = ">"
            self.i += len(op)
            return
        self.end_command()
        self.i += 2 if s.startswith("&&", i) else 1

    def redirection(self) -> None:
        s, i = self.s, self.i
        digits = "".join(self.buf)
        if self.started and digits.isdigit() and not (self.dyn or self.quoted):
            self._reset_word()  # an fd prefix: 2>/dev/null
        else:
            self.end_word()
        if s.startswith(("<(", ">("), i):  # process substitution
            inner, self.i = self.scan_paren(i + 2)
            self.judge(inner)
            self.add("")
            self.dyn = True
            return
        op = next(o for o in _REDIRECT_OPS if s.startswith(o, i))
        if op in {"<<<", "<<-", "<<", "<>"}:
            raise _Block(
                "a heredoc, here-string or read-write redirection is not judged"
            )
        self.redirect = op
        self.i += len(op)

    def dollar(self) -> None:
        s, i = self.s, self.i
        if s.startswith("$(", i):
            inner, self.i = self.scan_paren(i + 2)
            self.judge(inner)
            self.add("")
        elif s.startswith(("${", "$["), i):
            raise _Block("a ${...} or $[...] expansion is not judged")
        else:
            self.add("$")
            self.i += 1
        self.dyn = True

    def backtick(self) -> None:
        end = self.find_backtick(self.i + 1)
        inner = re.sub(r"\\([`$\\])", r"\1", self.s[self.i + 1 : end])
        self.judge(inner)
        self.add("")
        self.dyn = True
        self.i = end + 1

    def double_quoted(self) -> None:
        s = self.s
        self.i += 1
        self.started = self.quoted = True
        while True:
            if self.i >= self.n:
                raise _Block("cannot be parsed (unbalanced quote)")
            c = s[self.i]
            if c == '"':
                self.i += 1
                return
            if c == "\\":
                if self.i + 1 >= self.n:
                    raise _Block("cannot be parsed (trailing backslash)")
                nxt = s[self.i + 1]
                if nxt in '$`"\\':
                    self.add(nxt)
                elif nxt != "\n":
                    self.add("\\" + nxt)
                self.i += 2
            elif c == "$":
                self.dollar()
            elif c == "`":
                self.backtick()
            else:
                self.add(c)
                self.i += 1

    # -- nested text

    def find_backtick(self, start: int) -> int:
        j = start
        while j < self.n:
            if self.s[j] == "\\":
                j += 2
            elif self.s[j] == "`":
                return j
            else:
                j += 1
        raise _Block("cannot be parsed (unbalanced backtick)")

    def skip_double(self, j: int) -> int:
        """Index after the double-quoted string whose opening quote is at ``j``."""
        s = self.s
        j += 1
        while j < self.n:
            c = s[j]
            if c == "\\":
                j += 2
            elif c == '"':
                return j + 1
            elif s.startswith("$(", j):
                j = self.scan_paren(j + 2)[1]
            elif c == "`":
                j = self.find_backtick(j + 1) + 1
            else:
                j += 1
        raise _Block("cannot be parsed (unbalanced quote)")

    def scan_paren(self, start: int) -> tuple[str, int]:
        """(text, index after) of the body of a ``(...)`` opened just before ``start``,
        reading quotes, nested ``$(`` and backticks the way the shell does."""
        s, j, depth = self.s, start, 1
        while j < self.n:
            c = s[j]
            if c == "\\":
                j += 2
            elif c == "'":
                end = s.find("'", j + 1)
                if end < 0:
                    break
                j = end + 1
            elif c == '"':
                j = self.skip_double(j)
            elif c == "`":
                j = self.find_backtick(j + 1) + 1
            else:
                depth += (c == "(") - (c == ")")
                j += 1
                if depth == 0:
                    return s[start : j - 1], j
        raise _Block("cannot be parsed (unbalanced parenthesis)")

    def judge(self, inner: str) -> None:
        _judge(inner, self.depth + 1)


# ---- the programs ---------------------------------------------------------------------


def _basename(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _no_dyn(args: list[_Word]) -> list[str]:
    if any(a.dyn for a in args):
        raise _Block(
            "an argument is built by the shell (a variable, glob or substitution)"
        )
    return [a.text for a in args]


def _split_options(
    name: str,
    args: list[str],
    flags: frozenset[str],
    valued: frozenset[str] = frozenset(),
) -> list[str]:
    """The positional arguments of ``args`` once every option is accepted: an option is
    allowed only when listed in ``flags`` (no value), or in ``valued`` (takes the next
    word, or follows ``=`` or, for a short option, directly). Single-letter flags may be
    clustered (``-sSL``). Any other option raises ``_Block``."""
    positional: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            positional += args[i:]
            break
        if not arg.startswith("-") or arg == "-":
            positional.append(arg)
        elif arg.startswith("--"):
            i += _long_option(name, arg, args, i, flags, valued)
        else:
            i += _short_options(name, arg, args, i, flags, valued)
    return positional


def _long_option(name, arg, args, i, flags, valued) -> int:
    """Extra words ``--opt`` takes (0 or 1), or ``_Block`` for an option not listed."""
    opt, eq, _ = arg.partition("=")
    if opt in flags and not eq:
        return 0
    if opt not in valued:
        raise _Block(f"{name} {opt} is not known to be read-only")
    if eq:
        return 0
    if i >= len(args):
        raise _Block(f"{name} {opt} needs a value")
    return 1


def _short_options(name, arg, args, i, flags, valued) -> int:
    """The same for a cluster of short options such as ``-sSL`` or ``-m10``."""
    for k, letter in enumerate(arg[1:], start=2):
        opt = "-" + letter
        if opt in flags:
            continue
        if opt not in valued:
            raise _Block(f"{name} {opt} is not known to be read-only")
        if k < len(arg):
            return 0  # the rest of the cluster is the value
        if i >= len(args):
            raise _Block(f"{name} {opt} needs a value")
        return 1
    return 0


def _sets(*names: str) -> frozenset[str]:
    return frozenset(names)


# Programs whose every argument is harmless data: no option of theirs writes a file or
# runs a program, so an argument the shell builds (a glob, `$(date)`) cannot change that.
_DATA_PROGRAMS = _sets(
    "cat", "head", "tail", "tac", "ls", "wc", "stat", "grep", "egrep", "fgrep", "cut",
    "tr", "jq", "echo", "printf", "du", "df", "free", "uptime", "uname", "id", "whoami",
    "ps", "pgrep", "which", "true", "false", "pwd", "test", "[", "sleep", "cd",
    "basename", "dirname", "realpath", "readlink", "sha256sum", "md5sum", "seq", "nproc",
)  # fmt: skip


def _check_date(args: list[_Word]) -> None:
    words = _no_dyn(args)
    plain = _sets("-u", "--utc", "--universal", "-R", "--rfc-email")
    i = 0
    while i < len(words):
        w = words[i]
        i += 1
        if w in {"-d", "-r"}:
            i += 1
        elif not (
            w in plain
            or w.startswith("+")
            or re.fullmatch(r"-I\w*|--iso-8601(=\w+)?|--rfc-3339=\w+", w)
            or re.match(r"--(date|reference)=", w)
        ):
            raise _Block(f"date {w} may set the clock")


def _check_hostname(args: list[_Word]) -> None:
    ok = _sets("-f", "-s", "-i", "-I", "-d", "-A", "-a", "-y", "--fqdn", "--short")
    if _split_options("hostname", _no_dyn(args), ok):
        raise _Block("hostname with a name sets it")


def _check_uniq(args: list[_Word]) -> None:
    words = _no_dyn(args)
    ok = _sets("-c", "-d", "-D", "-i", "-u", "-z")
    if len(_split_options("uniq", words, ok)) > 1:
        raise _Block("uniq with an output file writes it")


def _check_sort(args: list[_Word]) -> None:
    for w in _no_dyn(args):
        if w.startswith(("--output", "--compress")):
            raise _Block("sort writes or runs a program")
        if w.startswith("-") and not w.startswith("--") and "o" in w:
            raise _Block("sort -o writes a file")


def _check_file(args: list[_Word]) -> None:
    for w in _no_dyn(args):
        if w == "--compile" or (
            w.startswith("-") and not w.startswith("--") and "C" in w
        ):
            raise _Block("file -C writes a magic file")


def _check_rg(args: list[_Word]) -> None:
    for w in _no_dyn(args):
        if w.startswith(("--pre", "--hostname-bin")):
            raise _Block("rg runs a program on the files")


def _check_find(args: list[_Word]) -> None:
    acts = _sets(
        "-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0",
        "-fprintf", "-fls",
    )  # fmt: skip
    if any(w in acts for w in _no_dyn(args)):
        raise _Block("find acts on the files it finds")


def _check_command(args: list[_Word]) -> None:
    words = _no_dyn(args)
    if not words or words[0] not in {"-v", "-V"}:
        raise _Block("command runs a program")


_CURL_FLAGS = _sets(
    "-s", "-S", "-L", "-I", "-i", "-k", "-f", "-v", "-4", "-6", "-g", "--silent",
    "--show-error", "--location", "--head", "--include", "--insecure", "--fail",
    "--verbose", "--compressed", "--globoff", "--ipv4", "--ipv6", "--no-progress-meter",
)  # fmt: skip
_CURL_VALUED = _sets(
    "-m", "--max-time", "--connect-timeout", "--retry", "-H", "--header", "-A",
    "--user-agent",
)  # fmt: skip


def _check_curl(args: list[_Word]) -> None:
    """A plain GET (or HEAD with -I): no body, no method flag, no output file, no config
    file, http or https URLs only."""
    urls = _split_options("curl", _no_dyn(args), _CURL_FLAGS, _CURL_VALUED)
    if any(not re.match(r"https?://", u) for u in urls):
        raise _Block("curl is allowed for http and https URLs only")


# An option after `git`'s subcommand is allowed unless it is (a prefix of, git accepts
# unambiguous abbreviations) or extends one of these: they write a file or run a program.
_GIT_DANGEROUS = ("--output", "--ext-diff", "--textconv", "--exec", "--open-files")
_GIT_SUBCOMMANDS = _sets(
    "status", "log", "show", "diff", "rev-parse", "ls-files", "describe", "branch"
)
_GIT_BRANCH_FLAGS = _sets(
    "-l", "--list", "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose",
    "--show-current", "--no-color", "--color", "--merged", "--no-merged",
    "--contains", "--no-contains", "--sort", "--format",
)  # fmt: skip


def _git_subcommand(words: list[str]) -> tuple[str, list[str]]:
    """(subcommand, its arguments) once the global options are skipped."""
    i = 0
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "-C" and i + 1 < len(words):
            i += 2
        elif words[i] in {"--no-pager", "--no-optional-locks", "-P"}:
            i += 1
        else:
            raise _Block(f"git {words[i]} is not known to be read-only")
    return (words[i], words[i + 1 :]) if i < len(words) else ("", [])


def _git_dangerous(rest: list[str]) -> None:
    for w in rest:
        if w == "--":
            return
        opt = w.split("=", 1)[0]
        long_opt = opt.startswith("--") and len(opt) >= 3
        if long_opt and any(
            d.startswith(opt) or opt.startswith(d) for d in _GIT_DANGEROUS
        ):
            raise _Block(f"git {opt} writes a file or runs a program")


def _check_git(args: list[_Word]) -> None:
    sub, rest = _git_subcommand(_no_dyn(args))
    if sub not in _GIT_SUBCOMMANDS:
        raise _Block(f"git {sub or '(no subcommand)'} is not known to be read-only")
    _git_dangerous(rest)
    if sub == "branch":
        listing = any(w in {"-l", "--list"} for w in rest)
        positional = [w for w in rest if not w.startswith("-")]
        flags = [w.split("=", 1)[0] for w in rest if w.startswith("-")]
        if any(f not in _GIT_BRANCH_FLAGS for f in flags) or (
            positional and not listing
        ):
            raise _Block("git branch with that argument may change a branch")


_SYSTEMCTL_READ = _sets(
    "status", "is-active", "is-enabled", "is-failed", "show", "cat",
)  # fmt: skip
_SYSTEMCTL_FLAGS = _sets(
    "--user", "--system", "--no-pager", "--no-legend", "-l", "--full", "-a", "--all",
    "-q", "--quiet", "--value", "--failed", "--plain", "--no-ask-password",
)  # fmt: skip
_SYSTEMCTL_VALUED = _sets(
    "-n", "--lines", "-t", "--type", "-p", "--property", "--state", "-o", "--output"
)


def _check_systemctl(args: list[_Word]) -> None:
    positional = _split_options(
        "systemctl", _no_dyn(args), _SYSTEMCTL_FLAGS, _SYSTEMCTL_VALUED
    )
    sub = positional[0] if positional else ""
    if sub not in _SYSTEMCTL_READ and not sub.startswith("list-"):
        raise _Block(f"systemctl {sub or '(no subcommand)'} may change units")


_JOURNAL_FLAGS = _sets(
    "--user", "--system", "--no-pager", "-r", "--reverse", "-k", "--dmesg", "-x", "-q",
    "--quiet", "-a", "--all", "--utc", "--case-sensitive", "-b", "--boot", "--no-hostname",
)  # fmt: skip
_JOURNAL_VALUED = _sets(
    "-u", "--unit", "--user-unit", "-n", "--lines", "-o", "--output", "-p",
    "--priority", "-S", "--since", "-U", "--until", "-g", "--grep", "-t", "--identifier",
)  # fmt: skip


def _check_journalctl(args: list[_Word]) -> None:
    positional = _split_options(
        "journalctl", _no_dyn(args), _JOURNAL_FLAGS, _JOURNAL_VALUED
    )
    if any(not re.fullmatch(r"[A-Za-z_]+=\S+|\+", p) for p in positional):
        raise _Block("journalctl takes only field matches")


_IP_FLAGS = _sets(
    "-4", "-6", "-br", "-brief", "-s", "-j", "-json", "-p", "-d", "-o", "-c"
)


def _check_ip(args: list[_Word]) -> None:
    words = _no_dyn(args)
    i = 0
    while i < len(words) and words[i] in _IP_FLAGS:
        i += 1
    obj = words[i] if i < len(words) else ""
    verb = words[i + 1] if i + 1 < len(words) else "show"
    if obj not in {"a", "addr", "address", "l", "link", "r", "route", "n", "neigh"}:
        raise _Block(f"ip {obj or '(no object)'} is not known to be read-only")
    if verb not in {"show", "list", "ls", "get"}:
        raise _Block(f"ip {obj} {verb} may change the network")
    if any(not re.fullmatch(r"[A-Za-z0-9_.:/-]+", w) for w in words[i + 2 :]):
        raise _Block("ip arguments are not plain words")


_SS_LONG = _sets("--numeric", "--listening", "--all", "--processes", "--tcp", "--udp")


def _check_ss(args: list[_Word]) -> None:
    for w in _no_dyn(args):
        if w.startswith("--"):
            ok = w in _SS_LONG
        elif w.startswith("-") and w != "-":
            ok = bool(
                re.fullmatch(r"-[tuwxnlpaoeimsHOr46]+", w)
            )  # not -K (kill), -D, -F
        else:
            ok = bool(re.fullmatch(r"[A-Za-z0-9_.:/=-]+", w))
        if not ok:
            raise _Block(f"ss {w} is not known to be read-only")


def _check_ping(args: list[_Word]) -> None:
    words = _no_dyn(args)
    hosts = _split_options(
        "ping", words, _sets("-4", "-6", "-n", "-q"), _sets("-c", "-W", "-w")
    )
    if not any(w == "-c" or re.fullmatch(r"-c\d+", w) for w in words):
        raise _Block("ping without -c never stops")
    if len(hosts) != 1 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", hosts[0]):
        raise _Block("ping takes one plain host name")


def _check_dns(args: list[_Word]) -> None:
    if any(w.startswith("-f") for w in _no_dyn(args)):
        raise _Block("dns lookup reads a batch file")


def _check_lamp(args: list[_Word]) -> None:
    words = _no_dyn(args)
    if len(words) != 1 or words[0].lower() not in {"status", "list"}:
        raise _Block("iris-lamp changes the lamp (only status and list read)")


def _check_presence(args: list[_Word]) -> None:
    if _no_dyn(args) != ["status"]:
        raise _Block("iris-presence changes the presence state (only status reads)")


def _check_latency(args: list[_Word]) -> None:
    words = _no_dyn(args)
    if words and not (
        (len(words) == 2 and words[0] == "--since")
        or (len(words) == 1 and words[0].startswith("--since="))
    ):
        raise _Block("iris-latency takes only --since")


def _check_bg_task(args: list[_Word]) -> None:
    words = _no_dyn(args)
    if not words or words[0] not in {"list", "show"}:
        raise _Block(
            f"bg_task.py {words[0] if words else '(no subcommand)'} "
            "starts or changes a background job"
        )


def _check_python(args: list[_Word]) -> None:
    """The one script a test session may run through an interpreter: bg_task.py list|show.
    Any other use of python is inline or unknown code."""
    if not args or not _BG_TASK.match(args[0].text) or args[0].dyn:
        raise _Block("an interpreter runs code the matcher cannot judge")
    _check_bg_task(args[1:])


_PROGRAMS: dict[str, Any] = {
    **dict.fromkeys(_DATA_PROGRAMS, None),
    "date": _check_date,
    "hostname": _check_hostname,
    "uniq": _check_uniq,
    "sort": _check_sort,
    "file": _check_file,
    "rg": _check_rg,
    "find": _check_find,
    "command": _check_command,
    "curl": _check_curl,
    "git": _check_git,
    "systemctl": _check_systemctl,
    "journalctl": _check_journalctl,
    "ip": _check_ip,
    "ss": _check_ss,
    "ping": _check_ping,
    "dig": _check_dns,
    "host": _check_dns,
    "nslookup": _check_dns,
    "iris-lamp": _check_lamp,
    "iris-presence": _check_presence,
    "iris-latency": _check_latency,
    "bg_task.py": _check_bg_task,
    "python3": _check_python,
    "python": _check_python,
}


def _program_name(word: _Word) -> str:
    """The program a command word names, or ``_Block`` when it is not a plain name or one
    of the few places a program may live."""
    if word.dyn:
        raise _Block("the program name is built by the shell")
    text = word.text
    if _ASSIGN_RE.match(text):
        raise _Block("a variable assignment is not judged")
    if "/" not in text:
        return text
    if _SYSTEM_BIN.match(text) or (
        _USER_BIN.match(text) and (word.tilde or text.startswith("/"))
    ):
        return _basename(text)
    if _BG_TASK.match(text):
        return "bg_task.py"
    raise _Block(f"{text} is not a program the matcher knows")


def _check_simple(words: list[_Word]) -> None:
    name = _program_name(words[0])
    if name not in _PROGRAMS:
        raise _Block(f"{name} is not known to be read-only")
    args = words[1:]
    check = _PROGRAMS[name]
    if check is None:
        return
    check(args)


def _judge(command: str, depth: int) -> None:
    for words in _Lexer(command, depth).run():
        _check_simple(words)


def command_verdict(command: str) -> str | None:
    """Why a shell command cannot be shown to be read-only, or None when it can. Pure: the
    same text always gives the same answer. Fails closed: text that cannot be parsed with
    confidence, or that makes the matcher itself fail, is blocked."""
    if not isinstance(command, str):
        return "command is not text"
    if len(command) > _MAX_COMMAND:
        return "command is too long to judge"
    if any((ord(c) < 32 and c not in "\t\n") or ord(c) == 127 for c in command):
        return "command holds control characters"
    try:
        _judge(command, 0)
    except _Block as why:
        return str(why)
    except Exception as err:  # noqa: BLE001  fail closed, never open
        return f"cannot be judged ({type(err).__name__})"
    return None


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
        command = a.get("command")
        if not isinstance(command, str):
            return "terminal call has no command to judge"
        return command_verdict(command)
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


def _in_test_run(session_id: Any, conversation_id: Any) -> bool:
    """A test run is known by its session id, or by its conversation id: Hermes gives a
    session that context compression renamed a new session id, and keeps the root of the
    compression lineage (the original ``iris-voice-test-<ms>``) as the conversation id."""
    return is_test_session(session_id) or is_test_session(conversation_id)


def check(
    tool_name: str, args: Any, session_id: Any = "", conversation_id: Any = ""
) -> dict | None:
    """A block directive for a side-effecting call in a test session, else None. Outside a
    test session this is two string comparisons. Inside one, an error while judging blocks
    the call."""
    if not _in_test_run(session_id, conversation_id):
        return None
    try:
        if tool_problem(tool_name, args) is None:
            return None
        what = _summary(tool_name, args)
        shown = f"{tool_name}: {what}" if what else tool_name
    except Exception:  # noqa: BLE001  fail closed
        shown = str(tool_name)[:_MAX_SUMMARY]
    return {
        "action": "block",
        "message": f"test session: not run (would have run {shown})",
    }


def _pre_tool_call(
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
    conversation_id: str = "",
    **_: Any,
) -> dict | None:
    return check(tool_name, args, session_id, conversation_id)


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _pre_tool_call)
