"""The voice rules Hermes enforces in plugins and in its persona, ported to Claude's hooks.

One function, `Policy.decide`, judges every tool call. The server calls it from a
PreToolUse hook (which can refuse a call whatever the permission mode) and again from the
`can_use_tool` callback (the second layer, reached for anything the hook did not allow
outright), so a hook that crashes cannot let a call through.

The rules, in order:

1. Shell commands that elevate (sudo, pkexec, doas, su): the sudo-approval-gate plugin's own
   `check` decides. A command that matches an `approvals.deny` glob of the Hermes config is
   refused outright; any other one waits for his one-time yes or no (an approval request).
2. Destructive work (deleting files or data, force pushes, stopping services, reboots,
   uninstalling): refused with a pointer to Matrix. A spoken yes cannot show who said it, so
   it is never asked by voice (the t3-code skill's rule).
3. Installs (packages, plugins, skills, MCP servers, piped downloads): refused until his yes
   in Matrix, which no voice run can receive.
4. Secret files (keys, tokens, `.env`) are neither read nor written.

This is a guard inside the agent, not a sandbox: anything running outside it can still do
all of this.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import logging
import pathlib
import re
import types
from typing import Any, NamedTuple

import yaml

_log = logging.getLogger("iris_claude_runs.policy")

SHELL_TOOLS = frozenset({"Bash"})
FILE_TOOLS = frozenset({"Read", "Write", "Edit", "NotebookEdit"})
# Claude's shell tool is the plugins' "terminal" tool.
PLUGIN_TOOL = "terminal"
MAX_SEGMENTS = (
    64  # shell segments of one command that are matched against the deny globs
)

DESTRUCTIVE_REPLY = (
    "That one needs your go-ahead in Matrix. Do not run it and do not ask about it by "
    "voice: answer 'That one needs your go-ahead in Matrix.' and stop."
)
INSTALL_REPLY = (
    "Installing needs his yes in Matrix. Post one Matrix message (iris-matrix-send) with "
    "what it is, its source, the exact version and why, then end the turn; by voice say in "
    "one sentence that it is waiting for his approval in Matrix. Do not run the install."
)
SECRET_REPLY = (
    "That file holds a secret. Sensitive information is mentioned, never read out or kept: "
    "say only that it exists."
)

_SERVICES = r"(?:hermes-gateway|iris-listen|iris-tts|iris-voice-relay|iris-claude-runs)"
DESTRUCTIVE = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(?<![\w-])(?:rm|rmdir|shred|unlink)\s",
        r"\bfind\b[^\n|;&]*\s-delete\b",
        r"\bgit\s+push\b[^\n;&|]*(?:\s-f\b|--force)",
        r"\bgit\s+push\b[^\n;&|]*\b(?:main|master)\b",
        r"\bgit\s+(?:reset\s+--hard|clean\s+-\w*f|branch\s+-D|checkout\s+--\s)",
        r"\b(?:mkfs\S*|wipefs|fdisk|sfdisk|sgdisk|parted|cryptsetup)\b",
        r"\bdd\b[^\n;&|]*\bof=/dev/",
        r"(?<![\w-])(?:shutdown|reboot|poweroff|halt)\b",
        r"\bsystemctl\b[^\n;&|]*\b(?:reboot|poweroff|halt|kexec)\b",
        r"\bsystemctl\b[^\n;&|]*\b(?:stop|disable|mask|kill)\b",
        rf"\bsystemctl\b[^\n;&|]*\b(?:restart|reload)\b[^\n;&|]*{_SERVICES}",
        (
            r"\b(?:docker|podman)(?:[- ]compose)?\s+(?:(?:container|image|volume|network|system)\s+)?"
            r"(?:rm|rmi|prune|kill|down)\b"
        ),
        r"\b(?:drop\s+(?:table|database|schema)|truncate\s+table)\b",
        r"\bdelete\s+from\b",
        (
            r"\b(?:apt(?:-get)?|dnf|yum|zypper|pacman|brew|snap)\s+(?:-\S+\s+)*"
            r"(?:remove|purge|autoremove|uninstall|erase|-R\S*)\b"
        ),
        r"\b(?:pip3?|pipx|npm|pnpm|yarn|cargo|gem)\s+(?:-\S+\s+)*uninstall\b",
        r"\bchmod\s+-R\s+0?777\b",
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
        r"\b(?:pipx|cargo|go|gem|bun)\s+(?:-\S+\s+)*(?:install|add)\b",
        r"\b(?:npm|pnpm|yarn)\s+(?:-\S+\s+)*(?:i|install|add|ci)\b",
        r"\bhermes\s+(?:plugins?|skills?|mcp)\s+(?:\S+\s+)*(?:install|add|enable)\b",
        r"\b(?:curl|wget)\b[^\n]*\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b",
    )
]
# Substrings of paths whose contents are secrets.
SECRET_PATHS = [
    re.compile(p)
    for p in (
        r"(?:^|/)\.hermes/\.env\b",
        r"(?:^|/)\.ssh/",
        r"(?:^|/)\.gnupg/",
        r"(?:^|/)\.config/iris/[^/\s]*(?:key|token|\.env)[^/\s]*",
        r"(?:^|/)\.(?:aws|kube|docker)/(?:credentials|config)\b",
        r"(?:^|/)[^/\s]*\.(?:pem|key|p12)\b",
        r"(?:^|/)\.netrc\b",
    )
]
# MCP tools that remove or sever something (the T3 project, environment and thread tools,
# memory deletes) are destructive by name.
DESTRUCTIVE_TOOL_NAME = re.compile(
    r"(?:^|_)(?:delete|remove|unlink|destroy|drop|purge|wipe|stop|cancel)(?:_|$)",
    re.IGNORECASE,
)


class Decision(NamedTuple):
    """The verdict on one tool call: kind is "allow", "deny" or "approve". `message` is what
    the model is told (a refusal) or what his approval question says; `command` is the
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


