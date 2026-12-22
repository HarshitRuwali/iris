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

builds the binary, installs it as `~/.local/bin/iris-relay-live` with the script that starts it,
`~/.local/bin/iris-relay-start`, and puts the switch, off, at
`~/.config/systemd/user/iris-voice-relay.service.d/rust.conf.off` (systemd reads only `*.conf`).
Nothing is restarted. `deploy/voice/install.sh --dry-run relay-live` shows the plan.

## Switch over

Do it while nobody is talking to her: a restart ends the replies and timers in progress, as every
restart of the relay does.

```
~/.local/bin/iris-relay-start --reset
cd ~/.config/systemd/user/iris-voice-relay.service.d && cp rust.conf.off rust.conf
systemctl --user daemon-reload
systemctl --user restart iris-voice-relay
```

The first line forgets an earlier [automatic return](#the-automatic-return), which would keep the
Python relay running with the switch on.

Then check, in this order:

1. `systemctl --user status iris-voice-relay` says `active` and names `iris-relay-live` as the main
   process. (`ExecStart` names `iris-relay-start`, whichever relay it became.)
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

A session she was working on when a relay was killed is in `~/.local/share/iris/voice-notes/`, kept
and not run again, with either relay: each one moves a session there when it takes it. Nothing is
left behind in the spool for the other one.

## The automatic return

A Rust relay that crashes at every start would otherwise be started again every 10 seconds until
someone removed the switch. With the switch on, the unit runs `iris-relay-start`, which becomes the
Rust relay and counts the times it ended in a failure (a crash, an exit status other than 0, a time
limit; a stop or a restart by hand is none). At the third failure within five minutes:

- it runs the Python relay at the next start, some 10 seconds later;
- the journal gets one line, `iris-relay-start: the Rust relay failed 3 times within 300 s: back to
  the Python relay until iris-relay-start --reset`;
- the voice notes room gets one notice. If the gateway cannot take it, it is tried five times, a
  minute apart, and then dropped.

It never goes back to the Rust relay by itself: not when the Python relay fails too, not after a
reboot, and not when a new version is installed. To try again:

```
~/.local/bin/iris-relay-start --reset
systemctl --user restart iris-voice-relay
```

When the count of failures cannot be kept, because the disk is full or the state folder cannot be
written, a crash loop could not be told from a first crash. The Python relay is started then, with a
line in the journal (`... cannot be written, so failures cannot be counted: the Python relay runs`)
and no notice. That lasts until a start at which the count can be kept again.

It does not notice a relay that hangs, or one that runs and answers wrongly: switch back by hand
then. The record of a return is `iris/relay-start-returned` in `$XDG_STATE_HOME`
(`~/.local/state`), the count `iris/relay-start-failures` beside it. The test is `tests/relay-start-test.sh`.

## Two relays on one spool

It cannot happen, by three separate means:

- **One unit.** The switch changes what `iris-voice-relay` runs.
- **One lock.** Each relay takes an exclusive lock on the spool directory before it looks into it,
  and the kernel drops the lock when the process ends, however it ends. A second relay, started by
  hand or by mistake, waits a few seconds for the first to go and then exits with `another relay
  serves this spool: stop it first`.
- **One winner per file.** Either relay takes a session by renaming it into `voice-notes/`, which
  only one process can do. That holds even against an older Python relay without the lock.

The tests are `services/iris-relay-live/tests/one_relay.rs`.
