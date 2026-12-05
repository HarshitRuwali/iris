# deploy/fleet/

Operational scripts for the Hermes fleet that Iris orchestrates. They run on
**devbox** (the worker, `argus`), which can reach the Iris box over SSH.
Install by copying into `~/.hermes/scripts/` on devbox; this directory is
the canonical copy.

## hermes-autoupdate/

Nightly `hermes update` for both hosts, with checks after the update and a
Matrix report: one script run by a systemd user timer on devbox and on the
desk box. Unlike the scripts below it installs on both hosts with its own
`install.sh`. See
[hermes-autoupdate/README.md](hermes-autoupdate/README.md) for what it checks,
its environment overrides and the manual rollback.

## fleet_failover.sh

Moves Iris's Matrix connection (`@iris`, device `HERMES`) between the desk box
and devbox, one adapter at a time:

    fleet_failover.sh snapshot        save the worker files as the "worker" snapshot and
                                      pull the box's Matrix crypto store into the Iris one
    fleet_failover.sh to-devbox       box gateway stopped; Iris answers from devbox
                                      (her crypto store restored from the Iris snapshot)
    fleet_failover.sh to-box          worker back on devbox; Iris back on the box
    fleet_failover.sh status          which host holds the HERMES device right now

Two settings are required and have no default; the script stops with a message
naming the one that is missing: `BOX_SSH` (`user@host` of the desk box, as
`ssh` takes it, for example `owner@deskbox`) and `BOX_HOME` (the Hermes home on
the box, for example `/home/owner/.hermes`). `HERMES_HOME` (default `~/.hermes`)
is the devbox side.

    BOX_SSH=owner@deskbox BOX_HOME=/home/owner/.hermes fleet_failover.sh status

Snapshots live in `~/.hermes/failover/iris/` (Iris-on-devbox layout) and
`~/.hermes/failover/worker/` (the worker layout), each holding `.env`,
`config.yaml` and `SOUL.md`, owner-only. Refresh the Iris snapshot by hand
when her identity or config changes; `snapshot` refreshes the worker one and
the Iris crypto store (below), but not the Iris `.env`, `config.yaml` or
`SOUL.md`.

### Encryption (E2EE)

Since 2026-10-10 Iris runs `MATRIX_E2EE_MODE=optional` on the box: Element
creates every DM encrypted, and with the mode unset (which means `off`) the
Hermes Matrix adapter drops `m.room.encrypted` events without a log line.
Plain rooms keep working. Her device `HERMES` keeps its keys in
`platforms/matrix/store/` under the Hermes home, and the adapter refuses E2EE
when the local keys do not match the ones the server holds for the device. A
failover that moved only `.env`, `config.yaml` and `SOUL.md` would therefore
leave encrypted rooms silent again. So:

- `snapshot` copies the box's `platforms/matrix/store/` into
  `~/.hermes/failover/iris/matrix-store/` (directory `0700`, files `0600`),
  using `sqlite3 .backup` on the box because `crypto.db` is a live database.
  It needs the box reachable and leaves the previous copy in place if the pull
  fails.
- `to-devbox` puts that copy at the same relative path in devbox's
  Hermes home before starting the gateway (a non-empty store already there is
  kept as `store.bak.failover-<timestamp>`), and warns if the Iris snapshot's
  `.env` has no `MATRIX_E2EE_MODE=optional` or `required`.
- `to-box` leaves the store alone: the box's own store is authoritative, and
  the copy left on devbox is stale from then on.

Run `snapshot` after anything that changes the device's keys or sessions in a
way a failover would miss (a new encrypted room, a key rotation) and before
planned maintenance on the box. A copy that is older than the box's live store
can lack newer room keys; messages sent under those keys stay unreadable on
devbox until the sender's client shares them again.

Known limit: if the box is unreachable during `to-devbox`, its gateway
cannot be stopped and will come back on boot as a second `@iris` poller. Run
`to-box` as soon as the box answers.

Rehearsed both ways on 2026-10-09.
