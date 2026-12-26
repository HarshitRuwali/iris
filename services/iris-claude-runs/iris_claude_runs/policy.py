"""The voice rules Hermes enforces in plugins and in its persona, ported to Claude's hooks.

One function, `Policy.decide`, judges every tool call. The server calls it from a
PreToolUse hook (which can refuse a call whatever the permission mode) and again from the
`can_use_tool` callback (the second layer, reached for anything the hook did not allow
outright), so a hook that crashes cannot let a call through.

The rules, in order:

1. Shell commands that elevate (sudo, pkexec, doas, su): the sudo-approval-gate plugin's own
   `check` recognises them. By default they are refused outright (the service's unit sets
   NoNewPrivileges, so `sudo` could not run anyway); `elevation="ask"` turns a match into an
   approval request, which only the tests use. A command that matches an `approvals.deny`
   glob of the Hermes config is refused in either mode.
2. Destructive work (deleting, moving or truncating files or data, force pushes, merging or
   closing on GitHub, killing processes or stopping services, containers, reboots,
   uninstalling, arbitrary Python that deletes): refused with a pointer to Matrix. A spoken
   yes cannot show who said it, so it is never asked by voice (the t3-code skill's rule).
3. Installs (packages, plugins, skills, MCP servers, `npx`-style runners, a downloaded
   script that is then run): refused until approved in Matrix, which no voice run can
   receive.
4. Secret files are neither read nor written. Everything under `~/.hermes` and
   `~/.config/iris` is secret except the skills directory and `SOUL.md`, as are `~/.ssh`,
   `~/.gnupg`, `~/.claude.json`, `~/.config/*/credentials*` and files named like keys, tokens
   or `.env`. Paths are resolved first (`~`, `$HOME`, relative paths after a `cd`, symlinks).
5. Write, Edit and NotebookEdit only work inside the run's own work directory.
6. Plans (off unless `plans`) turn 2 and 3 round: a shell command runs without asking only
   when it is known to just look (`readonly.py`), and everything else, root included, needs a
   yes. Where there is a read-only sandbox (`locked.py`) scripts and files in the work folder
   run without asking too: they cannot reach anything else. `ProposePlan` asks the owner once for a whole job, and
   after the yes runs exactly the commands it listed, once, in an empty folder that holds only
   the files the plan carries, which the owner is shown whole. A deny glob or a secret file is refused even then. A command that only looks is never asked about.
7. MCP tools are allowed by name (read-only T3 tools and memory reads, plus any glob in
   `mcp_allow`); every other MCP tool is refused, and so is an unknown tool.

This is a guard inside the agent, not a sandbox: anything running outside it can still do
all of this, and a command can be written that no pattern matches.
"""

from __future__ import annotations

import fnmatch
import hashlib
import importlib.util
import logging
import os
import pathlib
import re
import shlex
import types
from typing import Any, NamedTuple

import yaml

from . import readonly

_log = logging.getLogger("iris_claude_runs.policy")

SHELL_TOOLS = frozenset({"Bash"})
WRITE_TOOLS = frozenset({"Write", "Edit", "NotebookEdit"})
FILE_TOOLS = frozenset({"Read", "Grep", "Glob"}) | WRITE_TOOLS
# Built-in tools with no file or shell argument to judge.
OPEN_TOOLS = frozenset(
    {
        "WebFetch",
        "WebSearch",
        "Skill",
        "Agent",
        "Task",
        "TodoWrite",
        "a2a_call",
        "a2a_status",
        "a2a_ask_all",
    }
)
PLAN_TOOL = "ProposePlan"
# Claude's shell tool is the plugins' "terminal" tool.
PLUGIN_TOOL = "terminal"
MAX_SEGMENTS = (
    200  # shell segments of one command that are matched against the deny globs
)
ELEVATIONS = ("refuse", "ask")

DESTRUCTIVE_REPLY = (
    "That one needs your go-ahead in Matrix. Do not run it and do not ask about it by "
    "voice: answer 'That one needs your go-ahead in Matrix.' and stop."
)
PLAN_REPLY = (
    "This is not known to only look. If it does only look, do it with plain commands (grep, "
    "jq, awk, curl without -X or -d) and no script. If it changes something, it needs the "
    "owner's yes: finish the read-only checks, then "
    "call ProposePlan once with every command the job needs; after a yes it runs them. "
    "Do not look for another way to do it without asking."
)
PLAN_REPLY_LOCKED = (
    "This was not run: it is not known to only look. Looking is free, also through ssh, and "
    "so are scripts (python3, perl, node) on this machine and files in your working folder, "
    "by relative names; a script has no network, so save what it needs with curl -o first. "
    "If this changes something else, it needs the owner's yes: finish the read-only checks, "
    "then call ProposePlan once with every command the job needs. "
    "Do not look for another way to do it without asking."
)
INSTALL_REPLY = (
    "Installing needs approval in Matrix. Post one Matrix message (iris-matrix-send) with "
    "what it is, its source, the exact version and why, then end the turn; by voice say in "
    "one sentence that it is waiting for approval in Matrix. Do not run the install."
)
SECRET_REPLY = (
    "That file holds a secret. Sensitive information is mentioned, never read out or kept: "
    "say only that it exists."
)
SUDO_REPLY = (
    "Commands as root are not run by this assistant (it cannot elevate). Do not retry or "
    "rephrase it: answer 'That one needs your go-ahead in Matrix.' and stop."
)

