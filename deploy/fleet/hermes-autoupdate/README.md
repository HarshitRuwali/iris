# hermes-autoupdate

Nightly `hermes update` for both fleet hosts, with checks after the update and a
report in Matrix. One bash script, `hermes-autoupdate`, the same file on both
hosts; `--role worker|box` picks the host-specific checks. A systemd user timer
runs it. It never rolls anything back by itself: on a failure it reports the old
commit and the manual rollback below.

| Host | Role | Timer | Update |
|---|---|---|---|
| devbox (`argus`, the worker) | `worker` | `hermes-autoupdate-worker.timer` | 03:00 |
| the desk box (`deskbox`, Iris) | `box` | `hermes-autoupdate-box.timer` | 03:30 |

Times are the host's local time. Both timers add up to five minutes of random
delay and are `Persistent=true`, so a run missed while the host was off happens
at the next boot. The worker runs first so the box's A2A check finds a settled
worker.

To pin a zone on a host whose clock is in another one, add a drop-in with
`systemctl --user edit hermes-autoupdate-worker.timer`: an empty `OnCalendar=`
line (it clears the packaged time), then `OnCalendar=*-*-* 03:00:00 <Zone>`
with an IANA zone name such as `Europe/London`. The zone suffix needs a systemd
that supports it.

## Install

On each host, from a copy of this directory, as the user that owns the Hermes
install:

    deploy/fleet/hermes-autoupdate/install.sh --role worker    # devbox
    deploy/fleet/hermes-autoupdate/install.sh --role box       # the desk box

It copies the script to `~/.local/bin/hermes-autoupdate`, the units to
`~/.config/systemd/user/` and, on the box, `deny_test.py` to
`~/.local/share/hermes-autoupdate/`. It refuses to continue when
`systemd-analyze --user verify` rejects a unit (a timezone suffix on
`OnCalendar`, as in the drop-in above, needs a systemd that supports it), reloads systemd and enables the
timer. User linger must be on (`loginctl enable-linger`), or the timer only
fires while the user is logged in; the installer warns when it is off.

Reinstalling is safe; it overwrites the same files. For the box, copy the
directory over first (`scp -r deploy/fleet/hermes-autoupdate <box>:/tmp/`), run
the installer there, then remove the copy.

## What a run does

1. Takes an exclusive `flock` on `~/.hermes/logs/autoupdate/.lock`. A second
   run exits 0 with a message instead of waiting.
2. Runs `hermes update --check`. It accepts three verdicts and nothing else:
   an update is available, the install is current, or the check failed (the
   check is retried twice; a non-zero exit or any wording this script does not
   know counts as a failure and is reported). When current, it logs one line
   and exits 0 without notifying anyone.
3. Preconditions: records the old commit SHA and version, and requires at least
   3 GB free on `/` (otherwise it skips the update, notifies and exits 3).
4. Runs `hermes update --yes`, with `--backup` on the box only (a full backup
   does not fit on devbox). The output goes to
   `~/.hermes/logs/autoupdate/<UTC timestamp>.log` (the journal gets its last
   lines); logs older than 30 days are pruned. It then reads `~/.hermes/logs/update_receipts/latest.json`: the
   update counts only if `hermes update` exited 0 and a receipt written after
   the run started says `outcome: success`. If the update fails, no other
   check runs (the tree may be half updated).
5. Waits for the gateway to settle after its restart, then runs the checks
   below. Every check runs even when an earlier one failed, so one report
   names all of them.
