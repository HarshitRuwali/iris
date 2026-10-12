# Rename atlas -> argus (2026-10-10, backup suffix .bak.pre-rename-20261010T075057Z)

## ubuntu-dev (~/.hermes unless noted)
- config.yaml: platforms.a2a.extra.agents.{infra,dev,jobs}.name -> "Argus <x>"; mcp_servers.open-memory OPEN_MEMORY_AGENT_ID -> argus; hermes-fleet apply wrote a2a_agents.iris (unchanged) [worker_config_rename.py]
- .env: A2A_AGENT_NAME=argus (written by hermes-fleet apply)
- SOUL.md: worker SOUL rewritten for Argus (final/SOUL.md.worker)
- scripts/fleet_failover.sh, scripts/check_matrix_rooms.py: comment/label wording
- ~/.config/hermes-fleet/fleet.yaml: node atlas -> argus, comments rewritten
- ~/.local/bin/hermes-claude-doctor, hermes-claude-doctor-iris, hermes-claude-doctor-argus (tombstone, exit 64)
- failover/worker re-snapshotted with fleet_failover.sh snapshot (no backup; snapshot dir is itself the copy)
- hermes-fleet apply also made its own backups: config.yaml.bak.fleet-20261010_075117, .env.bak.fleet-20261010_075117

## Iris box (sp00f@100.71.146.71, ~/.hermes)
- config.yaml: a2a_agents.{infra,dev,jobs}.auth.token -> ${A2A_TOKEN_ARGUS}; a2a_agents.atlas removed; a2a_agents.argus written by apply [box_config_rename.py]
- .env: A2A_TOKEN_ATLAS line removed; A2A_TOKEN_ARGUS, A2A_PEER_TOKENS, A2A_TRUSTED_PEERS rewritten by apply
- memories/MEMORY.md, memories/USER.md, memories/MEMORY_MODELS.md [box_memory_rename.py]
- scripts/check_matrix_rooms.py [box_script_rename.py]
- apply backups: config.yaml.bak.fleet-*, .env.bak.fleet-* (timestamp of apply)

## Matrix
- @argus:matrix.sp00fexpl01t.rocks displayname "Atlas (delivery bot)" -> "Argus (worker)" [set_matrix_displayname.py]

## Run notes
- Box scripts run with the standalone python via ssh stdin: ssh sp00f@100.71.146.71 '/home/sp00f/.hermes/tools/python-3.14.7+20260901-linux-x64/bin/python3 -' < script.py (the box's plain python3 wrapper rejects "-").
- Non-interactive ssh on the box has no ~/.local/bin on PATH; use ~/.local/bin/hermes.
