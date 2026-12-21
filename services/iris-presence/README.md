# iris-presence

`iris-presence`: decides whether the owner is home, away or unknown, from the phone on the
tailnet (a pong via a LAN address, or the phone's Wi-Fi address in the neighbour table) and
his kept voice, and runs the actions of a change (the lamp off when he leaves, a Matrix line) and the evening lamp
(the lamp on at sunset when he is home, or when he arrives after dark; it needs the place
`IRIS_WEATHER_LATLON`). It is one Rust binary (a library with the rules, and a `main` around
it), installed as `~/.local/bin/iris-presence` by `deploy/voice/install.sh presence`, run
every 2 minutes by `iris-presence.timer` (`deploy/voice/iris-presence.service`).

It writes `presence.json` in the data directory; `iris-morning` reads it so the morning brief
is posted instead of spoken while he is away. The Hermes skill `hermes/skills/iris-presence/`
runs its `away`, `home` and `auto` commands.

- Signals, rules, overrides, settings and limits: [docs/voice/presence.md](../../docs/voice/presence.md)
- Install: `deploy/voice/install.sh presence` (and `hermes-skills` for the skill); the timer is
  enabled by hand.
- Code: `cli.rs` (the command line, read as `argparse` read it), `commands.rs` (the commands and
  what they print), `tick.rs` (one decision and its actions), `decide.rs` (the hysteresis, the
  override, the evening lamp's bookkeeping), `sun.rs`, `net.rs` (the ping, the address range
  and the neighbour table), `system.rs` and `run.rs` (the tools it runs: `tailscale`, `ip`,
  `ping`, `journalctl`, `iris-lamp`, `iris-matrix-send`), `state.rs` (`presence.json` and its
  lock), `config.rs`. The clock, the ISO date reading and the announce file come from
  [`libs/iris-host`](../../libs/iris-host/README.md) (`iris-spool` only reads).
- Tests: `cargo test -p iris-presence`. The decision tests drive `tick` with a fake system
  (a clock, the phone signal, the voice and every action are fields of the fake); the real
  system is run against stub executables in a temporary directory, and the binary against the
  same stubs. They never touch the real data directory, lamp or Matrix.
