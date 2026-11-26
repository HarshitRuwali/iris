# deploy/

How the programs in `services/` are installed and run.
No program under `services/` reads these files.

- `voice/`: the desk voice loop on the box: systemd user units, the install,
  clip and smoke-test scripts, and the music speaker under `soloist/`. See
  [../docs/voice-loop.md](../docs/voice-loop.md).
- `hermes/`: Hermes-side setup on the box: `t3-mcp-login.sh` signs Hermes in to
  T3 Code's MCP endpoint. See [../docs/hermes-t3code.md](../docs/hermes-t3code.md).
  `install-t3-digest.sh` and the `t3-digest` unit and timer install the T3 project digest,
  see [../hermes/jobs/t3-digest/README.md](../hermes/jobs/t3-digest/README.md).
- `fleet/`: the Matrix failover script and the nightly Hermes update. See
  [fleet/README.md](fleet/README.md).
