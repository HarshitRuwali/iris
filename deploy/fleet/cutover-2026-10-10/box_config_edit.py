"""Apply Iris's settings to the box's config.yaml (round-trip, comments kept).
Usage: python3 box_config_edit.py <config.yaml path>   (run with the box's Hermes interpreter)"""

import os
import sys

HOME = "/home/sp00f/.hermes"
sys.path.insert(0, os.path.join(HOME, "hermes-agent"))
os.environ["HERMES_HOME"] = HOME
import hermes_bootstrap  # noqa: F401
from hermes_yaml import YAML
from utils import atomic_roundtrip_yaml_update as upd

cfg_path = sys.argv[1]
with open(cfg_path, encoding="utf-8") as fh:
    cfg = YAML().load(fh) or {}
queue = [
    p
    for p in (cfg.get("custom_providers") or [])
    if p.get("name") == "ubuntu-dev-queue"
]
assert len(queue) == 1, "expected exactly one ubuntu-dev-queue provider"
A2A = "http://100.88.214.113:9900"
edits = [
    ("model.default", "claude-sonnet-5-5"),
    ("agent.max_turns", 150),
    ("agent.disabled_toolsets", ["delegation"]),
    (
        "agent.reasoning_overrides",
        {"claude-sonnet-5-5": "low", "claude-opus-5-5": "low"},
    ),
    ("prompt_caching.cache_ttl", "1h"),
    ("memory.memory_char_limit", 2200),
    ("memory.user_char_limit", 1375),
    (
        "plugins.enabled",
        ["matrix-thread-context", "lifecycle-guard-binary-fix", "continuity-context"],
    ),
    ("mcp_servers.open-memory.env.OPEN_MEMORY_AGENT_ID", "hermes"),
    (
        "custom_providers",
        queue,
    ),  # drop aibox-direct: it bypasses the queue and can evict the shared model
    (
        "platforms.api_server.enabled",
        True,
    ),  # for irisd (B1); loopback only, key in .env API_SERVER_KEY
    ("platforms.api_server.host", "127.0.0.1"),
    ("platforms.api_server.port", 8642),
    (
        "command_allowlist",
        [
            "script execution via -e/-c flag",
            "script execution via heredoc",
            "shell command via -c/-lc flag",
        ],
    ),
    (
        "a2a_agents.iris",
        None,
    ),  # the old peer entry pointing at ubuntu-dev; the worker is `atlas` (hermes-fleet writes it)
]
for prof, desc in (
    (
        "infra",
        "Worker profile on ubuntu-dev: homelab operations, alerts, Ansible, Proxmox, Tailscale. Holds the fleet keys.",
    ),
    ("dev", "Worker profile on ubuntu-dev: coding in the repositories on that host."),
    ("jobs", "Worker profile on ubuntu-dev: the job search pipeline and its scrapes."),
):
    edits += [
        (f"a2a_agents.{prof}.url", f"{A2A}/{prof}"),
        (f"a2a_agents.{prof}.auth.type", "bearer"),
        (f"a2a_agents.{prof}.auth.token", "${A2A_TOKEN_ATLAS}"),
        (f"a2a_agents.{prof}.timeout", 600),
        (f"a2a_agents.{prof}.capabilities", [prof]),
        (f"a2a_agents.{prof}.description", desc),
    ]
for k, v in edits:
    upd(cfg_path, k, v)
os.chmod(cfg_path, 0o600)
print("applied", len(edits), "edits to", cfg_path)
