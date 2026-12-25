# deploy/

How the programs in `services/` are installed and run.
No program under `services/` reads these files.

- `voice/`: the desk voice loop on the box: systemd user units, the install,
  clip, smoke-test and deploy-check scripts, and the music speaker under `soloist/`. See
  [../docs/voice/index.md](../docs/voice/index.md).
- `claude-runs/`: the install script, launcher and systemd unit of `iris-claude-runs`, Iris's own
  agent. See
  [../services/iris-claude-runs/README.md](../services/iris-claude-runs/README.md).
- `app/`: the install script, launcher and systemd unit of `iris-app`, Iris on the phone. See
  [../services/iris-app/README.md](../services/iris-app/README.md).
- `hermes/`: Hermes-side setup on the box: `t3-mcp-login.sh` signs Hermes in to
  T3 Code's MCP endpoint. See [../docs/hermes-t3code.md](../docs/hermes-t3code.md).
  The `t3-digest` unit and timer here belong to the T3 project digest, installed by
  `voice/install.sh t3-digest`, see [../hermes/jobs/t3-digest/README.md](../hermes/jobs/t3-digest/README.md).
- `fleet/`: the Matrix failover script and the nightly Hermes update. See
  [fleet/README.md](fleet/README.md).
