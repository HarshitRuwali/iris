# iris-presence

`iris-presence`: decides whether the owner is home, away or unknown, from the phone on the
tailnet (a pong via a LAN address, or the phone's Wi-Fi address in the neighbour table) and
his kept voice, and runs the actions of a change (the lamp off when he leaves, a line to the owner target set by `IRIS_OWNER_TARGET`: `matrix` by default, the voice notes room else the home room) and the evening lamp
(the lamp on at sunset when he is home, or when he arrives after dark; it needs the place
`IRIS_WEATHER_LATLON`). It is one
stdlib-only Python file, `iris_presence.py`, installed as `~/.local/bin/iris-presence`, run
every 2 minutes by `iris-presence.timer` (`deploy/voice/iris-presence.service`).

It writes `presence.json` in the data directory; `iris-morning` reads it so the morning brief
is posted instead of spoken while he is away. The Hermes skill `hermes/skills/iris-presence/`
runs its `away`, `home` and `auto` commands.

- Signals, rules, overrides, settings and limits: [docs/voice/presence.md](../../docs/voice/presence.md)
- Install: `deploy/voice/install.sh presence` (and `hermes-skills` for the skill); the timer is
  enabled by hand.
- Tests: `python3 -I services/iris-presence/tests/test_presence.py`; found by name, so CI runs
  them with `tests/run-tests.sh python`.
