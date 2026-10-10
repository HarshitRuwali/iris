# deploy/fleet/

Operational scripts for the Hermes fleet that Iris orchestrates. They run on
**ubuntu-dev** (the worker, `argus`), which can reach the Iris box over SSH.
Install by copying into `~/.hermes/scripts/` on ubuntu-dev; this directory is
the canonical copy.

## fleet_failover.sh

Moves Iris's Matrix connection (`@iris`, device `HERMES`) between the desk box
and ubuntu-dev, one adapter at a time:

    fleet_failover.sh snapshot        save the worker files as the "worker" snapshot
    fleet_failover.sh to-ubuntu-dev   box gateway stopped; Iris answers from ubuntu-dev
    fleet_failover.sh to-box          worker back on ubuntu-dev; Iris back on the box
    fleet_failover.sh status          which host holds the HERMES device right now

Snapshots live in `~/.hermes/failover/iris/` (Iris-on-ubuntu-dev layout) and
`~/.hermes/failover/worker/` (the worker layout), each holding `.env`,
`config.yaml` and `SOUL.md`, owner-only. Refresh the Iris snapshot by hand
when her identity or config changes; `snapshot` refreshes the worker one.

Known limit: if the box is unreachable during `to-ubuntu-dev`, its gateway
cannot be stopped and will come back on boot as a second `@iris` poller. Run
`to-box` as soon as the box answers.

Rehearsed both ways on 2026-10-09; see `docs/fleet-reshape.md`.

## cutover-2026-10-10/

The one-shot scripts that performed the A2 identity swap, kept as the exact
record of what changed (they are not meant to be re-run on the live hosts):

- `box_config_edit.py`: Iris's settings applied to the box's `config.yaml`
  (round-trip, comments kept); run with the box's Hermes interpreter.
- `worker_config_edit.py`: ubuntu-dev's config turned into the worker's
  (served agents, routes disabled in place, memory agent id, stale peer).
- `envread.py` and `envswap.py`: move selected `.env` values between hosts
  over a pipe, so secrets never appear in argv or output. These two are
  generic and will serve the A1 restore as well.

These scripts predate the 2026-10-10 rename of the worker from `atlas` to
`argus` and still reference the old `A2A_TOKEN_ATLAS` token name; they stay
as the record of what ran. The rename scripts live in
`deploy/fleet/cutover-2026-10-10/rename-argus/`; its `NOTES.md` lists what
changed on each host and how to run the scripts.
