"""Turn ubuntu-dev's main config into the worker's (round-trip, comments kept).
Usage: venv/bin/python worker_config_edit.py <config.yaml path>"""

import os
import sys
from pathlib import Path

HOME = "/home/harshit/.hermes"
sys.path.insert(0, os.path.join(HOME, "hermes-agent"))
os.environ["HERMES_HOME"] = HOME
from utils import _roundtrip_load
from utils import atomic_roundtrip_yaml_update as upd

cfg_path = sys.argv[1]
served = {
    "infra": {
        "profile": "infra",
        "path": "infra",
        "name": "Atlas infra",
        "description": "Homelab operations on ubuntu-dev: alerts, Ansible, Proxmox, Tailscale. Holds the fleet keys.",
        "timeout": 600,
        "capabilities": ["infra", "ansible", "monitoring"],
    },
    "dev": {
        "profile": "dev",
        "path": "dev",
        "name": "Atlas dev",
        "description": "Coding in the repositories on ubuntu-dev.",
        "timeout": 600,
        "capabilities": ["coding"],
    },
    "jobs": {
        "profile": "jobs",
        "path": "jobs",
        "name": "Atlas jobs",
        "description": "The job search pipeline and its scrapes on ubuntu-dev.",
        "timeout": 600,
        "capabilities": ["jobs"],
    },
}
# profile_routes: disable each route in place (deleting the list would drag the comment block
# that follows it out of the file). The rooms are Iris's since 2026-10-10; nothing routes here.
yaml_rt, cfg = _roundtrip_load(Path(cfg_path))
routes = (cfg.get("gateway") or {}).get("profile_routes") or []
assert routes, "no profile_routes to disable; already done?"
for r in routes:
    r["enabled"] = False
cfg["gateway"].yaml_set_comment_before_after_key(
    "profile_routes",
    before="Disabled 2026-10-10: Iris's Matrix connection moved to the box (fleet cutover A2).\n"
    "The @argus bot on this host never answers, so nothing routes to a profile here;\n"
    "the infra/dev/jobs profiles are served over A2A instead (platforms.a2a.extra.agents).\n"
    "Kept, disabled, as the record of the old room -> profile map.",
    indent=2,
)
with open(cfg_path, "w") as fh:
    yaml_rt.dump(cfg, fh)
edits = [
    (
        "platforms.a2a.extra.agents",
        served,
    ),  # the profiles served over A2A at /infra, /dev, /jobs
    ("mcp_servers.open-memory.env.OPEN_MEMORY_AGENT_ID", "atlas"),
    (
        "a2a_agents.argus",
        None,
    ),  # retired peer; hermes-fleet writes `iris` at the box's address
]
for k, v in edits:
    upd(cfg_path, k, v)
os.chmod(cfg_path, 0o600)
print("applied", len(edits) + 1, "edits to", cfg_path)
