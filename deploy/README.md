# deploy/

How the programs in `services/` are installed and run.
No program under `services/` reads these files.

- `voice/`: the desk voice loop on the box: systemd user units, the install,
  clip, smoke-test and deploy-check scripts, and the music speaker under `soloist/`. See
  [../docs/voice/index.md](../docs/voice/index.md).
- `hermes/`: Hermes-side setup on the box: `t3-mcp-login.sh` signs Hermes in to
  T3 Code's MCP endpoint. See [../docs/hermes-t3code.md](../docs/hermes-t3code.md).
  The `t3-digest` unit and timer here belong to the T3 project digest, installed by
  `voice/install.sh t3-digest`, see [../hermes/jobs/t3-digest/README.md](../hermes/jobs/t3-digest/README.md).
  `hermes-session-tidy` hides machine sessions from session lists so the Hermes Mobile app
  shows only real conversations. It runs `hermes sessions archive --include-open --yes` once
  per machine source (`api_server oneshot a2a tool`) for sessions idle more than 30
  minutes, and for the sources that hold deliveries he reads in the app (`push`, one session
  per notification, and `cron`, where scheduled runs and their push deliveries are filed)
  idle more than 2 days. It never touches `matrix`, `ios`, `android`, `gui`, `web`, `desktop`, `cli` or
  `tui` sessions: naming one in the override exits 2 before any call. Installed by
  `voice/install.sh hermes-session-tidy` (never enabled); run `hermes-session-tidy --dry-run`
  to list what it would hide, then `systemctl --user enable --now hermes-session-tidy.timer`
  (every 15 minutes, not persistent). Knobs: `HERMES_SESSION_TIDY_IDLE` (default `30m`),
  `HERMES_SESSION_TIDY_SOURCES` (space separated), `HERMES_SESSION_TIDY_DELIVERY_IDLE`
  (default `2d`), set with `systemctl --user edit hermes-session-tidy.service`. Archiving is
  a soft hide: nothing is deleted and the rows stay in the session store. The Hermes CLI has
  no unarchive command (`hermes sessions --help`), so undoing a hide means the app or
  Desktop client's own restore, or stopping the timer so no new sessions are hidden.
- `fleet/`: the Matrix failover script and the nightly Hermes update. See
  [fleet/README.md](fleet/README.md).
