"""What a run is given besides the model: persona, MCP servers and skills.

None of it is copied into this repository or into the server's data. The persona is
Hermes's SOUL.md, read when the server starts; the MCP servers are the ones in the Hermes
config's `mcp_servers` (plus `iris-memory mcp`); the skills are Hermes skill folders
(`SKILL.md` with name and description in its frontmatter, the format Claude reads too),
linked into the run's working directory so Claude's project skill loader finds them.
"""

from __future__ import annotations

import logging
import os
import pathlib
import shutil
from typing import Any

import yaml

from . import config

_log = logging.getLogger("iris_claude_runs.tools")

PREAMBLE = (
    "You are Iris, a desk voice assistant, running on the Claude Agent SDK (not on Hermes). "
    "Where the persona below names a Hermes command or tool, use the equivalent tool you "
    "have: Bash for the terminal, the skills in your skill list, your MCP tools. "
    "Your reply is spoken aloud, so keep it short and plain. A request carries its own "
    "instructions in an <instructions> block, and recent conversation in a "
    "<conversation_history> block; the words to answer are in <request>."
)


NATIVE_PREAMBLE = (
    "You are {name}, running on Iris's own agent loop (not on Hermes). Where the text below "
    "names a Hermes command or tool, use the tools you have. A request may carry its own "
    "instructions in an <instructions> block (they say when a reply is spoken aloud) and "
    "recent conversation in <conversation_history>; the words to answer are in <request>.\n\n"
    "How to work: look before you act, and check the result after. Commands that only look "
    "need no permission, so never ask about one. Do the whole job, then report what you did "
    "and what you found; never end with a promise to do something. If you are stopped by "
    "something only the owner can do, say exactly what it is. Never say a thing worked "
    "unless you saw it work."
)


def native_prompt(soul_file: pathlib.Path, name: str) -> str:
    """The system prompt of the native engine: how it works, then the persona."""
    preamble = NATIVE_PREAMBLE.format(name=name.capitalize())
    try:
        soul = soul_file.read_text(encoding="utf-8").strip()
    except OSError:
        _log.warning("persona file %s not readable; going on without it", soul_file)
        return preamble
    return f"{preamble}\n\n{soul}"


def skill_folders(settings: config.Settings) -> dict[str, pathlib.Path]:
    """The configured skills that are installed, name -> folder."""
    root = settings.hermes_home / "skills"
    found = {n: root / n for n in settings.skills if (root / n / "SKILL.md").is_file()}
    for name in set(settings.skills) - set(found):
        _log.warning("skill %s not found under %s", name, root)
    return found


def system_prompt(soul_file: pathlib.Path) -> str:
    """The persona: PREAMBLE, then SOUL.md when it can be read (it is read every start,
    never stored)."""
    try:
        soul = soul_file.read_text(encoding="utf-8").strip()
    except OSError:
        _log.warning(
            "persona file %s not readable; running on the preamble only", soul_file
        )
        return PREAMBLE
    return f"{PREAMBLE}\n\n{soul}"


def _stdio(entry: dict[str, Any]) -> dict[str, Any] | None:
    command = entry.get("command")
    if not isinstance(command, str) or not command:
        return None
    server: dict[str, Any] = {"type": "stdio", "command": os.path.expanduser(command)}
    args = entry.get("args")
    if isinstance(args, list):
        server["args"] = [str(a) for a in args]
    env = entry.get("env")
    if isinstance(env, dict):
        server["env"] = {str(k): str(v) for k, v in env.items()}
    return server


def _http(
    name: str, entry: dict[str, Any], t3_token_file: pathlib.Path
) -> dict[str, Any] | None:
    """An HTTP server. The config's own `auth` (Hermes's OAuth store) is not usable by
    Claude. The T3 server gets this service's own access token from its token file as a
    bearer header; without the file it is still listed, unauthenticated, so a sign-in done
    by hand in Claude's own config directory can serve it (see the README). Any other
    server goes without credentials."""
    url = entry.get("url")
    if not isinstance(url, str) or not url:
        return None
    server: dict[str, Any] = {"type": "http", "url": url}
    if name == "t3code":
        try:
            token = config.read_api_key(t3_token_file)
        except config.ConfigError as exc:
            _log.warning("t3code MCP server has no token of its own: %s", exc)
        else:
            server["headers"] = {"Authorization": f"Bearer {token}"}
    return server


def _entries(config_file: pathlib.Path) -> dict[str, Any]:
    """The `mcp_servers` table of a Hermes config.yaml (empty when there is none)."""
    try:
        data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    entries = data.get("mcp_servers") if isinstance(data, dict) else None
    return entries if isinstance(entries, dict) else {}


def _server_for(
    name: str, entry: Any, settings: config.Settings
) -> dict[str, Any] | None:
    """One config entry as an SDK server config; None for one that is off or unusable."""
    if not isinstance(entry, dict) or entry.get("enabled") is False:
        return None
    if "url" in entry:
        return _http(name, entry, settings.t3_token_file)
    server = _stdio(entry)
    if server is not None and name == "open-memory" and "env" in server:
        server["env"]["OPEN_MEMORY_AGENT_ID"] = (
            settings.memory_agent
        )  # writes are Claude's
    return server


def mcp_servers(settings: config.Settings) -> dict[str, Any]:
    """The MCP servers a run gets: Hermes's `mcp_servers` entries that are enabled, and
    `iris-memory mcp` when its binary is there."""
    servers: dict[str, Any] = {}
    for name, entry in _entries(settings.hermes_home / "config.yaml").items():
        server = _server_for(str(name), entry, settings)
        if server is not None:
            servers[str(name)] = server
    memory = settings.memory_bin or shutil.which("iris-memory")
    if memory and "iris-memory" not in servers:
        servers["iris-memory"] = {"type": "stdio", "command": memory, "args": ["mcp"]}
    return servers


def link_skills(settings: config.Settings, workdir: pathlib.Path) -> list[str]:
    """Link the configured Hermes skills into `workdir`/.claude/skills and return the names
    that were found (a skill without a SKILL.md is reported and left out)."""
    target = workdir / ".claude" / "skills"
    target.mkdir(parents=True, exist_ok=True)
    for stale in target.iterdir():
        if stale.is_symlink():
            stale.unlink()
    found: list[str] = []
    for name in settings.skills:
        source = settings.hermes_home / "skills" / name
        if (source / "SKILL.md").is_file():
            (target / name).symlink_to(source, target_is_directory=True)
            found.append(name)
        else:
            _log.warning("skill %s not found under %s", name, source.parent)
    return found