_SERVICES = r"(?:hermes-gateway|iris-listen|iris-tts|iris-voice-relay|iris-claude-runs)"
DESTRUCTIVE = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(?<![\w-])(?:rm|rmdir|shred|unlink|dd|truncate)\s",
        r"(?<![\w-])mv\s",
        r"\bfind\b[^\n|;&]*\s-delete\b",
        r"\bgit\s+push\b[^\n;&|]*(?:\s-f\b|--force)",
        r"\bgit\s+push\b[^\n;&|]*\b(?:main|master)\b",
        r"\bgit\s+(?:reset\s+--hard|clean\s+-\w*f|branch\s+-D|checkout\s+--\s)",
        r"\bgh\s+[^\n;&|]*\b(?:merge|delete|close)\b",
        r"\bgh\s+api\b[^\n;&|]*(?:-X|--method)[\s=]*(?:DELETE|PUT|PATCH)\b",
        r"(?<![\w.-])(?:pkill|killall|kill)\s",
        r"\bcrontab\b[^\n;&|]*\s-\w*r\b",
        r"\b(?:mkfs\S*|wipefs|fdisk|sfdisk|sgdisk|parted|cryptsetup)\b",
        r"\b(?:chmod|chown|chgrp)\b[^\n;&|]*\s(?:-\w*R\w*|--recursive)\b",
        r"(?<![\w-])(?:shutdown|reboot|poweroff|halt)\b",
        r"\bsystemctl\b[^\n;&|]*\b(?:reboot|poweroff|halt|kexec|isolate)\b",
        r"\bsystemctl\b[^\n;&|]*\b(?:stop|disable|mask|kill|restart|reload|try-restart)\b",
        r"\bsystemctl\b[^\n;&|]*\s(?:start|enable|unmask|edit|set-property|revert)\b",
        rf"\bservice\s+{_SERVICES}\s+(?:stop|restart)\b",
        (
            r"\b(?:docker|podman)(?:-compose)?\s[^\n;&|]*?(?<=\s)"
            r"(?:rm|rmi|prune|kill|down|run|exec|create|up|stop|restart|start|update|rename)(?=\s|$)"
        ),
        # A shell handed to another host. A plain connection test (/dev/tcp, nc -z) is not one.
        r"(?<![\w-])(?:ba|z|da|k)?sh\s+(?:-\w+\s+)*-\w*i\w*\b[^\n]*/dev/(?:tcp|udp)/",
        r"(?<![\w-])(?:nc|ncat|netcat)\b[^\n;&|]*(?:\s-\w*[ec]\w*\s+\S*sh\b|--(?:sh-)?exec\b)",
        r"\b(?:drop\s+(?:table|database|schema)|truncate\s+table)\b",
        r"\bdelete\s+from\b",
        (
            r"\b(?:apt(?:-get)?|dnf|yum|zypper|pacman|brew|snap)\s+(?:-\S+\s+)*"
            r"(?:remove|purge|autoremove|uninstall|erase|-R\S*)\b"
        ),
        r"\b(?:pip3?|pipx|npm|pnpm|yarn|cargo|gem)\s+(?:-\S+\s+)*uninstall\b",
        # Interpreters used as a one-line deleter, mover or process launcher.
        (
            r"\bpython[\d.]*\s+(?:-\S+\s+)*-c\b[\s\S]*"
            r"(?:rmtree|unlink|\.remove\(|rmdir|os\.system|subprocess|os\.exec|os\.spawn|"
            r"os\.popen|os\.rename|os\.replace|os\.kill|shutil\.move|__import__)"
        ),
        (
            r"\b(?:node|perl|ruby)\s+(?:-\S+\s+)*-e\b[\s\S]*"
            r"(?:rmSync|rmdirSync|unlinkSync|child_process|unlink|rmtree|system|exec|spawn)"
        ),
    )
]
# Changes to hosts, guests, storage, network and accounts. A dry run is not one.
DRY = r"(?![^\n;&|]*\s(?:--check|-C|--syntax-check|--list-\w+|--version|--help|--dry-run)\b)"
INFRA = [
    re.compile(p)
    for p in (
        (
            r"(?<![\w-])(?:qm|pct)\s+(?!(?:list|config|status|showcmd|pending|listsnapshot|help)\b)"
            r"[a-z]"
        ),
        r"(?<![\w-])(?:pvesh\s+(?:create|set|delete)|pveum\s+\S+\s+(?:add|modify|delete))\b",
        r"(?<![\w-])(?:vzdump|qmrestore|pct\s+restore|proxmox-backup-client\s+(?:restore|prune))\b",
        rf"(?<![\w-])ansible-playbook\b{DRY}\s",
        (
            rf"(?<![\w-])ansible\s{DRY}[^\n;&|]*(?:-m|--module-name)[\s=]*(?:\w+\.)*(?:copy|file|"
            r"lineinfile|blockinfile|replace|template|apt|dnf|yum|package|pip|service|systemd|"
            r"systemd_service|user|group|authorized_key|cron|mount|reboot|get_url|unarchive|"
            r"docker_\w+|community\S+)\b"
        ),
        r"(?<![\w-])(?:terraform|tofu)\s+(?:-\S+\s+)*(?:apply|destroy|import|taint|state\s+(?:rm|mv|push))\b",
        (
            r"(?<![\w-])kubectl\s+(?:-\S+\s+)*(?:delete|apply|create|patch|scale|drain|cordon|uncordon|"
            r"taint|label|annotate|edit|replace|set|exec|cp|rollout\s+(?:restart|undo|pause|resume))\b"
        ),
        r"(?<![\w-])helm\s+(?:install|upgrade|uninstall|rollback)\b",
        (
            r"(?<![\w-])(?:zfs|zpool)\s+(?:destroy|create|set|rollback|rename|receive|promote|"
            r"add|remove|attach|detach|replace|offline|online|clear|labelclear|import|export|upgrade)\b"
        ),
        r"(?<![\w-])(?:lv|vg|pv)(?:remove|create|reduce|extend|resize|change|rename|convert)\b",
        r"(?<![\w-])(?:resize2fs|xfs_growfs|e2fsck|fsck\S*|swapoff|umount|mount\s+-)\b",
        r"(?<![\w-])ip6?tables(?:-restore\b|\s[^\n;&|]*(?<!\S)-(?:A|D|I|R|F|X|P|N|Z)\b)",
        r"(?<![\w-])nft\s+(?:-\S+\s+)*(?:add|delete|flush|insert|replace|create|-f)\b",
        r"(?<![\w-])(?:ufw|firewall-cmd)\s+(?!status\b|--list|--get|--state)\S",
        r"(?<![\w-])ip\s+(?:-\S+\s+)*(?:link|addr|address|route|rule|neigh)\s+(?:add|del|delete|set|change|replace|flush)\b",
        r"(?<![\w-])tailscale\s+(?:up|down|set|logout|login|serve|funnel|cert|switch|update)\b(?!\s+status)",
        r"(?<![\w-])(?:useradd|usermod|userdel|groupadd|groupdel|adduser|deluser|chpasswd|visudo|ssh-copy-id)\b",
        r"(?<![\w-])passwd\b(?!\s+(?:-S|--status)\b)(?=\s|$)",
        r"(?<![\w-])crontab\s+(?!-l\b|-u\s+\S+\s+-l\b)\S",
        r"(?<![\w-])sed\s+(?:-\S+\s+)*(?:-\w*i|--in-place)",
        r">{1,2}\s*/(?!dev/(?:null|stdout|stderr|tcp/|udp/)|tmp/)\S",
        r"(?<![\w-])tee\s+(?:-\S+\s+)*/(?!dev/null|tmp/)",
        r"(?<![\w-])(?:cp|install|scp|rsync)\s[^\n;&|]*\s\S*:?/(?:etc|usr|opt|root|boot|var)/\S*\s*(?:$|\n)",
        r"\bcurl\b[^\n;&|]*\s(?:-X|--request)[\s=]*(?:POST|PUT|PATCH|DELETE)\b",
        r"\bcurl\b(?![^\n;&|]*\s(?:-G|--get)\b)[^\n;&|]*\s(?:-d|--data\S*|--json|-F|--form|-T|--upload-file)[\s=]",
        r"\bjournalctl\b[^\n;&|]*\s--(?:vacuum|rotate|relinquish|setup|update)",
        r"(?<![\w-])(?:hostnamectl|timedatectl|localectl)\s+set-",
        r"(?<![\w-])(?:update-grub|update-initramfs|grub-install|proxmox-boot-tool\s+\w*(?:init|refresh))\b",
    )
]
INSTALL = [
    re.compile(p, re.IGNORECASE)
    for p in (
        (
            r"\b(?:apt(?:-get)?|dnf|yum|zypper|pacman|brew|snap|flatpak)\s+(?:-\S+\s+)*"
            r"(?:install|add|reinstall|upgrade|full-upgrade|dist-upgrade|-S\S*)\b"
        ),
        r"\bdpkg\s+(?:-\S+\s+)*(?:-i|--install)\b",
        r"\bpip3?\b[^\n;&|]*\binstall\b",
        r"\bpython3?\s+-m\s+pip\s+install\b",
        r"\buv\s+(?:pip\s+install|tool\s+install|add|sync)\b",
        r"(?<![\w-])(?:uvx|npx|pipx\s+run|bunx)\s",
        r"\b(?:npm|pnpm|yarn|bun)\s+(?:-\S+\s+)*(?:exec|dlx|x)\b",
        r"\b(?:pipx|cargo|go|gem|bun)\s+(?:-\S+\s+)*(?:install|add)\b",
        r"\b(?:npm|pnpm|yarn)\s+(?:-\S+\s+)*(?:i|install|add|ci)\b",
        r"\bhermes\s+(?:plugins?|skills?|mcp)\s+(?:\S+\s+)*(?:install|add|enable)\b",
        r"\b(?:curl|wget)\b[^\n]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b",
        r"(?:\$|<)\(\s*(?:curl|wget)\b",
    )
]
# A downloaded file that is then run.
DOWNLOAD = re.compile(r"\b(?:curl|wget)\b", re.IGNORECASE)
RUN_FILE = re.compile(
    r"(?<![\w-])(?:ba|z|da|k)?sh\s+(?!-c\b)[^\s-]"
    r"|(?<![\w-])(?:eval|source)\s"
    r"|(?:^|[;&|(]\s*)\./\S"
    r"|\bchmod\s+\+?[ugoa]*x\b",
    re.IGNORECASE | re.MULTILINE,
)

