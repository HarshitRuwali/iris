# The approval bridge (A0-S6 design; layer 3 and the sudo gate are live, layers 1 and 2 are not built)

How Iris's tier policy (plan section 11) is enforced on top of what Hermes
actually provides. Facts below are from the Hermes source on devbox
(v0.21.4 canary 2026-09-30), read on 2026-10-09; file:line references are
into `~/.hermes/hermes-agent`.

## What Hermes provides

**Runs started through the API server do raise approvals.** The plan's
earlier reading ("API-server sessions deny dangerous commands instantly")
was too broad. The code keeps `is_ask` on for the `api_server` platform on
purpose: `hermes-agent/tools/approval.py:941-945` says api_server "relies on it for the
`/v1/runs` approval bridge (`approval.request` -> `POST /v1/runs/{id}/approval`)".
So for terminal commands and the other flagged-action gates, a run emits an
`approval.request` event and waits. `unattended_mode` (default `deny`) applies
only to `execute_code`, which is denied instantly with no event
(`hermes-agent/tools/approval.py:1273-1280`).

Run events on `GET /v1/runs/{id}/events` (`gateway/platforms/api_server_runs.py:176`):
`tool.started`, `tool.completed`, `reasoning.available`, `message.delta`,
`message.interim`, `subagent.start|complete`, `approval.request`,
`approval.responded`, `run.steered`, `run.completed|failed|cancelled|interrupted`.
Every event carries `event`, `run_id`, `timestamp`.

`approval.request` payload (`api_server.py:113-126`, `hermes-agent/tools/approval.py:861-868`):
`command` (redacted), `pattern_key`, `pattern_keys`, `description`,
`allow_permanent`, `allow_session`, optional `smart_denied`, `request_id`,
`choices` (one of `["once","deny"]`, `["once","session","deny"]`,
`["once","session","always","deny"]`). The run's status becomes
`waiting_for_approval`.

Resolve with `POST /v1/runs/{run_id}/approval`, JSON body:
`{"choice": "once|session|always|deny", "request_id": "<from the event>"}`
(`api_server_runs.py:1168-1217`; `approve`, `approved`, `allow` alias `once`).
Errors: 400 `invalid_approval_choice`, 409 `approval_not_active`,
409 `approval_not_pending`.

**Timeout.** `approvals.timeout`, default 300 s (`tools/approval_context.py:241-250`).
Unanswered means denied: the agent gets "BLOCKED: Command timed out without
user response. Silence is not consent." (`hermes-agent/tools/approval.py:883-886`).

**Hard deny list.** `approvals.deny`: fnmatch globs matched case-insensitively
against the whole command and each sub-command, applied before any mode or
`--yolo` (`security.md:157-180`, `tools/approval_floors.py:31`). There is no
`approvals.allow`; the allow side is `command_allowlist`.

**On the worker.** An A2A call to a served profile runs
`hermes chat -q <text> -Q --source a2a` as a subprocess with `HERMES_HOME`
pointed at the profile (`plugins/platforms/a2a/adapter.py:574-609`); its
approvals follow `approvals.single_query_mode` (default `deny`), not
`unattended_mode` (from `approval_context.py:149-155`; runtime behaviour
UNVERIFIED until A2-T3). Default reply timeout 300 s, per-agent `timeout` in
the served-agent entry.

## The design

Three layers, from the outside in. Layers 1 and 2 are designed but no program implements
them; layer 3 and the sudo gate below are what runs.

1. **Classification before dispatch (not built).** Iris classifies
   each request into a tier from `policy/tiers.yaml` plus her own judgement,
   and logs it. Tier 3, and tier 2 until the speaker model passes B1-T6, is
   not dispatched at all until a Matrix approval exists. This layer is what
   makes "ask before, not during" possible; Hermes's own approvals fire only
   when a command is about to run.

2. **The bridge (not built).** For every run Iris starts over `/v1/runs`, the bridge
   subscribes to the event stream. On `approval.request` it posts in Iris's
   room: the `description`, the redacted `command`, the tier, and "reply
   `yes` or react, expires in 10 min". It accepts only the owner's account's
   reply or reaction, then calls the approval endpoint with `choice: once`
   (never `always`; standing grants are policy-file changes, tier 3) and the
   `request_id`. No answer in 10 minutes: the bridge posts `deny` itself rather
   than waiting for Hermes's 300 s default, and says so in the room. Audit
   line for request, decision, who, and latency.

