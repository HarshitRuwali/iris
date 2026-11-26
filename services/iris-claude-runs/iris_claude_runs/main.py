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

from . import config, engine, policy, server, store, tools

EXIT_CONFIG = 78  # sysexits EX_CONFIG: the unit's Restart=on-failure keeps retrying
_log = logging.getLogger("iris_claude_runs")
SUDO_GATE = "sudo-approval-gate"
WORK_MARK = "work-mark"


def build_policy(settings: config.Settings) -> policy.Policy:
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
            f"env scrub       {launch['env']['CLAUDE_CODE_SUBPROCESS_ENV_SCRUB'] == '1'}",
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
        api_key = config.read_api_key(settings.key_file)
        pol = build_policy(settings)
        work_mark = build_work_mark(settings)
        scrub = check_scrub(settings)
    except config.ConfigError as exc:
        print(f"iris-claude-runs: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    launch = build_launch(settings, api_key, scrub)
    if args.check:
        print(summary(settings, launch, work_mark))
        return 0
    return serve(settings, token, pol, launch, work_mark)


def serve(
    settings: config.Settings,
    token: str,
    pol: policy.Policy,
    launch: dict[str, Any],
    work_mark: Any,
) -> int:
    """Run until SIGTERM or SIGINT."""
    import claude_agent_sdk  # imported here: --check and the tests do not need the SDK

    runs = store.RunStore(settings.run_ttl_s)
    sessions = store.SessionMap(settings.data_dir / "sessions.json")
    eng = engine.Engine(
        settings, claude_agent_sdk, runs, sessions, pol, work_mark, launch
    )
    api = server.Api(eng, runs, token, settings.model)
    httpd = server.serve(api, settings.port)
    done = threading.Event()
    threading.Thread(target=server.janitor, args=(runs, done), daemon=True).start()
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
        eng.shutdown()
        httpd.server_close()
    return 0


def main() -> None:
    sys.exit(run(sys.argv[1:]))