# Names that mark a secret wherever the file lives (matched on a resolved path).
SECRET_NAMES = [
    re.compile(p)
    for p in (
        r"recovery-key",
        r"(?:^|/)auth\.json$",
        r"^/proc/[^/]+/(?:task/[^/]+/)?(?:environ|mem|root|cwd|fd)(?:/|$)",
        r"(?:^|/)mcp-tokens(?:/|$)",
        r"(?:^|/)\.env(?:\.(?!example$|sample$|template$)[^/]*|[*?][^/]*)?$",
        r"(?:^|/)[^/]*token[^/]*\.json$",
        r"\.(?:key|pem|p12)$",
        r"(?:^|/)\.netrc$",
        r"(?:^|/)\.git-credentials$",
        r"(?:^|/)\.credentials\.json$",
        r"(?:^|/)\.config/gh/hosts\.yml$",
        r"(?:^|/)\.(?:aws|kube|docker)/(?:credentials|config)(?:/|$)",
    )
]
# The same names as they appear inside a shell command's text (quoted code, redirects).
SECRET_TEXT = [
    re.compile(p)
    for p in (
        r"recovery-key",
        r"(?<![\w.-])auth\.json\b",
        r"/proc/\S*(?:environ|/mem\b|/root\b|/cwd\b|/fd\b)",
        r"claude-runs[\w.-]*(?:\.env|\.token)",
        r"a2a-peers",
        r"mcp-tokens",
        r"(?:^|[\s/'\"=:<>])\.env(?!\.(?:example|sample|template)\b)(?!\w)",
        r"token[\w.-]*\.json\b",
        r"[\w.-]+\.(?:key|pem|p12)\b",
        r"(?:^|[\s/'\"=:<>])\.netrc\b",
        r"\.claude\.json\b",
        r"\.git-credentials\b",
        r"\.credentials\.json\b",
        r"gh/hosts\.yml\b",
        r"\.config/[^/\s]+/credentials",
    )
]
# Paths inside a command's text (python code, here-docs, quoted strings).
PATH_IN_TEXT = re.compile(r"(?:~|\$\{?HOME\}?|/)[^\s'\"`;|&<>()=,]*")
# Tools that run what their configuration says. (`python3 -m json.tool` loads a json.py that
# lies where it is started.)
RUNS_ITS_FILES = re.compile(
    r"\b(?:ansible|terraform|tofu|helm|kubectl|npm|git|gh)\b|\bansible-|\bjson\.tool\b"
)
# Commands that read everything below a directory they are given.
TREE_READERS = frozenset(
    {"grep", "egrep", "fgrep", "rg", "ag", "ack", "tar", "cp", "rsync", "zip", "scp"}
)
GLOB_CHARS = "*?["
FILE_KEYS = ("file_path", "path", "notebook_path")
PLAN_FILES_MAX = 6000  # characters of scripts that are still read before a yes
# MCP tools that only read, by tool name (the part after `mcp__<server>__`).
MCP_READ_ONLY = frozenset(
    {
        # T3 Code
        "t3_thread_list",
        "t3_thread_read",
        "t3_thread_search",
        "t3_project_list",
        "t3_project_read",
        "t3_environment_links",
        "t3_environment_read",
        "t3_worktree_list",
        "t3_worktree_status",
        "t3_preview_list",
        "t3_theme_read",
        "list_issues",
        "read_issue",
        "list_thread_issues",
        "list_thread_pull_requests",
        "pull_request_list",
        "pull_request_read",
        "read_pull_request_guide",
        "ci_logs",
        "task_status",
        "orchestrator_capabilities",
        "list_scheduled_tasks",
        "device_list",
        # memory
        "memory_search",
        "memory_status",
        "memory_profile",
        "memory_recall",
        "memory_episodes",
    }
)


