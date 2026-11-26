"""Run: python3 -I services/iris-claude-runs/tests/test_config_tools.py (from the repo root;
needs PyYAML).

Settings, secret files, the token file, the MCP server list, the skills and the persona,
the policy's built-in rules, and the wire helpers: the parts of iris-claude-runs that need
no running server. Everything happens in temporary directories.
"""

import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from harness import check, stub_sudo_gate
from iris_claude_runs import config, engine, main, policy, store, tools, wire


def secret(path, text, mode=0o600):
    path.write_text(text)
    path.chmod(mode)
    return path


def raises(fn, *args):
    try:
        fn(*args)
    except config.ConfigError as exc:
        return str(exc)
    return None


def test_secret_files():
    tmp = pathlib.Path(tempfile.mkdtemp())
    tok = "x" * 32
    check(
        config.read_token(secret(tmp / "a.env", f"API_SERVER_KEY={tok}\n")) == tok,
        "the token is read from an API_SERVER_KEY line",
    )
    check(
        "0600"
        in (
            raises(
                config.read_token,
                secret(tmp / "b.env", f"API_SERVER_KEY={tok}\n", 0o644),
            )
            or ""
        ),
        "a token file readable by others is refused",
    )
    check(
        raises(config.read_token, secret(tmp / "c.env", "API_SERVER_KEY=short\n"))
        is not None,
        "a short token is refused",
    )
    check(
        raises(config.read_token, tmp / "missing.env") is not None,
        "a missing token file is refused",
    )
    (tmp / "target").write_text("API_SERVER_KEY=" + tok)
    (tmp / "target").chmod(0o600)
    (tmp / "link.env").symlink_to(tmp / "target")
    check(
        "regular file" in (raises(config.read_token, tmp / "link.env") or ""),
        "a symlinked secret file is refused",
    )
    check(
        config.read_api_key(secret(tmp / "k", "sk-test-value\n")) == "sk-test-value",
        "the API key is the file's one line",
    )
    check(
        raises(config.read_api_key, secret(tmp / "k2", "a\nb\n")) is not None,
        "a two-line key file is refused",
    )
    made = config.init_token(tmp / "sub/new.env")
    check(
        made
        and (tmp / "sub/new.env").stat().st_mode & 0o777 == 0o600
        and len(config.read_token(tmp / "sub/new.env")) >= 32,
        "init_token creates a 0600 file with a token",
    )
    before = (tmp / "sub/new.env").read_text()
    check(
        config.init_token(tmp / "sub/new.env") is False
        and (tmp / "sub/new.env").read_text() == before,
        "init_token never replaces a token",
    )


def test_settings():
    for key in [k for k in os.environ if k.startswith("IRIS_CLAUDE")]:
        del os.environ[key]
    s = config.Settings.from_env()
    check(
        s.port == 8644
        and s.warm_clients == 1
        and s.effort == "low"
        and s.max_runs == 4,
        "defaults",
    )
    os.environ["IRIS_CLAUDE_RUNS_PORT"] = "80"
    check(raises(config.Settings.from_env) is not None, "a port below 1024 is refused")
    os.environ["IRIS_CLAUDE_RUNS_PORT"] = "9001"
    os.environ["IRIS_CLAUDE_EFFORT"] = "extreme"
    check(
        "IRIS_CLAUDE_EFFORT" in (raises(config.Settings.from_env) or ""),
        "an unknown effort is refused by name",
    )
    os.environ["IRIS_CLAUDE_EFFORT"] = "high"
    os.environ["IRIS_CLAUDE_SKILLS"] = "a, b ,,c"
    s = config.Settings.from_env()
    check(
        s.port == 9001 and s.effort == "high" and s.skills == ("a", "b", "c"),
        "values are read from the environment",
    )
    for key in ("IRIS_CLAUDE_RUNS_PORT", "IRIS_CLAUDE_EFFORT", "IRIS_CLAUDE_SKILLS"):
        del os.environ[key]


