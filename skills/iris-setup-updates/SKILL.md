---
name: iris-setup-updates
description: Installs the nightly Hermes update (hermes-autoupdate): a timer that runs `hermes update`, checks that Hermes still works, and reports in Matrix. Use when the person wants Hermes kept up to date automatically; read "Read this before you enable it", the checks are written for the owner's two-machine fleet.
---
# Set up the nightly Hermes update (hermes-autoupdate)

`hermes-autoupdate` is one bash script, run by a systemd user timer every night. It runs
`hermes update --check`, updates when there is something new, runs a list of checks against the
updated install, and posts one line (success) or a failure report (with the old commit and the
rollback steps) to the Matrix home room. It never rolls anything back by itself. When this part
is done: `~/.local/bin/hermes-autoupdate`, the unit `hermes-autoupdate@.service` and one timer
are installed. It is optional: skip it if the person wants to update Hermes by hand.
It runs after the core and needs from it: Hermes installed with its gateway service
(`hermes-gateway.service`) running, and for the report the `iris-matrix-send` command and the
enabled `matrix-outbox` plugin (`iris-setup-hermes` steps 7 and 8) and a Matrix home room
(`iris-setup-matrix` step 5): the report goes to target `matrix`, the home room.

Follow the ground rules in `skills/iris-setup/RULES.md`.

## Read this before you enable it

The script has two roles, `worker` and `box`, written for the owner's own two machines
(`deploy/fleet/hermes-autoupdate/README.md`). The role picks a fixed list of checks that run
after every update; there is no option to drop or add a check (the lists `CHECKS_COMMON`,
`CHECKS_WORKER`, `CHECKS_BOX` are constants in the script). On a machine that is not one of
those two, some checks fail every night and the run exits 1 with a failure report, even though
the update itself worked. Checks, from the README and the script:

- Both roles: `disk-space` (at least 3 GB free on `/`), `gateway-active`
  (`hermes-gateway.service` active), `gateway-journal` (no `Failed to load plugin` or
  `Traceback` since the gateway started, and some lines), `plugins-enabled` (every name in
  `hermes config get plugins.enabled` shows as enabled in `hermes plugins list --plain`).
  These suit any install.
- `worker` adds: `model-queue` (restarts `hermes-model-queue.service` and expects HTTP 200 from
  `http://127.0.0.1:8099/v1/models`), `fleet-status` (`hermes-fleet status` must exit 0) and
  `a2a-iris` (an A2A round trip to an agent named `iris`). It needs a model queue proxy unit,
  the `hermes-fleet` command and a peer agent: not part of a first setup.
- `box` adds: `gate-deny-rules`, `gate-deny-live`, `gate-approval-live`, `gate-plain-live` and
  `gate-sudo-journal` (the sudo approval gate: the `sudo-approval-gate` plugin and its
  `approvals.deny` rules, `docs/approval-bridge.md`), `computer-use-doctor`
  (`hermes computer-use doctor`), `stt-local` (`stt.provider` must be `local` and
  `faster_whisper` importable) and `a2a-argus` (an A2A round trip to an agent named `argus`).
  The `box` role also runs the update with `--backup` (a full pre-update zip in
  `~/.hermes/backups/`).