class Decision(NamedTuple):
    """The verdict on one tool call: kind is "allow", "deny" or "approve". `message` is what
    the model is told (a refusal) or what an approval question says; `command` is the
    redacted text shown with an approval request; `rule_key` identifies the exact command."""

    kind: str
    message: str = ""
    command: str = ""
    rule_key: str = ""


ALLOW = Decision("allow")


def load_plugin(path: pathlib.Path, name: str) -> types.ModuleType | None:
    """Import a Hermes plugin's __init__.py by path (the plugin imports nothing from
    Hermes at module level); None when the file is missing or fails to import."""
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(
        f"iris_claude_runs_plugin_{name.replace('-', '_')}", path
    )
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001  # a broken plugin must not stop the server
        _log.warning("plugin %s not loaded: %s", name, type(exc).__name__)
        return None
    return module


def deny_globs(config_file: pathlib.Path) -> list[str]:
    """The `approvals.deny` globs of a Hermes config.yaml; empty when there are none."""
    try:
        data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return []
    approvals = data.get("approvals") if isinstance(data, dict) else None
    globs = approvals.get("deny") if isinstance(approvals, dict) else None
    return [g for g in globs if isinstance(g, str)] if isinstance(globs, list) else []


def strings_in(value: Any, limit: int = 10_000) -> list[str]:
    """Every string inside a tool's arguments (nested dicts and lists), bounded."""
    found: list[str] = []
    work: list[Any] = [value]
    for _ in range(limit):
        if not work:
            break
        item = work.pop()
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict):
            work.extend(item.values())
        elif isinstance(item, (list, tuple)):
            work.extend(item)
    return found