class Policy:
    """The decision function and what it was built from (plugins, deny globs)."""

    def __init__(
        self,
        sudo_gate: types.ModuleType,
        globs: list[str],
    ) -> None:
        # Required: a policy without the gate would let `sudo` through, so the server
        # refuses to start when the plugin is not installed (see server.build_policy).
        self.sudo_gate = sudo_gate
        self.globs = [g.lower() for g in globs]

    def deny_rule(self, text: str) -> str | None:
        """The `approvals.deny` glob matching `text`, any line of it or any shell segment."""
        segments = re.split(r"[;&|\n]+", text)[:MAX_SEGMENTS]
        candidates = [c.lower() for c in (text, *(x.strip() for x in segments)) if c]
        return next((g for g in self.globs if _any_glob(g, candidates)), None)

    def decide(self, tool: str, tool_input: dict[str, Any] | None) -> Decision:
        """The verdict on `tool` called with `tool_input` (never raises for odd input)."""
        data = tool_input if isinstance(tool_input, dict) else {}
        if tool in SHELL_TOOLS:
            return self._shell(data)
        if tool in FILE_TOOLS:
            return self._file(data)
        if tool.startswith("mcp__") and DESTRUCTIVE_TOOL_NAME.search(
            tool.split("__")[-1]
        ):
            return Decision("deny", DESTRUCTIVE_REPLY)
        return ALLOW

    def _shell(self, data: dict[str, Any]) -> Decision:
        text = "\n".join(strings_in(data))
        elevated = self._elevated(data)
        if elevated is not None:
            return elevated
        rule = self.deny_rule(text)
        if rule:
            return Decision("deny", f"BLOCKED: matches the deny rule '{rule}'.")
        if any(p.search(text) for p in DESTRUCTIVE):
            return Decision("deny", DESTRUCTIVE_REPLY)
        if any(p.search(text) for p in INSTALL):
            return Decision("deny", INSTALL_REPLY)
        if any(p.search(text) for p in SECRET_PATHS):
            return Decision("deny", SECRET_REPLY)
        return ALLOW

    def _elevated(self, data: dict[str, Any]) -> Decision | None:
        """The sudo gate's verdict on an elevating command, None when it is not one."""
        verdict = self.sudo_gate.check(PLUGIN_TOOL, data, deny_rule=self.deny_rule)
        if not verdict:
            return None
        if verdict.get("action") == "block":
            return Decision("deny", str(verdict.get("message", "BLOCKED")))
        return Decision(
            "approve",
            str(verdict.get("message", "Iris wants to run a command as root")),
            str(verdict.get("message", "")),
            str(verdict.get("rule_key", "")),
        )

    @staticmethod
    def _file(data: dict[str, Any]) -> Decision:
        path = str(data.get("file_path") or data.get("path") or "")
        if path and any(p.search(path) for p in SECRET_PATHS):
            return Decision("deny", SECRET_REPLY)
        return ALLOW