So: a one-machine setup matches `box` best (it is the machine that runs Iris). On a fresh
single machine expect these `box` checks to fail every night: `a2a-argus` (no second Hermes
agent named `argus` reachable by A2A), `computer-use-doctor` (computer use not set up),
`stt-local` (Hermes's own speech to text is not set to `local` with faster-whisper),
`gate-sudo-journal` (no sudo rule for it, see "Needs root"), and, without the
`sudo-approval-gate` plugin and its approvals block (`iris-setup-hermes` steps 8 and 9),
`gate-deny-rules`, `gate-deny-live` and `gate-approval-live`. `gate-plain-live` should pass. Run the dry run (step 3), show the person which checks
pass and fail, and let them decide: enable it and live with the failing checks, or skip this
part. Do not claim a clean nightly run unless the dry run was clean. The repo offers no
single-machine role; say so in the report (see the list of repo problems at the end of
"When it goes wrong").

`deploy/fleet/fleet_failover.sh` is a different thing, for a two-machine setup, and out of scope
for a first setup. It moves Iris's Matrix connection between the desk machine and the worker
(`snapshot`, `to-devbox`, `to-box`, `status`), runs on the worker, and stops with a message
unless two settings are in its environment: `BOX_SSH` (`user@host` of the desk machine as `ssh`
takes it) and `BOX_HOME` (the Hermes home there, for example `/home/owner/.hermes`); `HERMES_HOME`
defaults to `~/.hermes`. Do not run it in a first setup.

## Ask the person

1. **Whether they want automatic updates at all**, after you have told them the section above:
   on one machine the nightly run reports failed checks every night. A person who does not
   want that skips this part. Which role: `box` for the machine that runs Iris (the only role
   to consider on a single machine), `worker` only for a second, helper machine with the
   pieces above.
2. **A yes to the dry run** (step 3), which runs real agent checks and, in the `box` role, two
   harmless elevated commands; and, after it, **a yes to enabling the timer** with the failing
   checks it showed. No credential is involved.
3. **The time**, only if 03:30 local time (box) or 03:00 local time (worker) does not suit,
   and the zone if the machine's clock is in another zone than theirs (see step 5).

## Needs root

Nothing for the install (files go to `~/.local/bin`, `~/.config/systemd/user` and
`~/.local/share/hermes-autoupdate`). Two things touch it:

- Lingering, so the timer fires while nobody is logged in (the installer warns when it is
  off), is owned by `iris-setup-machine` (step 3); here it is only checked.
- Role `box` only: the check `gate-sudo-journal` runs `sudo -n journalctl _COMM=sudo --since
  ...` (read from the script) and fails if that needs a password. The repo documents no sudoers
  rule for it, and a search of `docs/` and `deploy/` finds none, so what rule to add is the
  person's decision. A rule limited to that one command would be needed; none was checked.
  Without it that one check fails every night. Never write a sudoers file without the person's
  explicit yes and the exact line shown to them.

## Check first

```
command -v hermes hermes-autoupdate iris-matrix-send
hermes --version
systemctl --user cat 'hermes-autoupdate@.service'
systemctl --user list-timers 'hermes-autoupdate*' --all --no-pager
systemctl --user is-enabled hermes-autoupdate-box.timer hermes-autoupdate-worker.timer
systemctl --user is-active hermes-gateway.service
loginctl show-user "$(id -un)" -p Linger --value
ls -l ~/.hermes/logs/autoupdate/ ~/.local/state/hermes-autoupdate/
```

- `hermes` missing: stop, Hermes is not installed (the script exits 1 with `hermes is not on
  PATH`). `iris-matrix-send` missing: the report cannot be posted (it is kept in
  `~/.local/state/hermes-autoupdate/unsent-report.txt`, exit 4); install the `hermes-plugins`
  component first.
- A timer already listed with a NEXT time and a recent `LAST`: this part is done; say so and
  stop (the installer can be run again to refresh, it is safe).
- `hermes-gateway.service` not `active`: the checks `gateway-active` and `gateway-journal`
  will fail; fix the gateway first.
- Files in `~/.hermes/logs/autoupdate/` are past runs' logs (mode 0600); do not print them
  whole, they can hold command output.

## Steps

1. **Install without enabling.** `install.sh` enables the timer by default; `--no-enable`
   leaves it off. Run it from the repository root, as the user that owns the Hermes install:

   ```
   deploy/fleet/hermes-autoupdate/install.sh --role box --no-enable
   ```

   Use `--role worker` for a worker. Flags, all of them: `--role worker|box` (required),
   `--no-enable`, `-h`/`--help`. There is no `--dry-run` for the installer. It copies the script
   to `~/.local/bin/hermes-autoupdate`, `hermes-autoupdate@.service` and the role's timer to
   `~/.config/systemd/user/`, and for `box` also `deny_test.py` to
   `~/.local/share/hermes-autoupdate/`; then it runs `systemd-analyze --user verify` (it stops
   if a unit is rejected), `systemctl --user daemon-reload`, and ends with `systemctl --user
   list-timers` for the timer. Good: it exits 0 and prints the timer's row (with `--no-enable`
   the timer is not active, and a plain `list-timers` hides inactive timers, so it most
   likely prints `0 timers listed.`: check with `systemctl --user list-timers --all
   'hermes-autoupdate*'` instead; this was read in `install.sh`, not run). Re-running it is
   safe: it overwrites the same files.

2. **See the flags.**

   ```
   hermes-autoupdate --help
   ```

   Good: the usage `hermes-autoupdate --role worker|box [--dry-run] [--notify none|matrix]
   [--send-test]`. Exit status of the script: 0 up to date, or updated and every check passed;
   1 a step or check failed; 2 usage error; 3 update skipped by a precondition (less than 3 GB
   free); 4 the report could not be sent (takes precedence over 1 and 3).

