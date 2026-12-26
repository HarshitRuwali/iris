"""Settings of iris-claude-runs: environment variables, the token file and the key file.

Every setting is read from the environment when `Settings.from_env` runs (once, at start).
Secrets are read here and nowhere else, never logged, and a file that holds one must be a
regular file with mode 0600 owned by the user running the server.
"""

from __future__ import annotations

import os
import pathlib
import secrets
import stat
from dataclasses import dataclass, field

HOME = pathlib.Path.home()
DEFAULT_PORT = 8644
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_EFFORT = "low"
DEFAULT_SKILLS = "iris-background,iris-google,iris-mail,t3-code,iris-lamp"
ENGINES = ("native", "sdk")
# Iris's own tools for the house, the calendar and the mail: what they change is what they are
# asked for, and a question about each lamp switch would be one too many.
OWN_COMMANDS = (
    *("iris-lamp", "iris-presence", "playerctl", "iris-mail fetch", "iris-mail digest"),
    *("iris-google check", "iris-google calendar", "iris-google tasks"),
)
LOCAL_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "off")
DEFAULT_LOCAL_URL = "http://127.0.0.1:8099/v1/chat/completions"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
TOKEN_KEY = "API_SERVER_KEY"  # the line the relay reads from its env file


class ConfigError(Exception):
    """A setting or a secret file is unusable; the message names what, never a secret."""


