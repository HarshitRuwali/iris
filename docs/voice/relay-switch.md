# Switching to the Rust relay

`iris-relay-live` (`services/iris-relay-live`) is the voice relay written in Rust. It reads the same
settings, serves the same spool and writes the same journal lines as the Python relay
(`services/iris-voice-relay`), and it is **installed off**: `iris-voice-relay` keeps running the
Python relay until the switch below is turned on by hand.

The switch is a drop-in of the relay's own unit, not a second unit. Every program that reads the
relay's journal or state by the name `iris-voice-relay` (the dashboard, `iris-latency`,
`iris-presence`, `iris-notify`, `iris-learn`, `iris-probe`, the deploy check, the deployer) works
the same with either relay, and systemd can never run both.

## What is not in it

Look at this list first. With the switch on, these do not exist:

- **The phone and watch endpoint** ([phone.md](phone.md)). The Python relay serves it and starts
  its recogniser; the Rust relay only logs `phone endpoint not served: only the Python relay has
  it` (`phone endpoint off` with `IRIS_PHONE_PORT=0`). The phone app cannot reach Iris while the
  switch is on.
- **iris-brain** ([brain.md](brain.md)). With `IRIS_BRAIN=1` the Rust relay does not start and says
  so.
- **`https` for the agent gateway and the memory service.** `HERMES_API` and `IRIS_MEMORY_URL` must
  be plain `http` addresses, or the relay does not start. The fast tier takes both.
- **Settings are read once, at start.** The Python relay reads some of them on every use. After an
  edit of `~/.config/iris/env` either relay needs a restart, since the unit reads that file only
  then.

The transcript of every scenario in `libs/iris-scenarios` is recorded from the Python relay, and
the Rust relay passes them all (`cargo test -p iris-relay-live`).

## Install

```
nice -n 15 deploy/voice/install.sh relay-live
```

builds the binary, installs it as `~/.local/bin/iris-relay-live` and puts the switch, off, at
`~/.config/systemd/user/iris-voice-relay.service.d/rust.conf.off` (systemd reads only `*.conf`).
Nothing is restarted. `deploy/voice/install.sh --dry-run relay-live` shows the plan.

## Switch over

Do it while nobody is talking to her: a restart ends the replies and timers in progress, as every
restart of the relay does.

```
cd ~/.config/systemd/user/iris-voice-relay.service.d && cp rust.conf.off rust.conf
systemctl --user daemon-reload
systemctl --user restart iris-voice-relay
```

Then check, in this order:

1. `systemctl --user show iris-voice-relay -p ExecStart -p ActiveState` names `iris-relay-live` and
   says `active`.
2. `journalctl --user -u iris-voice-relay -n 20 -o cat` ends with `relay up, spool ...`.
3. `iris-deploy-check` has no new `FAIL`.
4. Ask for the time, switch the lamp, ask a question only Hermes can answer, and say "stop" while
   she speaks. `iris-latency --since today` then shows rows for `local` and `hermes`.

## Switch back

```
rm ~/.config/systemd/user/iris-voice-relay.service.d/rust.conf
systemctl --user daemon-reload
systemctl --user restart iris-voice-relay
```

Nothing has to be converted: both relays use the same files. Timers and what was held for the end
of a call are in memory only, so they are lost at a restart in either direction.

## Two relays on one spool

It cannot happen, by three separate means:

- **One unit.** The switch changes what `iris-voice-relay` runs.
- **One lock.** Each relay takes an exclusive lock on the spool directory before it looks into it,
  and the kernel drops the lock when the process ends, however it ends. A second relay, started by
  hand or by mistake, waits a few seconds for the first to go and then exits with `another relay
  serves this spool: stop it first`.
- **One winner per file.** The Rust relay takes a session by renaming it to a private name, which
  only one process can do. That holds even against an older Python relay without the lock.

A session that was taken and not finished when the relay was killed is moved to `voice-notes/` at
the next start and not run, since nobody can say how much of it was done (`session <name> was cut
off by a restart: kept, not run`). The tests are `services/iris-relay-live/tests/one_relay.rs`.