def hermes_home(tmp, yaml_text):
    home = tmp / "hermes"
    (home / "skills/t3-code").mkdir(parents=True)
    (home / "skills/t3-code/SKILL.md").write_text(
        "---\nname: t3-code\ndescription: x\n---\n"
    )
    (home / "skills/nothing").mkdir()
    (home / "config.yaml").write_text(yaml_text)
    return home


def test_mcp_servers_and_skills():
    tmp = pathlib.Path(tempfile.mkdtemp())
    home = hermes_home(
        tmp,
        "mcp_servers:\n"
        "  open-memory:\n    command: ~/bin/om\n    env:\n      OPEN_MEMORY_AGENT_ID: hermes\n      OPEN_MEMORY_API_URL: http://x\n    enabled: true\n"
        "  t3code:\n    url: http://100.1.1.1:3773/mcp\n    auth: oauth\n"
        "  off:\n    command: /bin/false\n    enabled: false\n"
        "  broken: {}\n"
        "approvals:\n  deny:\n    - '*sudo*wipefs*'\n",
    )
    settings = config.Settings(
        hermes_home=home,
        t3_token_file=tmp / "t3.token",
        skills=("t3-code", "nothing", "absent"),
        memory_bin="/opt/iris-memory",
    )
    servers = tools.mcp_servers(settings)
    check(
        set(servers) == {"open-memory", "t3code", "iris-memory"},
        f"enabled servers and iris-memory: {sorted(servers)}",
    )
    check(
        servers["open-memory"]["env"]["OPEN_MEMORY_AGENT_ID"] == "iris-claude"
        and servers["open-memory"]["command"].endswith("/bin/om")
        and "~" not in servers["open-memory"]["command"],
        "open-memory writes as Claude and its command is expanded",
    )
    check(
        servers["iris-memory"]
        == {"type": "stdio", "command": "/opt/iris-memory", "args": ["mcp"]},
        "iris-memory mcp is added from IRIS_MEMORY_BIN",
    )
    check(
        "headers" not in servers["t3code"] and "auth" not in servers["t3code"],
        "t3code without a token file has no credentials (Hermes's OAuth is not reused)",
    )
    secret(tmp / "t3.token", "t3-access-token\n")
    check(
        tools.mcp_servers(settings)["t3code"]["headers"]
        == {"Authorization": "Bearer t3-access-token"},
        "t3code gets this service's own token as a bearer header",
    )
    workdir = tmp / "work"
    found = tools.link_skills(settings, workdir)
    check(
        found == ["t3-code"]
        and (workdir / ".claude/skills/t3-code/SKILL.md").is_file(),
        "a Hermes skill is linked as a Claude skill; one without SKILL.md or absent is left out",
    )
    check(
        tools.link_skills(config.Settings(hermes_home=home, skills=()), workdir) == []
        and not any((workdir / ".claude/skills").iterdir()),
        "relinking removes links that are no longer configured",
    )
    check(
        policy.deny_globs(home / "config.yaml") == ["*sudo*wipefs*"],
        "deny globs come from the Hermes config",
    )


def test_persona_and_policy_loading():
    tmp = pathlib.Path(tempfile.mkdtemp())
    soul = tmp / "SOUL.md"
    soul.write_text("I am the persona.")
    check(
        tools.system_prompt(soul).endswith("I am the persona.")
        and tools.system_prompt(soul).startswith(tools.PREAMBLE),
        "the persona is the preamble plus SOUL.md, read from its path",
    )
    check(
        tools.system_prompt(tmp / "none.md") == tools.PREAMBLE,
        "without SOUL.md the preamble alone is used",
    )
    settings = config.Settings(hermes_home=tmp / "nohome")
    check(
        "sudo-approval-gate" in (raises(main.build_policy, settings) or ""),
        "the server refuses to start without the sudo gate plugin",
    )