3. **Dry run.** It does the update check, the preconditions and every post-check against the
   current install: no update, nothing sent to Matrix, the report is printed. It still runs the
   agent and A2A checks (real Hermes chat runs, which take model time and leave a few CLI
   sessions in `hermes sessions list`; in the `worker` role it also restarts
   `hermes-model-queue.service`). In the `box` role the gate checks ask the agent to run
   real elevated commands, `sudo -n passwd --status <user>` and `sudo -n true` (read from
   the script): both change nothing, but on a machine where the person has passwordless sudo
   and no approval gate they do run as root. Tell the person all of this before you run it,
   and run it only after their yes. It can take several
   minutes. Run it in the foreground with a long timeout:

   ```
   hermes-autoupdate --role box --dry-run --notify none
   ```

   Good: exit 0 and a report with each check marked `pass` (the per-check table is printed
   only when every check passed). A failed run prints `[dry-run] hermes-autoupdate FAILED on
   <host> (box)`, then `Failed: <name> (<detail>); ...`, the update outcome, the old commit
   and the log path, and exits 1. Read the failed checks: compare them with "Read this before you enable it" and tell the person
   exactly which fail and why; do not hide a failing check. The same through the unit (what the
   timer does), only if the person asks:

   ```
   systemctl --user set-environment HERMES_AUTOUPDATE_ARGS=--dry-run
   systemctl --user start hermes-autoupdate@box.service
   systemctl --user unset-environment HERMES_AUTOUPDATE_ARGS
   journalctl --user -u hermes-autoupdate@box.service --since -10min
   ```

   To prove the Matrix send works, run `hermes-autoupdate --role box --send-test`, which sends
   one line (`hermes-autoupdate test from <host>, ignore`) to the home room and nothing else.
   It needs the gateway running with the `matrix-outbox` plugin (the script first runs
   `iris-matrix-send --ping`). It never uses `hermes send`.

4. **Enable the timer** (only if the person decided to, after step 3):

   ```
   systemctl --user enable --now hermes-autoupdate-box.timer
   systemctl --user list-timers hermes-autoupdate-box.timer --no-pager
   ```

   Good: a NEXT time. The timers: `hermes-autoupdate-worker.timer` at 03:00 local time and
   `hermes-autoupdate-box.timer` at 03:30 local time, each with up to five minutes of random
   delay and `Persistent=true` (a run missed while the machine was off happens at the next
   boot; enabling with `--now` can therefore run a due catch-up at once). Equivalent: run
   `install.sh --role box` without `--no-enable`.

5. **A machine whose clock is in another zone** pins one with a drop-in (README):
   `systemctl --user edit hermes-autoupdate-box.timer`, and in the editor an empty
   `OnCalendar=` line (it clears the packaged time) and then
   `OnCalendar=*-*-* 03:30:00 Europe/London` with the person's IANA zone. The zone suffix needs
   a systemd that supports it, and `install.sh` runs `systemd-analyze --user verify` on the
   packaged unit only. After a change run `systemctl --user daemon-reload` and do not restart
   the timer (RULES.md: a restart fires the catch-up run). Do the edit non-interactively by
   writing `~/.config/systemd/user/hermes-autoupdate-box.timer.d/override.conf` with
   `[Timer]`, `OnCalendar=` and the new line, then `daemon-reload`; check with
   `systemctl --user cat hermes-autoupdate-box.timer`.

6. **What a run does** (to explain to the person). Takes an exclusive lock
   (`~/.hermes/logs/autoupdate/.lock`; a second run exits 0 with a message). Runs `hermes update
   --check` (three attempts, `HERMES_AUTOUPDATE_RETRY_SLEEP` seconds apart); when current it logs
   one line and exits 0 without notifying anyone. Before updating it records the old commit
   and version and needs 3 GB free on `/` (otherwise it skips, notifies, exits 3). It runs
   `hermes update --yes` (plus `--backup` on the box role), logs to
   `~/.hermes/logs/autoupdate/<UTC timestamp>.log` (kept 30 days), and counts the update as done
   only if it exited 0 and `~/.hermes/logs/update_receipts/latest.json` written after the run
   started says `outcome: success`. If the update fails no other check runs. Then it waits for
   the gateway to settle and runs every check of the role (a failed one does not stop the
   rest), and reports to the home room with `iris-matrix-send -q -t matrix --text-only -`
   after `iris-matrix-send --ping` succeeds (retried for about 60 seconds). An unsendable
   report is printed to the journal and saved in `~/.local/state/hermes-autoupdate/unsent-report.txt`
   (mode 0600), the run exits 4, and the next run that can send posts a line about it. The
   update channel is the one recorded in the install's config (the owner's hosts follow `main`;
   Hermes 0.21.7 made `stable` the default). `HERMES_AUTOUPDATE_CHANNEL` overrides it for the
   nightly runs only. All overrides are listed in the README, "Environment overrides"; set one
   for the timer with `systemctl --user edit hermes-autoupdate@box.service` and
   `Environment=NAME=value`.

## Verify