def _path(name: str, default: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(os.environ.get(name) or default).expanduser()


def _number(name: str, default: int, low: int, high: int) -> int:
    """An integer setting in [low, high]; the default when unset, a ConfigError otherwise."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number") from None
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}")
    return value


def _choice(name: str, default: str, allowed: tuple[str, ...]) -> str:
    value = os.environ.get(name, default).strip().lower() or default
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {', '.join(allowed)}")
    return value


def private_file(path: pathlib.Path) -> str:
    """The text of a secret file. It must be a regular file (no symlink), owned by this
    user, with no group or other permission bits."""
    try:
        info = path.lstat()
    except OSError:
        raise ConfigError(f"{path} cannot be read") from None
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError(f"{path} is not a regular file")
    if info.st_uid != os.getuid():
        raise ConfigError(f"{path} is not owned by this user")
    if info.st_mode & 0o077:
        raise ConfigError(f"{path} must be mode 0600")
    return path.read_text(encoding="utf-8")


def _token_in(text: str) -> str | None:
    """The value of the API_SERVER_KEY line in `text`, or None."""
    lines = [x for x in text.splitlines() if x.startswith(TOKEN_KEY + "=")]
    return lines[0].split("=", 1)[1].strip().strip("\"'") if lines else None


def read_token(path: pathlib.Path) -> str:
    """The bearer token in the relay-format file: a line `API_SERVER_KEY=<token>`."""
    token = _token_in(private_file(path))
    if token is None:
        raise ConfigError(f"{TOKEN_KEY} missing from {path}")
    if len(token) < 24:
        raise ConfigError(f"{TOKEN_KEY} in {path} is too short")
    return token


def read_api_key(path: pathlib.Path) -> str:
    """The Anthropic API key in its file: the whole file, one line."""
    key = private_file(path).strip()
    if not key or "\n" in key:
        raise ConfigError(f"{path} must hold the key on one line")
    return key


def init_token(path: pathlib.Path) -> bool:
    """Create the token file when it is missing (mode 0600, written atomically). True when
    it was created, False when one exists. The token is never printed."""
    if path.exists():
        return False
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # nosafe: SAFE401
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"{TOKEN_KEY}={secrets.token_urlsafe(32)}\n")
    tmp.replace(path)
    return True


@dataclass(frozen=True)
class Settings:
    """What the server reads from its environment (see README.md for each variable)."""

    port: int = DEFAULT_PORT
    token_file: pathlib.Path = HOME / ".config/iris/claude-runs.env"
    key_file: pathlib.Path = HOME / ".config/iris/anthropic.key"
    data_dir: pathlib.Path = HOME / ".local/share/iris/claude-runs"
    soul_file: pathlib.Path = HOME / ".hermes/SOUL.md"
    hermes_home: pathlib.Path = HOME / ".hermes"
    t3_token_file: pathlib.Path = HOME / ".config/iris/claude-runs-t3.token"
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    skills: tuple[str, ...] = field(default_factory=tuple)
    max_runs: int = 4
    warm_clients: int = 1
    approval_timeout_s: int = 300
    run_ttl_s: int = 3600
    memory_bin: str = ""
    env_scrub: str = "1"
    work_mark_required: bool = True
    mcp_allow: tuple[str, ...] = field(default_factory=tuple)
    memory_agent: str = "iris-claude"
    engine: str = "native"
    local_url: str = DEFAULT_LOCAL_URL
    local_context: int = 60000
    local_effort: str = "none"
    fallback_model: str = ""
    plans: bool = False
    sandbox: bool = True
    safe_commands: tuple[str, ...] = OWN_COMMANDS
    agent_name: str = "iris"
    agent_description: str = "Iris, the owner's assistant."
    a2a_host: str = ""
    a2a_port: int = 9900
    a2a_peers_file: pathlib.Path = HOME / ".config/iris/a2a-peers.json"
    a2a_wait_s: int = 240
    app_dir: pathlib.Path = HOME / ".local/share/iris/app"

    @classmethod
    def from_env(cls) -> Settings:
        """Settings from the environment; a ConfigError for a value that is out of range."""
        effort = os.environ.get("IRIS_CLAUDE_EFFORT", DEFAULT_EFFORT).strip().lower()
        if effort not in EFFORTS:
            raise ConfigError(f"IRIS_CLAUDE_EFFORT must be one of {', '.join(EFFORTS)}")
        skills = os.environ.get("IRIS_CLAUDE_SKILLS", DEFAULT_SKILLS)
        base = cls()
        hermes_home = _path("HERMES_HOME", base.hermes_home)
        plans = _choice("IRIS_RUNS_PLANS", "0", ("0", "1")) == "1"
        return cls(
            port=_number("IRIS_CLAUDE_RUNS_PORT", DEFAULT_PORT, 1024, 65535),
            token_file=_path("IRIS_CLAUDE_RUNS_TOKEN_FILE", base.token_file),
            key_file=_path("IRIS_CLAUDE_KEY_FILE", base.key_file),
            data_dir=_path("IRIS_CLAUDE_RUNS_DIR", base.data_dir),
            soul_file=_path("IRIS_SOUL_FILE", hermes_home / "SOUL.md"),
            hermes_home=hermes_home,
            t3_token_file=_path("IRIS_CLAUDE_T3_TOKEN_FILE", base.t3_token_file),
            model=os.environ.get("IRIS_CLAUDE_MODEL", DEFAULT_MODEL).strip(),
            effort=effort,
            skills=tuple(s.strip() for s in skills.split(",") if s.strip()),
            max_runs=_number("IRIS_CLAUDE_MAX_RUNS", 4, 1, 16),
            warm_clients=_number("IRIS_CLAUDE_WARM", 1, 0, 4),
            approval_timeout_s=_number(
                "IRIS_CLAUDE_APPROVAL_TIMEOUT_S", 3600 if plans else 300, 5, 86400
            ),
            run_ttl_s=_number("IRIS_CLAUDE_RUN_TTL_S", 3600, 60, 86400),
            memory_bin=os.environ.get("IRIS_MEMORY_BIN", "").strip(),
            env_scrub=_choice("IRIS_CLAUDE_ENV_SCRUB", "1", ("0", "1")),
            work_mark_required=_choice(
                "IRIS_CLAUDE_WORK_MARK_REQUIRED", "1", ("0", "1")
            )
            == "1",
            mcp_allow=tuple(
                g.strip()
                for g in os.environ.get("IRIS_CLAUDE_MCP_ALLOW", "").split(",")
                if g.strip()
            ),
            memory_agent=os.environ.get(
                "IRIS_CLAUDE_MEMORY_AGENT", "iris-claude"
            ).strip(),
            engine=_choice("IRIS_RUNS_ENGINE", "native", ENGINES),
            local_url=(
                os.environ.get("IRIS_RUNS_LOCAL_URL", "").strip() or DEFAULT_LOCAL_URL
            ),
            local_context=_number("IRIS_RUNS_LOCAL_CONTEXT", 60000, 4000, 1000000),
            local_effort=_choice("IRIS_RUNS_LOCAL_EFFORT", "none", LOCAL_EFFORTS),
            fallback_model=os.environ.get("IRIS_RUNS_FALLBACK_MODEL", "").strip(),
            plans=plans,
            sandbox=_choice("IRIS_RUNS_SANDBOX", "1", ("0", "1")) == "1",
            safe_commands=OWN_COMMANDS
            + tuple(
                c.strip()
                for c in os.environ.get("IRIS_RUNS_SAFE_COMMANDS", "").split(",")
                if c.strip()
            ),
            agent_name=os.environ.get("IRIS_AGENT_NAME", "").strip() or "iris",
            agent_description=os.environ.get("IRIS_AGENT_DESCRIPTION", "").strip()
            or base.agent_description,
            a2a_host=os.environ.get("IRIS_A2A_HOST", "").strip(),
            a2a_port=_number("IRIS_A2A_PORT", 9900, 1024, 65535),
            a2a_peers_file=_path("IRIS_A2A_PEERS_FILE", base.a2a_peers_file),
            a2a_wait_s=_number("IRIS_A2A_WAIT_S", 240, 1, 3600),
            app_dir=_path("IRIS_APP_DIR", base.app_dir),
        )
