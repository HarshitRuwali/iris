# Fleet reshape: cron jobs and rooms (A0-S7 inventory; executed in A2)

Inventory of every Hermes cron job on ubuntu-dev on 2026-10-09 and its new
home once Iris's Matrix connection moves to the box (plan section 5, step 6).

| Profile | Job | Schedule | What | Delivers today | Depends on | After A2 |
|---|---|---|---|---|---|---|
| default | `daily_memory_ingest` | `0 1 * * *` UTC, `no_agent` script | `~/.hermes/scripts/ingest_daily.sh` -> `~/homelab-infra/memory/scripts/ingest_daily.sh` (vault and CONTINUITY files into the memory API) | `all` = the Matrix home room (`MATRIX_HOME_ROOM`), UNVERIFIED whether any other platform qualifies | the memory repo checkout and venv on ubuntu-dev, memory API `10.10.50.190:8080`; Matrix for delivery only | **stays on ubuntu-dev**, moved into the worker's main profile; `deliver` to the delivery-only bot, which posts the summary in Iris's room (or `deliver: none` and Iris reads the ingest log on request) |
| infra | `post-reboot check ubuntu-dev` | `once` 2026-10-08, completed | read-only post-reboot check | `origin` = Homelab Alerts room | `~/infra/bin/central`, `systemctl` on ubuntu-dev | completed, nothing to move; future one-shots like it deliver via the delivery bot |
| jobs | `nightly-sde-job-scrape` | `30 20 * * *` UTC, **paused** since 2026-09-11 | scrape SDE listings, post to the jobs room; model qwen via the queue | `origin` = jobs room | `ai-vm` provider (queue proxy), internet | stays paused on the worker; when resumed, `deliver` via the delivery bot into the jobs room |
| dev | (none) | | | | | |

Findings:

- Every active job delivers through the Matrix adapter on ubuntu-dev today.
  None uses the vault directly. `dev` has no jobs.
- `daily_memory_ingest` is in the **default** profile's store (the plan
  earlier said `jobs`): it moves with the host, not with Iris's identity.
- `hermes cron list` and `hermes -p <profile> cron list` work for the
  inventory; completed one-shots need `--all`.

Rooms after A2:

| Room | Today | After A2 |
|---|---|---|
| Iris's home room | Iris (default profile) | Iris, from the box |
| Homelab Alerts, Security Alerts | alerts from the `matrix-webhook` relay (independent of Hermes); mentions routed to `infra` | alerts unchanged; mentions reach Iris on the box, who delegates to `infra` over A2A (served agent) |
| dev | routed to `dev` profile | Iris answers and delegates to `dev` over A2A, or the room closes (Harshit's call) |
| jobs | routed to `jobs` profile; cron results | the delivery bot posts cron results; questions go to Iris |
| Iris x Argus | bot-to-bot, disabled | retired |

A2A served agents on the worker (`platforms.a2a.extra.agents`, shape from
`adapter.py:371-420`): entries for `infra` (and `dev`, `jobs` if wanted), each
with `profile`, `path`, `description`, `timeout` (600 for `infra`; the
default 300 s is too short for an Ansible check run). The forwarded run is a
`hermes chat -q` child with `HERMES_HOME` set to the profile's home.

The delivery-only bot: the `@argus` account renamed; on the worker with
`platforms.matrix.enabled: true` but no free-response rooms,
`MATRIX_ALLOWED_USERS` excluding `@iris`, and Iris's allowlist excluding it,
so neither can start a turn in the other. UNVERIFIED whether Hermes can run
a Matrix adapter purely for cron delivery without answering mentions from an
allowed user; if not, the bot's allowed-user list is empty and Harshit's
questions go to Iris only.