def test_policy_rules():
    pol = policy.Policy(stub_sudo_gate(), ["*sudo*wipefs*"])
    kinds = {
        ("Bash", "ls -la"): "allow",
        ("Bash", "git status && git log"): "allow",
        ("Bash", "git push origin feature/x"): "allow",
        ("Bash", "git push origin main"): "deny",
        ("Bash", "rm notes.txt"): "deny",
        ("Bash", "systemctl --user restart soloist"): "allow",
        ("Bash", "systemctl --user stop soloist"): "deny",
        ("Bash", "docker compose down"): "deny",
        ("Bash", "npm install left-pad"): "deny",
        ("Bash", "uvx some-tool"): "deny",
        ("Bash", "hermes skills install web"): "deny",
        ("Bash", "sudo systemctl status ssh"): "approve",
        ("Bash", "sudo wipefs -a /dev/sda"): "deny",
        ("Bash", "cat /home/u/.config/iris/anthropic.key"): "deny",
        ("Read", "/home/u/.ssh/id_ed25519"): "deny",
        ("Read", "/home/u/notes.md"): "allow",
        ("Write", "/home/u/.hermes/.env"): "deny",
        ("WebSearch", "x"): "allow",
        ("mcp__t3code__t3_project_list", "x"): "allow",
        ("mcp__t3code__t3_project_delete", "x"): "deny",
        ("mcp__open-memory__memory_search", "x"): "allow",
        ("mcp__open-memory__memory_delete", "x"): "deny",
    }
    for (tool, arg), want in kinds.items():
        data = {"command": arg} if tool == "Bash" else {"file_path": arg}
        got = pol.decide(tool, data).kind
        check(
            got == want,
            f"{tool} {arg!r} is {want}" + ("" if got == want else f" (got {got})"),
        )
    check(pol.decide("Bash", None).kind == "allow", "odd input does not raise")
    verdict = pol.decide("Bash", {"command": "rm -rf x"})
    check("Matrix" in verdict.message, "a destructive refusal points to Matrix")
    verdict = pol.decide("Bash", {"command": "pip install x"})
    check(
        "Matrix" in verdict.message and "approval" in verdict.message,
        "an install refusal says it waits for his yes in Matrix",
    )


def test_terminal_status_is_settled_before_its_event():
    """The relay reads the status as soon as it sees the end event, so the status must
    already be terminal when the event is written."""
    seen = []
    run = store.Run("iris-voice-1", "m")
    emit = run.emit
    run.emit = lambda name, **kw: (seen.append((name, run.status)), emit(name, **kw))[1]
    engine.Engine._end(run, "completed", completed=True, output="x")
    check(
        seen == [("run.completed", "completed")],
        f"status first, then the event: {seen}",
    )
    engine.Engine._end(run, "failed", error="late")
    check(
        run.status == "completed" and len(seen) == 1,
        "a run that ended is not ended twice",
    )


def test_wire():
    check(
        wire.canonical_choice("Approve") == "once"
        and wire.canonical_choice("no") == "deny"
        and wire.canonical_choice("always") is None
        and wire.canonical_choice(3) is None,
        "approval choices: aliases, and nothing wider than once",
    )
    check(
        wire.wire_tool_name("Bash") == "terminal"
        and wire.wire_tool_name("mcp__x__y") == "mcp__x__y",
        "tool names",
    )
    check(
        wire.tool_preview("Bash", {"command": "a\n  b " + "z" * 500}).startswith(
            "a b z"
        )
        and len(wire.tool_preview("Bash", {"command": "z" * 500})) == wire.PREVIEW_MAX,
        "a preview is one bounded line",
    )
    check(wire.sse_frame({"a": 1}, 3) == b'id: 3\ndata: {"a": 1}\n\n', "an SSE frame")


TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
if __name__ == "__main__":
    for test in TESTS:
        print(f"-- {test.__name__}")
        test()
    print("all ok")
