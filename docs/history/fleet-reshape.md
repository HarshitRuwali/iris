> Historical: not maintained. Kept for the record.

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

## Executed 2026-10-10 (A2)

The move above was carried out on 2026-10-09T22:36Z to 22:40Z, with Harshit
offline and the box on its current Kali install (the Ubuntu rebuild, A1, is
still pending; it restores Iris, not Argus, because Argus now lives on
ubuntu-dev). What was decided at run time:

- Argus was not retired: he moved from the box to ubuntu-dev and became the
  fleet's worker and delivery bot. The worker node is `argus` (ubuntu-dev),
  and he keeps his `@argus` Matrix account as the delivery-only bot, display
  name "Argus (worker)". The fleet node key is `argus` and
  `A2A_AGENT_NAME=argus`. The node was briefly named `atlas` on 2026-10-10
  before Harshit renamed it back.
- The bot runs with `MATRIX_ALLOWED_USERS` **empty**: the gateway's default
  deny drops every inbound message, including Iris's, and cron delivery
  still goes through the live adapter. Verified: a mention of the bot from
  Iris in the dev room got no reply, and the hand-run `daily_memory_ingest`
  was posted into the general room by `@argus`. The UNVERIFIED line above is
  resolved: an adapter with an empty allowlist delivers and never answers.
- `dev` and `jobs` rooms stay open; Iris answers them (they are in her
  free-response rooms) and delegates over A2A. The paused scrape keeps
  `deliver: origin`, which now posts as the bot.
- `profile_routes` on the worker are disabled in place, not deleted
  (deleting the list drags the following comment block out of the YAML).
- Iris reaches the served profiles as peers of their own: `a2a_agents.infra`,
  `dev`, `jobs` at `http://100.88.214.113:9900/<name>` with
  `${A2A_TOKEN_ARGUS}` and a 600 s timeout, beside the root peer `argus`
  written by `hermes-fleet`. The served profiles are named "Argus infra",
  "Argus dev" and "Argus jobs".
- Hermes CLI sessions have no A2A unless `a2a` is in `platform_toolsets.cli`;
  the box now has `[hermes-cli, a2a]`. The same will be needed for the
  `api_server` platform in B1.

Rollback: `deploy/fleet/fleet_failover.sh` (installed on ubuntu-dev as
`~/.hermes/scripts/fleet_failover.sh`) moves `@iris` between the hosts from
snapshots in `~/.hermes/failover/{iris,worker}`; rehearsed both ways on
2026-10-09 (`to-ubuntu-dev`, then `to-box`), each direction about 50 s. Since
2026-10-10 Iris has Matrix E2EE on, and the Iris snapshot also carries her
crypto store; see `deploy/fleet/README.md`. That rehearsal predates E2EE.
Evidence per test id is in the vault note `iris-build-and-tests.md`, phase A2.
