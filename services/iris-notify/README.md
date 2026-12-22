# iris-notify

Proactive notices for Iris: the heads-up before a meeting, a T3 thread that finished, a new
infrastructure alert, the evening wrap and the weekly summary. A notice is spoken when the
owner is home and posted to Matrix when he is away; results of long background work and the
two summaries are Matrix only, and work content goes to the work room or nowhere.

Which T3 threads count as work is decided by the relay's rules (`iris_work.py`): the digest's
work flag, the terms of `context/work-terms.json`, and the owner's own always-work terms, one
per line in `$IRIS_SITE_WORK_TERMS` (default `${XDG_CONFIG_HOME:-~/.config}/iris/work-terms`).

Standard library only, Python 3.11 or later. One short pass a minute, run by
`deploy/voice/iris-notify.timer`.

```
iris-notify status
iris-notify dry-run
```

The routing rules, the sources, every setting and how to turn it on are in
[Notifications](../../docs/voice/notifications.md#notifications) in the voice loop runbook and
[its settings](../../docs/voice/config/iris-notify.md), which are the one place they are written down.

| File | Job |
|---|---|
| `iris_notify.py` | The command line (`tick`, `status`, `test`, `dry-run`) and the pass over the sources. |
| `iris_notify_core.py` | Notices, the state file, `route` (where a notice goes) and `relay_module`, which loads the relay's `iris_morning.py` (the announce writer) and `iris_work.py` (the work rules) so there is one copy of each. |
| `iris_notify_config.py` | Settings from the environment and `~/.config/iris/env` (the one loader; a hand-run command needs it, the unit also has `EnvironmentFile=`). |
| `iris_notify_deps.py` | Everything outside the program: the clock, presence, the voice spool, Matrix, iris-mail, the T3 digest, the journals. |
| `iris_notify_meetings.py`, `iris_notify_t3.py`, `iris_notify_wrap.py`, `iris_notify_weekly.py`, `iris_notify_alerts.py` | One source each. |
| `iris_notify_journal.py` | Counts from the listener's and the relay's journals, for the wrap and the weekly summary. |

## Rust program

The same notifier in Rust (`src/`, on `iris-core`, `iris-host` and `iris-pyjson`). It takes the
same command line, settings, state file, lock and announce files and writes the same journal
lines, so either program can run any pass. The Python one stays the default: `install.sh
notify-rust` only puts the binary at `~/.local/bin/iris-notify-rs`, and no unit uses it.

Switch the timer's pass to it:

```
deploy/voice/install.sh notify-rust
iris-notify-rs dry-run
systemctl --user edit iris-notify      # add the three lines below
```

```ini
[Service]
ExecStart=
ExecStart=%h/.local/bin/iris-notify-rs tick
```

The next pass (within a minute) uses it; nothing is restarted. Go back with
`systemctl --user revert iris-notify`.

Differences: the latency percentiles are compiled in (`IRIS_NOTIFY_LATENCY_DIR` is not read);
a broken source cannot raise, so there is no `source <name> failed:` line, and a damaged event in
the state file is passed over in silence; a settings file that is not UTF-8 stops both programs
with exit 1, here with one line where Python prints a traceback; the text of an unexpected I/O
error is the operating system's.

## Tests

Standard library only; every program the notifier talks to is a fake (the `fakes.py` beside the tests),
and nothing touches the live data directory, the voice spool or the gateway's Matrix socket.
From the repository root:

```
python3 -I services/iris-notify/tests/test_routing.py
python3 -I services/iris-notify/tests/test_sources.py
python3 -I services/iris-notify/tests/test_cli.py
python3 -I hermes/plugins/alerts-log/test_alerts_log.py
```

They are found by name, so `tests/run-tests.sh python` (and CI) runs them.

`cargo test -p iris-notify` runs the Rust unit tests and the parity harness (`parity.py`), which runs both
programs on the same fixtures with stub `iris-mail`, `iris-matrix-send`, `journalctl` and `wpctl`
and compares output, state and announce files and the stubs' calls.
