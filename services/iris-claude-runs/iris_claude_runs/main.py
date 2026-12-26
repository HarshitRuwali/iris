"""iris-claude-runs: the runs API the voice relay speaks to Hermes, served on the Claude
Agent SDK.

    iris-claude-runs                 serve on 127.0.0.1:$IRIS_CLAUDE_RUNS_PORT
    iris-claude-runs --check         validate settings, secrets and plugins; print a summary
                                     (no secret) and exit; starts nothing
    iris-claude-runs --init-token    create the token file when it is missing (mode 0600)

The settings are environment variables; README.md lists them.
"""

from __future__ import annotations

import argparse
import logging
import pathlib
import shutil
import signal
import sys
import threading
from typing import Any

from . import (
    a2a,
    config,
    engine,
    localtools,
    locked,
    mcp,
    models,
    native,
    policy,
    server,
    store,
    tools,
)

EXIT_CONFIG = 78  # sysexits EX_CONFIG: the unit's Restart=on-failure keeps retrying
_log = logging.getLogger("iris_claude_runs")
SUDO_GATE = "sudo-approval-gate"
WORK_MARK = "work-mark"


def build_policy(
    settings: config.Settings, locked_away: frozenset[str] = frozenset()
) -> policy.Policy:
    """The policy: the sudo-approval-gate plugin (required, it recognises elevating
    commands, which are always refused here) and Hermes's deny globs."""
    plugins = settings.hermes_home / "plugins"
    gate = policy.load_plugin(plugins / SUDO_GATE / "__init__.py", SUDO_GATE)
    if gate is None:
        raise config.ConfigError(
            f"the {SUDO_GATE} plugin is not installed under {plugins}; without it an "
            "elevating command would not be recognised. Install the voice loop first."
        )
    return policy.Policy(
        gate,
        policy.deny_globs(settings.hermes_home / "config.yaml"),
        work_dir=work_dir(settings),
        mcp_allow=settings.mcp_allow,
        plans=settings.plans,
        safe_commands=settings.safe_commands,
        locked=locked_away,
        private=tuple(str(p) for p in (*own_folders(settings), *own_secrets(settings))),
    )


def own_folders(settings: config.Settings) -> list[pathlib.Path]:
    """The folders no command may look into: the conversations, and what the phone app keeps
    (a command that could pair a phone could approve itself)."""
    return [settings.data_dir, settings.app_dir]


def own_secrets(settings: config.Settings) -> list[pathlib.Path]:
    """The files that hold this service's tokens and keys."""
    return [
        settings.token_file,
        settings.key_file,
        settings.t3_token_file,
        settings.a2a_peers_file,
    ]


def build_sandbox(settings: config.Settings) -> tuple[str, ...]:
    """What commands of the native engine are started with. It needs bubblewrap; without it
    the server refuses to start rather than let a command read the token that approves."""
    if not settings.sandbox:
        return ()
    if shutil.which("bwrap") is None:
        raise config.ConfigError(
            "IRIS_RUNS_SANDBOX=1 needs bubblewrap (bwrap) on PATH; install it, or set "
            "IRIS_RUNS_SANDBOX=0 to let commands read this service's own tokens."
        )
    work = work_dir(settings)
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    return locked.opened(work, own_folders(settings), own_secrets(settings))


def build_looking(settings: config.Settings) -> tuple[tuple[str, ...], frozenset[str]]:
    """What commands that only look are started with, and the programs locked away there.
    Only with plans on: else the voice rules judge, and nothing runs on this ground."""
    if not (settings.plans and settings.sandbox and settings.engine == "native"):
        return (), frozenset()
    home = pathlib.Path.home()
    return locked.looking(
        work_dir(settings), own_folders(settings), own_secrets(settings), home
    )


def work_dir(settings: config.Settings) -> pathlib.Path:
    """The directory a run starts in and the only place it may write."""
    return settings.data_dir / "work"


def build_work_mark(settings: config.Settings) -> Any:
    """The work-mark plugin, or None when it cannot be loaded and
    IRIS_CLAUDE_WORK_MARK_REQUIRED=0. By default it is required: without it a work call
    would go unmarked and its reply could be spoken where a work reply must not be, so the
    server refuses to start."""
    path = settings.hermes_home / "plugins" / WORK_MARK / "__init__.py"
    plugin = policy.load_plugin(path, WORK_MARK)
    if plugin is None and settings.work_mark_required:
        raise config.ConfigError(
            f"the {WORK_MARK} plugin cannot be loaded from {path}; without it work calls "
            "are not marked. Install the voice loop, or set IRIS_CLAUDE_WORK_MARK_REQUIRED=0 "
            "to run without work marking."
        )
    return plugin


