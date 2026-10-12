# Lint fixes after the run; logic unchanged.
"""Run on ubuntu-dev: ~/.hermes/hermes-agent/venv/bin/python3 worker_config_rename.py
Renames the served-agent display names and the open-memory agent id from atlas to argus."""

import os
import sys

home = os.path.expanduser("~/.hermes")
sys.path.insert(0, os.path.join(home, "hermes-agent"))
os.environ["HERMES_HOME"] = home
from pathlib import Path

from utils import atomic_roundtrip_yaml_update

cfg = Path(home) / "config.yaml"


def comments():
    return sum(1 for l in cfg.read_text().splitlines() if l.lstrip().startswith("#"))


before = comments()
for p in ("infra", "dev", "jobs"):
    atomic_roundtrip_yaml_update(
        cfg, f"platforms.a2a.extra.agents.{p}.name", f"Argus {p}"
    )
atomic_roundtrip_yaml_update(
    cfg, "mcp_servers.open-memory.env.OPEN_MEMORY_AGENT_ID", "argus"
)
os.chmod(cfg, 0o600)
print("comment lines before/after:", before, comments())