3. **Walls that hold whatever the prompt says.**
   - Iris's own profile: `approvals.deny` globs for the Never list (hypervisor
     reboot patterns, `git push * master`, `git push * main`, disabling
     Wazuh or Alloy units, `rm -rf /` shapes), `approvals.timeout: 600`.
   - The worker's `infra` profile: `approvals.single_query_mode: approve`
     (so a classified, Matrix-approved tier 2 action is not blocked a second
     time by a child nobody can answer), plus the same `approvals.deny` list.
     This is the one place where the policy trusts the classification layer;
     the deny globs are the backstop.
   - Branch protection and per-repo deploy keys make the git rules walls too
     (plan section 10).

## Open (layers 1 and 2)

- Whether `smart` approval mode's LLM verdict should stay on for Iris
  (auto-approving what it judges safe) or be set to `always_ask` so the tier
  file is the only judge. Default proposal: `always_ask`, measure the
  friction, relax per pattern with `session`/`command_allowlist` entries.
- Reaction handling in `matrix-sdk`: which reaction counts (proposal: 👍 only,
  from the owner's account, on the exact approval message).
- Whether a run blocked on an approval should keep its SSE connection open
  for 10 minutes or be polled via `GET /v1/runs/{id}`; both are supported.

## The sudo gate (live on the box since 2026-10-12)

The owner's rule for A1-T11: "sudo commands are restricted if harmful; or lets
ask for approval by default." `owner` keeps its passwordless sudo (it is also
his own account), so the limit lives in Hermes, read from the v0.21.5 source on
the box:

- **Harmful commands are refused.** `hermes/config/approvals.yaml` holds the
  `approvals.deny` globs (partitioning, sudoers, accounts and passwords,
  firewall flushes, stopping Tailscale, SSH, Wazuh or Alloy, root shells, and
  piping a download into sudo). Hermes's hardline list already blocks
  recursive deletes of system directories, `mkfs`, raw disk writes and
  shutdown or reboot.
- **Everything else that elevates asks the owner.** The plugin
  `hermes/plugins/sudo-approval-gate` returns `{"action": "approve"}` from a
  `pre_tool_call` hook when a `terminal`, `execute_code` or `process_manage`
  call uses `sudo`, `pkexec`, `doas` or `su`. Hermes routes that to
  `request_tool_approval` (`hermes-agent/tools/approval.py`), the same human gate as
  dangerous commands: the smart guardian never decides it; only `--yolo` or
  `approvals.mode: off` skip it; with nobody to answer (cron, `-q`, A2A,
  unattended) it is refused. The plugin checks the deny globs first and
  returns `block`, so the owner is never asked about a command that would be
  refused anyway. The `rule_key` is a hash of the exact command, so "always"
  on one command approves only that command.
- **Limit.** This is a guard inside the agent, not a privilege boundary:
  anything running as `owner` outside Hermes's tools can still use sudo.

Install on the box: `deploy/voice/install.sh hermes-plugins` copies the plugin directory to
`$HERMES_HOME/plugins/` (default `~/.hermes/plugins/`; it never enables a plugin) and builds and installs
the `iris-matrix-send` command, so it needs a Rust toolchain on the box, then add
`sudo-approval-gate` to `plugins.enabled`, paste the approvals block into
`~/.hermes/config.yaml`, then `systemctl --user restart hermes-gateway`.

Checks run on 2026-10-12 (results in the vault test note, A1-T11):
`test_gate.py` (also in CI); the deny globs against Hermes's own matcher;
single-query runs through the real agent loop, where the harmful command was
refused by its deny rule, the harmless `sudo -n true` was refused for want of
an approver, a plain `echo` ran, and the sudo journal stayed empty; with the
plugin switched off the same `sudo -n true` ran as root and appeared in the
journal. The Matrix approval path itself needs the owner and is still to run.