def check_scrub(settings: config.Settings) -> bool:
    """Whether Claude Code strips credentials from the environment of the commands it runs
    (IRIS_CLAUDE_ENV_SCRUB, on by default). It needs bubblewrap, so when it is on and `bwrap`
    is not on PATH the server refuses to start instead of running without the scrub."""
    scrub = settings.env_scrub == "1"
    if scrub and shutil.which("bwrap") is None:
        raise config.ConfigError(
            "IRIS_CLAUDE_ENV_SCRUB=1 needs bubblewrap (bwrap) on PATH; install it, or set "
            "IRIS_CLAUDE_ENV_SCRUB=0 to run commands with the full environment."
        )
    return scrub


def load_key(settings: config.Settings) -> str:
    """The Anthropic key. It may be missing only when no configured model needs it."""
    used = [settings.model, settings.fallback_model]
    if settings.engine == "sdk" or any(map(models.is_claude, used)):
        return config.read_api_key(settings.key_file)
    if settings.key_file.exists():  # a request may still name a Claude model
        return config.read_api_key(settings.key_file)
    return ""


def load_peers(settings: config.Settings) -> dict[str, a2a.Peer]:
    """The other agents; none when there is no peers file. Listening without anyone who may
    call is a mistake, so that is refused."""
    if settings.a2a_peers_file.exists():
        peers = a2a.load_peers(settings.a2a_peers_file)
    else:
        peers = {}
    if settings.a2a_host and not any(p.token_in for p in peers.values()):
        raise config.ConfigError(
            f"IRIS_A2A_HOST is set but no peer in {settings.a2a_peers_file} has a token_in"
        )
    return peers


def native_launch(settings: config.Settings) -> dict[str, Any]:
    """What every client of the native engine is started with."""
    workdir = work_dir(settings)
    workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return {
        "system_prompt": tools.native_prompt(settings.soul_file, settings.agent_name),
        "mcp_servers": tools.mcp_servers(settings),
        "skills": sorted(tools.skill_folders(settings)),
        "cwd": str(workdir),
        "env": {},
    }


def native_sdk(
    settings: config.Settings,
    api_key: str,
    pol: policy.Policy,
    launch: dict[str, Any],
    peers: dict[str, a2a.Peer],
    wrap: tuple[str, ...] = (),
    looking: tuple[str, ...] = (),
) -> native.NativeSDK:
    """Iris's own loop, in the place of the Claude SDK."""
    box = localtools.Toolbox(
        skills=tools.skill_folders(settings),
        extra=a2a.Client(peers, settings.agent_name).tools(),
        mcp=mcp.Hub(launch["mcp_servers"]),
        allowed=lambda name: pol.decide(name, {}).kind == "allow",
        plans=settings.plans,
        looking=looking,
        runs_locked=pol.runs_locked,
    )
    client = models.Models(
        api_key,
        settings.local_url,
        settings.local_context,
        settings.fallback_model,
        local_effort=settings.local_effort,
    )
    sessions = native.SessionFiles(settings.data_dir / "sessions")
    sessions.purge()
    return native.NativeSDK(client, box, sessions, wrap)


def build_launch(
    settings: config.Settings, api_key: str, scrub: bool = True
) -> dict[str, Any]:
    """What every SDK client is started with. The API key goes to the Claude Code
    subprocess only, and CLAUDE_CONFIG_DIR keeps it away from any personal login."""
    workdir = work_dir(settings)
    workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    found = tools.link_skills(settings, workdir)
    claude_home = settings.data_dir / "claude"
    claude_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    launch: dict[str, Any] = {
        "system_prompt": tools.system_prompt(settings.soul_file),
        "mcp_servers": tools.mcp_servers(settings),
        "skills": found,
        "cwd": str(workdir),
        "env": {
            "ANTHROPIC_API_KEY": api_key,
            "CLAUDE_CONFIG_DIR": str(claude_home),
            "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1" if scrub else "0",
            "DISABLE_AUTOUPDATER": "1",
        },
    }
    return launch