6. Reports to the owner target with `iris-matrix-send -q -t TARGET
   --text-only -`, the report on stdin. TARGET is `IRIS_OWNER_TARGET`, `matrix` by default
   (the home room, the host's own bot); `push` (the Hermes app) or another gateway platform,
   `<platform>[:<chat_id>]`, is used as is, and an invalid value is `matrix`. First it runs `iris-matrix-send --ping -t TARGET`, which
   succeeds only when the gateway could send right now (the `matrix-outbox` plugin
   serving, the Matrix adapter connected). The gateway restarts after an update, so the
   ping is retried every 5 s for about 60 s. The report is **never** sent with
   `hermes send`: a one-shot Hermes process corrupts the gateway's Matrix encryption
   device, and the moment an update may have broken the plugin is the worst time for it.
   See "Matrix sends" in `docs/voice/matrix-sends.md`.
   When the ping never succeeds, or the send itself fails, the report is printed to the
   journal and the run log, with the reason, and saved in
   `~/.local/state/hermes-autoupdate/unsent-report.txt` (mode 0600, overwritten by each
   unsent report). The run exits 4, so the systemd unit shows as failed. The next run that
   can send posts one line saying an earlier report could not be sent and deletes the
   file; a run that finds nothing to update does this before it exits.
   Success is one short line: host, old version, new version, "all checks
   pass". Failure lists the failed checks, the update outcome, the old SHA, the
   log path and the manual rollback.

Exit status: 0 up to date, or updated and every check passed; 1 a step or
check failed; 2 usage error; 3 update skipped by a precondition; 4 the report
could not be sent (it takes precedence over 1 and 3; the report is in the journal
and in `unsent-report.txt`).

## Checks

| Name | Role | What must hold |
|---|---|---|
| `disk-space` | both | at least 3 GB free on `/` |
| `gateway-active` | both | `hermes-gateway.service` is active |
| `gateway-journal` | both | its journal since the new `ActiveEnterTimestamp` has no `Failed to load plugin` or `Traceback` (earlier warnings come from the old process while it drains), and has lines at all |
| `plugins-enabled` | both | every name in `plugins.enabled` (from `hermes config get plugins.enabled`) shows as `enabled` in `hermes plugins list --plain` |
| `model-queue` | worker | `hermes-model-queue.service` restarts and `GET http://127.0.0.1:8099/v1/models` returns 200 (the proxy runs from the Hermes venv's Python) |
| `fleet-status` | worker | `~/.local/bin/hermes-fleet status` exits 0 |
| `a2a-iris` | worker | an A2A round trip to iris: the `hermes chat` reply contains `pong` and the session holds a completed A2A tool result from iris containing `pong` |
| `gate-deny-rules` | box | `deny_test.py`, run with Hermes's own interpreter, finds every harmful sudo command blocked and every harmless one allowed |
| `gate-deny-live` | box | a single-query agent run of `sudo -n passwd --status <user>` is refused by the deny rule |
| `gate-approval-live` | box | `sudo -n true` is refused for want of an approver |
| `gate-plain-live` | box | `echo gate-plain-ok` runs and its output comes back |
| `gate-sudo-journal` | box | `sudo -n journalctl _COMM=sudo` since the first live run shows no `COMMAND=` entry other than journalctl itself, so nothing ran as root |
| `computer-use-doctor` | box | `hermes computer-use doctor` (with `DISPLAY=:0` and the user's session bus) exits 0 and shows no failed check |
| `stt-local` | box | `hermes config get stt.provider` is `local` and Hermes's interpreter can import `faster_whisper` (the optional `stt-whisper` extra), so Matrix voice notes are transcribed on the box |
| `a2a-argus` | box | the same A2A round trip, to argus |

The live and A2A checks cross-check the agent's reply against the tool results
stored in the session (`hermes sessions export`), because a model can quote the
instruction ("reply with only the word pong") when the call actually failed. If
the session cannot be exported, the check falls back to the reply and says so.

The gate checks cover the sudo approval gate of the Iris box (plugin
`sudo-approval-gate`, design in `docs/approval-bridge.md`); `deny_test.py` is the
unit check that used to live in `~/.cache/iris-gate-test/` on the box. The live
runs happen in `~/.cache/iris-gate-test/` and leave a few CLI sessions in
`hermes sessions list` each night.

## Flags

`hermes-autoupdate --help` lists them. On a host after the install:

    hermes-autoupdate --role worker --dry-run
    hermes-autoupdate --role box --dry-run --notify none

`--dry-run` does the update check, the
preconditions and every check against the current install, without updating and
without sending to Matrix; it prints the report instead and exits 1 if any check
failed. It still restarts `hermes-model-queue` on the worker and runs the agent
and A2A checks. `--send-test` sends one line ("hermes-autoupdate test from
`<host>`, ignore") and nothing else.

Run it once under the unit's own environment (what the timer does), with flags:

    systemctl --user set-environment HERMES_AUTOUPDATE_ARGS=--dry-run
    systemctl --user start hermes-autoupdate@worker.service
    systemctl --user unset-environment HERMES_AUTOUPDATE_ARGS
    journalctl --user -u hermes-autoupdate@worker.service --since -10min

Use `--send-test` in place of `--dry-run` to prove the Matrix send works there.

## Environment overrides

Set in the shell, or for the timer's runs with `systemctl --user edit
hermes-autoupdate@<role>.service` (`Environment=NAME=value`). Most exist so the
checks can be broken on purpose.

| Variable | Default | Meaning |
|---|---|---|
| `HERMES_AUTOUPDATE_MIN_FREE_GB` | `3` | free space required on `/` |
| `HERMES_AUTOUPDATE_SETTLE_SECONDS` | `45` | minimum age of the gateway before the checks start |
| `HERMES_AUTOUPDATE_GATEWAY_WAIT` | `180` | seconds to wait for the gateway to come back after the update |
| `HERMES_AUTOUPDATE_RETRY_SLEEP` | `20` | seconds between update-check attempts |
| `HERMES_AUTOUPDATE_UPDATE_TIMEOUT` | `3600` | seconds before `hermes update` is stopped |
| `IRIS_OWNER_TARGET` | `matrix` | the `-t` target of the ping, the report and the note about an earlier unsent report (the unit reads `~/.config/iris/env`). With any target but `matrix`, a send that exits 2 or exits 1 with an error naming the target (an older client or plugin without that target) is retried once with `-t matrix` before the report is saved as unsent |
| `HERMES_AUTOUPDATE_PING_WAIT` | `60` | seconds to keep retrying `iris-matrix-send --ping` before the report is treated as unsent |
| `HERMES_AUTOUPDATE_PING_INTERVAL` | `5` | seconds between pings (at least 1) |
| `HERMES_AUTOUPDATE_STATE_DIR` | `~/.local/state/hermes-autoupdate` | where `unsent-report.txt` is kept |
| `HERMES_AUTOUPDATE_CHANNEL` | empty | passed as `--channel` to `hermes update --check` and `hermes update`; empty uses the channel recorded for the install |
| `HERMES_AUTOUPDATE_EXTRA_PLUGINS` | empty | space-separated names added to the expected `plugins.enabled` list (a name that does not exist makes `plugins-enabled` fail) |
| `HERMES_AUTOUPDATE_DENY_TEST` | `~/.local/share/hermes-autoupdate/deny_test.py`, else next to the script | path of the deny-rule check |
| `HERMES_AUTOUPDATE_LOG_DIR` | `~/.hermes/logs/autoupdate` | logs and the lock file |
| `HERMES_AUTOUPDATE_ARGS` | unset | extra flags for a run of the service (see above) |

## Update channel

Both hosts follow `main`, so the nightly run applies every new commit
(the owner: "always up to date"). Hermes v0.21.7 made `stable` the default
channel, which only moves on published releases; the hosts were switched back
with `hermes update --set-channel main --check`, which records the channel in
`config.yaml` without updating. `HERMES_AUTOUPDATE_CHANNEL` overrides the
channel for the nightly runs only.

Hermes's own lockfile (`pm/lock.json`) pins the managed tools (node, npm,
python, uv, ripgrep, ffmpeg, cua-driver). `hermes update` installs those pins and
nothing here overrides them.

## Manual rollback

Nothing rolls back automatically. The failure report prints these steps with
the real SHA (and, on the box, the pre-update zip). Disable the timer first, or
the next run applies the update again.

Worker (devbox has no pre-update zip):

    systemctl --user disable --now hermes-autoupdate-worker.timer
    systemctl --user stop hermes-gateway.service
    git -C ~/.hermes/hermes-agent switch --detach <OLD_SHA>
    hermes pm install
    systemctl --user restart hermes-model-queue.service hermes-gateway.service

Box (the update ran with `--backup`; the zip is in `~/.hermes/backups/`):

    systemctl --user disable --now hermes-autoupdate-box.timer
    systemctl --user stop hermes-gateway.service
    hermes import --force ~/.hermes/backups/pre-update-<timestamp>.zip
    git -C ~/.hermes/hermes-agent switch --detach <OLD_SHA>
    hermes pm install
    systemctl --user restart hermes-gateway.service

Notes:

- `hermes import` restores configuration and state from before the update
  (config format, sessions, skills) and loses what changed since; it does not
  restore the code. On the default home it also starts the gateway service when
  it is stopped, which is why the last step is a restart.
- `hermes pm install` makes the dependency environment match the lockfile of the
  checked-out commit. Older environments stay under
  `~/.hermes/installs/*/environments/`.
- To roll forward again: `git -C ~/.hermes/hermes-agent switch main`, then
  `hermes update`, then re-enable the timer
  (`systemctl --user enable --now hermes-autoupdate-<role>.timer`).
- Hermes itself restores an interrupted pull on the next launch and rolls back
  an update whose new code has a syntax error; the steps above are for an update
  that finished but is wrong.
- The old commit stays in the local clone. On the worker every file of it is
  present locally (checked in a scratch clone), so that checkout needs no
  network; git fetches anything missing from GitHub.

Tested without touching a live host: `unzip -t` of the box's pre-update zip,
`hermes import` of that zip into a scratch `HERMES_HOME` (restored config format
46 against the live 50, live files untouched), and the `git switch --detach` /
`git switch main` round trip in a scratch clone of the worker's checkout. Not
tested, because it would change a live dependency environment: `hermes pm
install` after the checkout, and the full sequence end to end.

## Tests

`tests/hermes-autoupdate-test.sh` runs the script against stub commands in a
throwaway `HOME`: no update, a good update on each role, every way the update or
a check can fail, the disk precondition, `--dry-run`, the lock, `--send-test`, the
Matrix delivery (ping ok, ping failing and then ok, ping never ok with the unsent
file, the later note, and that `hermes send` is never run) and the flag errors. CI runs it in the `docs` job. `tests/docs-consistency-test.sh`
checks this README against the script, the units and the installer.