```
command -v hermes-autoupdate
hermes-autoupdate --help | head -2
systemd-analyze --user verify ~/.config/systemd/user/hermes-autoupdate@box.service ~/.config/systemd/user/hermes-autoupdate-box.timer
systemctl --user list-timers 'hermes-autoupdate*' --no-pager
hermes-autoupdate --role box --dry-run --notify none; echo "exit=$?"   # only when nothing ran it since step 3
```

Done means: the script and units are installed, `verify` prints nothing, the timer shows a NEXT
time (if the person chose to enable it), and the dry run's exit status and failing checks have
been reported to the person (exit 0 is a clean result; exit 1 with only the expected, explained
failures is acceptable only with the person's yes). The first real result arrives after the
first night: ask the person to look at the Matrix home room, or read
`journalctl --user -u hermes-autoupdate@box.service -n 30`.

## Rollback (what to tell the person, and do only on their request)

Nothing rolls back automatically. Disable the timer first, or the next run applies the update
again. The README's steps, with `<OLD_SHA>` from the failure report:

Box role (the update ran with `--backup`; the zip is in `~/.hermes/backups/`):

```
systemctl --user disable --now hermes-autoupdate-box.timer
systemctl --user stop hermes-gateway.service
hermes import --force ~/.hermes/backups/pre-update-<timestamp>.zip
git -C ~/.hermes/hermes-agent switch --detach <OLD_SHA>
hermes pm install
systemctl --user restart hermes-gateway.service
```

Worker role (no pre-update zip):

```
systemctl --user disable --now hermes-autoupdate-worker.timer
systemctl --user stop hermes-gateway.service
git -C ~/.hermes/hermes-agent switch --detach <OLD_SHA>
hermes pm install
systemctl --user restart hermes-model-queue.service hermes-gateway.service
```

`hermes import` restores configuration and state from before the update and loses what changed
since; it does not restore the code. `hermes pm install` makes the dependency environment match
the checked-out commit. To roll forward: `git -C ~/.hermes/hermes-agent switch main`, `hermes
update`, then `systemctl --user enable --now hermes-autoupdate-<role>.timer`. These are
destructive to recent state: the person's yes first (RULES.md). The README says it tested the
zip, `hermes import` into a scratch home and the git round trip, but not `hermes pm install` or
the whole sequence end to end.

## Tell the person

- What works: the timer and script are installed; at 03:30 local time (box) or 03:00 (worker)
  Hermes updates itself when an update exists, is checked, and the result is posted in Matrix
  (silence means "already current").
- What was skipped, and which checks were failing in the dry run and why (a second agent
  `argus`, the sudo gate, local speech-to-text, a model queue and fleet command are things
  the owner's two machines have).
- What still needs them: a decision on the failing checks, and the sudoers question for
  `gate-sudo-journal` if they use the `box` role.
- How to turn it off: `systemctl --user disable --now hermes-autoupdate-box.timer`.
- The rollback is manual and is described above.

## When it goes wrong

- Exit 1 every night with failed checks: expected on a machine without the owner's other
  pieces (see the check list). The update itself is fine when the failure report's update
  outcome says success (the report names the update outcome). There is no way to drop a check
  in the script.
- Exit 3: less than `HERMES_AUTOUPDATE_MIN_FREE_GB` (default 3) free on `/`. Free space; the
  update was skipped and the report says so.
- Exit 4: the report could not be sent. Read `~/.local/state/hermes-autoupdate/unsent-report.txt`
  (it can hold command output: summarise it, do not paste it) and check the gateway and the
  `matrix-outbox` plugin (`iris-matrix-send --ping`). The next run that can send posts a note.
- `hermes-autoupdate: another run holds ...; exiting`: a run is in progress; wait.
- `could not restart hermes-model-queue.service`, `hermes-fleet status exited ...`, a2a checks:
  `worker` checks on a machine that is not the owner's worker.
- `gate-sudo-journal`: `sudo -n journalctl failed`: needs passwordless `journalctl` through
  sudo (see "Needs root").
- `stt-local`: `stt.provider` is not `local`, or faster-whisper is missing; the script's advice
  is to reinstall with `hermes tools`, Speech-to-Text, Local Whisper.
- `the update check failed or printed a verdict this script does not know`: `hermes update
  --check` printed wording the script does not recognise (a Hermes release changed it) or
  failed three times.
- The timer fires at the wrong hour: it runs in the machine's local time; use step 5.
- Problems in the repo found while writing this skill: the README and `install.sh` give no
  single-machine role, so a first setup gets failing checks; the sudo rule needed by
  `gate-sudo-journal` is not documented; the `box` checks need the `argus` peer; the README's
  table names `devbox` and `deskbox` and the roles are written for those hosts.