def summary(settings: config.Settings, launch: dict[str, Any], work_mark: Any) -> str:
    """The non-secret facts `--check` prints."""
    return "\n".join(
        [
            f"port            {settings.port}",
            f"model           {settings.model} (effort {settings.effort})",
            f"mcp servers     {', '.join(sorted(launch['mcp_servers'])) or 'none'}",
            f"skills          {', '.join(launch['skills']) or 'none'}",
            f"work marking    {'on' if work_mark is not None else 'off (not required by setting)'}",
            f"warm clients    {settings.warm_clients}",
            f"env scrub       {launch['env'].get('CLAUDE_CODE_SUBPROCESS_ENV_SCRUB', '1') == '1'}",
            f"engine          {settings.engine}",
            f"plans           {'on' if settings.plans else 'off'}",
            f"a2a             {settings.a2a_host or 'off'}",
        ]
    )


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="iris-claude-runs", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate and print a summary; start nothing",
    )
    parser.add_argument(
        "--init-token", action="store_true", help="create the token file if missing"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        settings = config.Settings.from_env()
        if args.init_token:
            made = config.init_token(settings.token_file)
            print(
                f"token file {'created' if made else 'already exists'}: {settings.token_file}"
            )
            return 0
        token = config.read_token(settings.token_file)
        api_key = load_key(settings)
        peers = load_peers(settings)
        work_mark = build_work_mark(settings)
        scrub = check_scrub(settings) if settings.engine == "sdk" else True
        wrap = build_sandbox(settings) if settings.engine == "native" else ()
        looking, locked_away = build_looking(settings)
        pol = build_policy(settings, locked_away)
    except config.ConfigError as exc:
        print(f"iris-claude-runs: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if settings.engine == "sdk":
        launch = build_launch(settings, api_key, scrub)
    else:
        launch = native_launch(settings)
    if args.check:
        print(summary(settings, launch, work_mark))
        print(f"scripts         {'run locked away' if looking else 'need a yes'}")
        return 0
    sdk = (
        native_sdk(settings, api_key, pol, launch, peers, wrap, looking)
        if settings.engine == "native"
        else None
    )
    try:
        return serve(settings, token, pol, launch, work_mark, sdk, peers)
    except (
        OSError,
        config.ConfigError,
    ) as exc:  # a port in use, an address not here yet
        print(f"iris-claude-runs: cannot listen: {exc}", file=sys.stderr)
        return EXIT_CONFIG


def serve(
    settings: config.Settings,
    token: str,
    pol: policy.Policy,
    launch: dict[str, Any],
    work_mark: Any,
    sdk: Any = None,
    peers: dict[str, a2a.Peer] | None = None,
) -> int:
    """Run until SIGTERM or SIGINT. Without `sdk`, on the Claude Agent SDK."""
    if sdk is None:
        import claude_agent_sdk as sdk  # not needed (or installed) for the native engine

    runs = store.RunStore(settings.run_ttl_s)
    sessions = store.SessionMap(settings.data_dir / "sessions.json")
    eng = engine.Engine(settings, sdk, runs, sessions, pol, work_mark, launch)
    api = server.Api(eng, runs, token, settings.model)
    httpd = server.serve(api, settings.port)
    desk = a2a.Desk(
        api,
        peers or {},
        settings.agent_name,
        settings.agent_description,
        settings.a2a_wait_s,
        settings.data_dir / "a2a-tasks.db",
    )
    agents = None
    if settings.a2a_host:
        agents = a2a.serve(desk, settings.a2a_host, settings.a2a_port)
        threading.Thread(target=agents.serve_forever, daemon=True).start()
        _log.info("agents may call on %s:%d", settings.a2a_host, settings.a2a_port)
    done = threading.Event()

    def tidy() -> None:
        """What goes stale with the finished runs."""
        desk.purge()
        if settings.engine == "native":
            sdk.sessions.purge()

    threading.Thread(
        target=server.janitor, args=(runs, done, 60.0, tidy), daemon=True
    ).start()
    eng.start()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(
            sig, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start()
        )
    _log.info("serving the runs API on 127.0.0.1:%d", settings.port)
    try:
        httpd.serve_forever()
    finally:
        done.set()
        if agents is not None:
            agents.shutdown()
        eng.shutdown()
        httpd.server_close()
    return 0


def main() -> None:
    sys.exit(run(sys.argv[1:]))