def _any_glob(glob: str, candidates: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(c, glob) for c in candidates)


def _has_glob(path: str) -> bool:
    return any(c in path for c in GLOB_CHARS)


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _glob_covers(pattern: str, root: str) -> bool:
    """Whether the glob `pattern` can match `root` itself or something below it. A wildcard
    does not match a name that starts with a dot, as in the shell."""
    pat, base = pattern.strip("/").split("/"), root.strip("/").split("/")
    for index, part in enumerate(base):
        if index >= len(pat):
            return False
        if pat[index] == "**":
            return True
        if pat[index][0] in GLOB_CHARS and part.startswith("."):
            return False
        if not fnmatch.fnmatchcase(part, pat[index]):
            return False
    return True


class Policy:
    """The decision function and what it was built from (plugins, deny globs, paths)."""

    def __init__(  # nosafe: SAFE103
        self,
        sudo_gate: types.ModuleType,
        globs: list[str],
        *,
        home: str | os.PathLike[str] | None = None,
        work_dir: str | os.PathLike[str] | None = None,
        elevation: str = "refuse",
        mcp_allow: tuple[str, ...] | list[str] = (),
        plans: bool = False,
        safe_commands: tuple[str, ...] = (),
        private: tuple[str, ...] = (),
        locked: frozenset[str] = frozenset(),
    ) -> None:
        """`sudo_gate` recognises elevating commands (required: the server refuses to start
        without the plugin, see main.build_policy). `home` and `work_dir` anchor the path
        rules (the work directory is where a run starts and the only place it may write).
        `elevation` is "refuse" (the service's mode) or "ask" (tests of the approval flow).
        `mcp_allow` holds extra globs of MCP tool names (`mcp__server__tool`) to allow.
        `plans` turns on ProposePlan (someone must be there to answer it). `safe_commands`
        are the owner's own commands that only look, each as its first words. `private` holds
        the service's own files and folders (its tokens, the conversations). `locked` names
        the programs that are locked away in the read-only sandbox, empty without one."""
        if elevation not in ELEVATIONS:
            raise ValueError(f"elevation must be one of {', '.join(ELEVATIONS)}")
        self.sudo_gate = sudo_gate
        self.globs = [g.lower() for g in globs]
        self.elevation = elevation
        self.mcp_allow = tuple(mcp_allow)
        self.plans = plans
        self.safe_commands = tuple(safe_commands)
        self.locked = locked
        self.home = os.path.realpath(str(home or pathlib.Path.home()))
        default_work = os.path.join(self.home, ".local/share/iris/claude-runs/work")
        self.work_dir = os.path.realpath(str(work_dir or default_work))
        hermes = os.path.join(self.home, ".hermes")
        self.secret_roots = [
            hermes,
            os.path.join(self.home, ".config/iris"),
            os.path.join(self.home, ".ssh"),
            os.path.join(self.home, ".gnupg"),
            os.path.join(self.home, ".claude.json"),
            *(os.path.realpath(p) for p in private),
        ]
        self.allowed_in_roots = [
            os.path.join(hermes, "skills"),
            os.path.join(hermes, "SOUL.md"),
        ]
        self.secret_globs = [os.path.join(self.home, ".config/*/credentials*")]

    # ---- paths -----------------------------------------------------------------------

    def resolve(self, raw: str, cwd: str | None = None) -> str:
        """`raw` as an absolute path: `~` and `$HOME` expanded, a relative path taken from
        `cwd` (the work directory by default), `..` collapsed and symlinks followed (where
        the path exists)."""
        text = raw.strip()
        for var in ("${HOME}", "$HOME"):
            if text.startswith(var):
                text = self.home + text[len(var) :]
                break
        if text == "~" or text.startswith("~/"):
            text = self.home + text[1:]
        if not text.startswith("/"):
            text = f"{cwd or self.work_dir}/{text}"
        return os.path.realpath(text)

    def secret_path(self, path: str) -> bool:
        """Whether a resolved path (a glob is allowed) names a secret."""
        if any(rx.search(path) for rx in SECRET_NAMES):
            return True
        if any(fnmatch.fnmatchcase(path, g) for g in self.secret_globs):
            return True
        return any(self._in_secret_root(path, root) for root in self.secret_roots)

    def _in_secret_root(self, path: str, root: str) -> bool:
        """Whether `path` is, or (as a glob) may reach, a secret root's contents."""
        if not _within(path, root):
            return _has_glob(path) and _glob_covers(path, root)
        if _within(self.work_dir, root) and _within(path, self.work_dir):
            return False  # the work directory lies in the service's own folder
        return not any(_within(path, ok) for ok in self.allowed_in_roots)

    def _covers_secret_tree(self, path: str) -> bool:
        """Whether `path` is a directory above a secret root (so a recursive read of it
        reads secrets)."""
        base = path.rstrip("/")
        return any(root.startswith(base + "/") for root in self.secret_roots)

    # ---- the verdict -------------------------------------------------------------------

    def deny_rule(self, text: str) -> str | None:
        """The `approvals.deny` glob matching `text`, any line of it or any shell segment."""
        segments = re.split(r"[;&|\n]+", text)[:MAX_SEGMENTS]
        candidates = [c.lower() for c in (text, *(x.strip() for x in segments)) if c]
        return next((g for g in self.globs if _any_glob(g, candidates)), None)

    def decide(
        self,
        tool: str,
        tool_input: dict[str, Any] | None,
    ) -> Decision:
        """The verdict on `tool` called with `tool_input` (never raises for odd input)."""
        data = tool_input if isinstance(tool_input, dict) else {}
        if tool in SHELL_TOOLS:
            return self._shell(data)
        if tool in FILE_TOOLS:
            return self._file(tool, data)
        if tool.startswith("mcp__"):
            return self._mcp(tool)
        if tool in OPEN_TOOLS:
            return ALLOW
        if tool == PLAN_TOOL and self.plans:
            return self._plan(data)
        return Decision("deny", DESTRUCTIVE_REPLY)

    def _never(self, text: str) -> Decision | None:
        """The refusal no approval lifts: a deny glob, or a secret file."""
        plain = readonly.without_here_docs(text) or text
        if len(re.split(r"[;&|\n]+", plain)) > MAX_SEGMENTS:
            return Decision("deny", "That is too long to check. Split it up.")
        rule = self.deny_rule(text)
        if rule:
            return Decision("deny", f"BLOCKED: matches the deny rule '{rule}'.")
        if self._shell_reads_secret(text):
            return Decision("deny", SECRET_REPLY)
        return None

    def _plan(self, data: dict[str, Any]) -> Decision:
        """A plan becomes one question, unless it holds a command that may never run, or
        nothing that needs asking."""
        commands = plan_commands(data)
        if not commands:
            return Decision("deny", "The plan lists no commands.")
        for command in commands:
            never = self._never(command)
            if never is not None:
                return Decision("deny", f"{never.message} The step: {command[:200]}")
        # A command that is free only because the sandbox holds it may need a yes to work.
        if all(self._only_looks({"command": c}) for c in commands):
            return Decision(
                "deny", "Nothing here needs approval. Run the commands directly."
            )
        files = plan_files(data)
        if files is None:
            return Decision(
                "deny",
                "Each file of a plan needs a plain name and a text, and all of them together "
                f"at most {PLAN_FILES_MAX} characters.",
            )
        for name, text in files.items():
            never = self._never(text)
            if never is not None:
                return Decision("deny", f"{never.message} The file: {name}")
        shown = "\n".join(
            [
                *commands,
                *(f"--- file {name} ---\n{text}" for name, text in files.items()),
            ]
        )
        digest = hashlib.sha256(shown.encode()).hexdigest()[:16]
        summary = str(data.get("summary") or "").strip()
        return Decision(
            "approve", f"{summary}\nCommands:\n{shown}", shown, f"plan:{digest}"
        )

    def _runs_own_file(self, command: str) -> bool:
        """Whether a tool that executes what its files say is given one the agent wrote, by
        name or by being started in the work folder while something is in it."""
        found = RUNS_ITS_FILES.search(command)
        if found is None:
            return False
        named = [p for p, _ in self._operands(command)]
        named += [self.resolve(p) for p in re.findall(r"\bKUBECONFIG=(\S+)", command)]
        if any(_within(p, self.work_dir) and os.path.exists(p) for p in named):
            return True
        gone = re.match(r"\s*(?:cd\s+|git\s+-C\s+)([^\s;&|]+)", command)
        if gone and not _within(
            self.resolve(gone.group(1).strip("'\"")), self.work_dir
        ):
            return False
        if found.group(0) == "kubectl":  # it does not look where it is started
            return False
        try:
            return any(os.scandir(self.work_dir))
        except OSError:
            return False

    def runs_locked(self, data: dict[str, Any]) -> bool:
        """Whether a shell call is one for the read-only sandbox. The policy lets it through
        on that ground, so it must be run there (`localtools.Toolbox`). One of the owner's own
        commands is not: it may need what the sandbox takes away."""
        command = str(data.get("command") or "")
        return (
            self.plans
            and set(data) <= {"command", "timeout", "description"}
            and readonly.looks_locked(command, self.locked)
            and (
                readonly.looks_only(command)
                or not readonly.looks_only(command, self.safe_commands)
            )
        )

    def _mcp(self, tool: str) -> Decision:
        name = tool.split("__", 2)[-1]
        if name in MCP_READ_ONLY or any(
            fnmatch.fnmatchcase(tool, g) for g in self.mcp_allow
        ):
            return ALLOW
        return Decision("deny", DESTRUCTIVE_REPLY)

    def _shell(self, data: dict[str, Any]) -> Decision:
        text = "\n".join(strings_in(data))
        if self.plans:
            return self._never(text) or self._free(data)
        quiet = self._only_looks(data)
        if quiet:
            return self._never(text) or ALLOW
        if len(re.split(r"[;&|\n]+", text)) > MAX_SEGMENTS:
            return Decision("deny", "That is too long to check. Split it up.")
        elevated = self._elevated(data)
        if elevated is not None:
            return elevated
        rule = self.deny_rule(text)
        if rule:
            return Decision("deny", f"BLOCKED: matches the deny rule '{rule}'.")
        if any(p.search(text) for p in (*DESTRUCTIVE, *INFRA)):
            return Decision("deny", DESTRUCTIVE_REPLY)
        if any(p.search(text) for p in INSTALL) or (
            DOWNLOAD.search(text) and RUN_FILE.search(text)
        ):
            return Decision("deny", INSTALL_REPLY)
        if self._shell_reads_secret(text):
            return Decision("deny", SECRET_REPLY)
        return ALLOW

    def _free(self, data: dict[str, Any]) -> Decision:
        """With plans on: run it, or say that it needs a yes."""
        if self.runs_locked(data) or self._only_looks(data):
            return ALLOW
        return Decision("deny", PLAN_REPLY_LOCKED if self.locked else PLAN_REPLY)

    def _only_looks(self, data: dict[str, Any]) -> bool:
        """Whether a shell call is known to change nothing."""
        command = str(data.get("command") or "")
        return (
            set(data) <= {"command", "timeout", "description"}
            and readonly.looks_only(command, self.safe_commands, root=self.plans)
            and not self._runs_own_file(command)
        )

    def _shell_reads_secret(self, text: str) -> bool:
        """Whether a shell command names a secret: by file name, by a path (resolved from
        the directory a `cd` left it in), or by a path inside quoted code."""
        if any(p.search(text) for p in SECRET_TEXT):
            return True
        if any(self._reads_secret(path, deep) for path, deep in self._operands(text)):
            return True
        return any(
            self.secret_path(self.resolve(m)) for m in PATH_IN_TEXT.findall(text)
        )

    def _reads_secret(self, path: str, recursive: bool) -> bool:
        return self.secret_path(path) or (recursive and self._covers_secret_tree(path))

    def _operands(self, text: str) -> list[tuple[str, bool]]:
        """Every path-like word of the command's segments, resolved from the directory the
        earlier `cd`s left it in, with whether its command reads a whole tree."""
        found: list[tuple[str, bool]] = []
        cwd = self.work_dir
        for segment in re.split(r"&&|\|\||[;|&\n]", text)[:MAX_SEGMENTS]:
            words = _words(segment)
            if not words:
                continue
            command, args = words[0], words[1:]
            if command in ("cd", "pushd"):
                target = next((a for a in args if not a.startswith("-")), "~")
                cwd = self.resolve(target, cwd)
                continue
            deep = _reads_tree(command, args)
            candidates = ([command] if "/" in command else []) + args
            found += [
                (self.resolve(piece, cwd), deep)
                for word in candidates
                for piece in _pieces(word)
            ]
        return found

    def _elevated(self, data: dict[str, Any]) -> Decision | None:
        """The sudo gate's verdict on an elevating command, None when it is not one."""
        verdict = self.sudo_gate.check(PLUGIN_TOOL, data, deny_rule=self.deny_rule)
        if not verdict:
            return None
        if verdict.get("action") == "block":
            return Decision("deny", str(verdict.get("message", "BLOCKED")))
        if self.elevation == "refuse":
            return Decision("deny", SUDO_REPLY)
        return Decision(
            "approve",
            str(verdict.get("message", "Iris wants to run a command as root")),
            str(verdict.get("message", "")),
            str(verdict.get("rule_key", "")),
        )

    def _file(self, tool: str, data: dict[str, Any]) -> Decision:
        named = [str(data[k]).strip() for k in FILE_KEYS if data.get(k)]
        if any(n.startswith("~") and n != "~" and n[:2] != "~/" for n in named):
            return Decision("deny", "Write the path out in full.")
        paths = [self.resolve(str(data[k])) for k in FILE_KEYS if data.get(k)]
        if tool == "Glob" and data.get("pattern"):
            paths.append(
                self.resolve(str(data["pattern"]), paths[0] if paths else None)
            )
        if tool == "Grep" and self._grep_reaches_secret(data, paths):
            return Decision("deny", SECRET_REPLY)
        if any(self.secret_path(p) for p in paths):
            return Decision("deny", SECRET_REPLY)
        if tool in WRITE_TOOLS and not self._inside_work_dir(paths):
            return Decision("deny", DESTRUCTIVE_REPLY)
        return ALLOW

    def _inside_work_dir(self, paths: list[str]) -> bool:
        """Whether there is at least one path and every one is in the work directory."""
        return bool(paths) and all(_within(p, self.work_dir) for p in paths)

    def _grep_reaches_secret(self, data: dict[str, Any], paths: list[str]) -> bool:
        """A search reads every file below its path (or under the work directory), so a
        path above a secret root, or a glob filter naming secrets, is a secret read."""
        if any(self._covers_secret_tree(p) for p in paths):
            return True
        return any(rx.search(str(data.get("glob") or "")) for rx in SECRET_NAMES)


