# deploy/

How the programs in `services/` and `training/` are built, installed and run.
No program under `services/`, `libs/` or `training/` reads these files.

- `containers/`: container images and the compose file for the Iris services
  and the training image. See [containers/README.md](containers/README.md).
- `voice/`: the desk voice loop on the box: systemd user units, the install,
  clip and smoke-test scripts, and the music speaker under `soloist/`. See
  [../docs/voice-loop.md](../docs/voice-loop.md).
- `hermes/`: Hermes-side setup on the box: `t3-mcp-login.sh` signs Hermes in to
  T3 Code's MCP endpoint. See [../docs/hermes-t3code.md](../docs/hermes-t3code.md).
- `fleet/`: the Hermes fleet cutover record and the failover script. See
  [fleet/README.md](fleet/README.md).
