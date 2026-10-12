# Lint fixes after the run; logic unchanged.
"""Run on the Iris box: python3 - < box_config_rename.py
Repoints hand-added peers infra/dev/jobs at ${A2A_TOKEN_ARGUS}, removes the stale
a2a_agents.atlas entry and the stale A2A_TOKEN_ATLAS .env line. Prints no secret."""

import os
import re
import sys

home = os.path.expanduser("~/.hermes")
sys.path.insert(0, os.path.join(home, "hermes-agent"))
os.environ["HERMES_HOME"] = home
from pathlib import Path

import hermes_bootstrap  # noqa: F401
from utils import atomic_roundtrip_yaml_update

cfg = Path(home) / "config.yaml"


def comments():
    return sum(1 for l in cfg.read_text().splitlines() if l.lstrip().startswith("#"))


before = comments()
for peer in ("infra", "dev", "jobs"):
    atomic_roundtrip_yaml_update(
        cfg, f"a2a_agents.{peer}.auth.token", "${A2A_TOKEN_ARGUS}"
    )
atomic_roundtrip_yaml_update(cfg, "a2a_agents.atlas", None)
os.chmod(cfg, 0o600)
print("comment lines before/after:", before, comments())

env = Path(home) / ".env"
lines = env.read_text().splitlines(keepends=True)
kept = [l for l in lines if not re.match(r"A2A_TOKEN_ATLAS=", l)]
print("env lines removed:", len(lines) - len(kept))
env.write_text("".join(kept))
os.chmod(env, 0o600)