def plan_files(data: dict[str, Any]) -> dict[str, str] | None:
    """The files of a ProposePlan call, name -> text; None when they are not acceptable."""
    raw = data.get("files") or []
    files: dict[str, str] = {}
    for entry in raw if isinstance(raw, list) else [None]:
        name = entry.get("name") if isinstance(entry, dict) else None
        text = entry.get("content") if isinstance(entry, dict) else None
        if not (isinstance(name, str) and re.fullmatch(r"\w[\w.-]{0,80}", name)):
            return None
        if not isinstance(text, str) or name in files:
            return None
        files[name] = text
    return files if sum(map(len, files.values())) <= PLAN_FILES_MAX else None


def plan_commands(data: dict[str, Any]) -> list[str]:
    """The commands of a ProposePlan call."""
    raw = data.get("commands")
    given = raw if isinstance(raw, list) else []
    return [c.strip() for c in given if isinstance(c, str) and c.strip()]


def _reads_tree(command: str, args: list[str]) -> bool:
    """Whether the command reads everything below the directories it is given."""
    name = os.path.basename(command)
    if name in TREE_READERS:
        return True
    return name == "find" and any(a in ("-exec", "-execdir") for a in args)


def _words(segment: str) -> list[str]:
    """The words of one shell segment (quotes honoured; a leading `(` or `{` dropped; the
    `NAME=value` prefixes before the command dropped)."""
    text = segment.strip().lstrip("({ ")
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    while words and re.match(r"[A-Za-z_]\w*=", words[0]):
        words.pop(0)
    return words


def _pieces(word: str) -> list[str]:
    """A command word as the paths it may hold: itself and, for `--opt=value`, the value.
    Options are not paths."""
    if word.startswith("-") and "=" not in word:
        return []
    pieces = [word.split("=", 1)[1]] if "=" in word else []
    if not word.startswith("-"):
        pieces.append(word)
    return [p for p in pieces if p]
