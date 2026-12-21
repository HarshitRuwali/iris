# Auto-deploy

`iris-autodeploy` (the crate `services/iris-autodeploy`, installed by the `autodeploy` component of the
installer) deploys Iris on the machine that runs it when a pull request has merged
to `master` and its CI is green. It is a command that a systemd timer runs every five minutes.
It decides, deploys, verifies, rolls back when the deploy does not hold, and posts one Matrix
message about what it did.

## How a merge becomes a deploy

1. A pull request is squash-merged to `master` (see [Releasing](../releasing.md)). GitHub Actions runs
   `.github/workflows/ci.yml` on that push, so the merge commit gets check runs.
2. `iris-autodeploy.timer` starts `iris-autodeploy.service` five minutes after boot and five
   minutes after each run ends (`OnBootSec`, `OnUnitActiveSec`; the timer is not persistent, so
   a missed run is not replayed). The service runs `iris-autodeploy tick`.
3. The tick passes the gates below, in this order, and stops at the first that does not pass.
   Stopping is not an error: the next tick looks again.
4. When every gate passes, the tick deploys, verifies and posts.

## The gates

| Gate | Passes when | Otherwise |
|---|---|---|
| lock | no other tick is running (`$XDG_RUNTIME_DIR/iris-autodeploy.lock`) | the tick ends at once |
| paused | `iris-autodeploy pause` has not been run (or `resume` has since) | nothing is checked or changed |
| checkout | `IRIS_DEPLOY_CHECKOUT` is a clean worktree on `master` | refused with one Matrix post per distinct problem (not one per tick) |
| new commit | `origin/master` (after `git fetch origin master`) is not the commit the installer recorded last in `~/.local/share/iris/deployed.json` | nothing to do |
| earlier failure | the commit is not one whose deploy failed and was rolled back | waits for a newer commit |
| CI | every required check of the commit is present and completed with the conclusion `success`, `neutral` or `skipped`, and no other check run failed | see below |
| idle | no `.pending` and no `.speaking` file in the voice spool directory (`SPOOL_DIR`, default `<data dir>/voice-spool`) | tried again next tick; checked again right before the installer restarts anything, see below |

CI is read with `gh api repos/<owner>/<repo>/commits/<sha>/check-runs`; owner and repository come
from `git remote get-url origin`, and `gh` must be signed in on the machine. The required
checks are the job names of `.github/workflows/ci.yml` as the commit has it (`changed paths`,
`repo checks`, `pre-commit hooks`, `python`, `iris-claude-runs tests`, `rust` today, so a job added to the
workflow is required without a change here), or the comma separated
`IRIS_AUTODEPLOY_REQUIRED_CHECKS` when that is set. A required check that has no run yet or is
not completed makes the commit pending: the tick stops and waits. That matters because another
app's check run (a release bot) can complete before GitHub Actions has created its jobs, and
must never let a commit through alone. A check run, required or not, that completed with any
other conclusion (including `cancelled` and `timed_out`) is a failure: the tick posts
`Not deploying <short sha>: CI failed (<check names>)` once for that commit and does not post it
again, but it reads CI on every tick, so a re-run that turns green is deployed. A commit whose
CI is still not finished an hour after the first tick that saw it is posted once
(`its CI has not finished after 60 minutes`; a required check that never starts looks like a slow
one). A reply that cannot be read (more runs than one page holds, no job in `ci.yml`) is posted
once as a problem and never a pass; a `gh` that cannot be run fails the tick, which the journal
shows.

The deployed commit is the one of the newest entry in `deployed.json`, which `install.sh`
writes for every component it installs.

## What a deploy does

The order is what keeps a restart from cutting anything off, so it is fixed:

1. `git merge --ff-only <sha>` in the deploy checkout, with the exact commit that passed the
   gates (not whatever `origin/master` is by the time the merge runs).
2. `deploy/voice/install.sh --build-only all`: the pre-install checks and the one `cargo build
   --release` the installer would run (in the checkout's `target/`), and nothing else. Nothing is
   installed yet, so a build that fails is reported and the commit remembered, without a
   rollback (there is nothing to undo).
3. `deploy/voice/install.sh --dry-run --restart all`, now with the new binaries. It changes
   nothing; it catches a broken drop-in, and its `systemctl --user restart` lines say whether
   `iris-listen` is about to be restarted (before the build a Rust-only change to the listener
   would show as unchanged). When it will be, the tick first waits out the 60 second gap since
   the last listener restart.
4. The idle wait, immediately before the next step: when a voice request is in flight the tick
   looks every 10 seconds for up to 10 minutes. Past that nothing has been installed; the tick
   ends without a post and tries again at the next timer run (a busy loop is not a failure).
5. `deploy/voice/install.sh --restart all`. The installer builds (already done, so this is
   quick), copies the files that differ, and restarts the units whose files changed, once each
   ([install](install.md)). It never enables a unit.
6. The tick waits for what the restarts started to be up: when `iris-listen` was restarted, its
   `READY` line in its current run (the model takes 2 to 7 seconds to load), up to 45 seconds,
   and `iris-tts` and `iris-voice-relay` active. Past the limit it goes on: the deploy check says
   what is missing.
7. If the installer copied a file under `$HERMES_HOME` for the `hermes-plugins` or
   `hermes-skills` component, `hermes-gateway` is reloaded once, because plugins and skills load
   when it starts. It uses `systemctl --user reload hermes-gateway`, the unit's graceful restart:
   Hermes takes no new work, lets in-flight chat, cron and API turns finish, then exits and is
   started again by systemd, so a Matrix message being answered is not cut off. The tick waits
   for the loop to be idle first (the same wait as step 4). Past the limit it does not reload: the
   reload stays pending (in the state file and in the deploy post), and the first later tick
   that finds the loop idle does it and posts that it did. After a reload the tick waits up to
   120 seconds for `hermes-gateway` to be active again with a new main process id (the reload
   returns before the old process has gone); if it is not, the post says so, and the deploy
   check still decides. The `iris-matrix-send` binary that `hermes-plugins` also installs is
   outside `$HERMES_HOME` and needs no reload.
8. `iris-deploy-check --quiet` ([Deploy check](deploy-check.md#deploy-check)). Failure means a
   rollback, with one exception: when the only check that failed is the one named `microphone`
   (it reports a microphone that is muted, perhaps on purpose, which no deploy can fix), the deploy
   stands and the post says `Deploy check: pass with a warning, not rolled back (<detail>)`. The
   tick reads the check's `FAIL <name>:` lines and its summary line, and both must name
   `microphone` alone; output that is not the check's own is a failure.
9. If `iris-probe` is installed and its smoke suite exists, `iris-probe run --suite <suite>`. With
   either missing the step is skipped and the post says so. A failed smoke run is reported
   loudly in the post and does not roll back: a probe that fails for its own reasons must not
   restart the listener.
10. One post: `Deployed <short sha> (<n> PRs: <titles>). Components changed: <names>. Deploy
   check: pass. Smoke: <count>.` The titles are the subjects of the squash commits on `master`
   since the last deploy (for a merge commit, the pull request title in its body).

Which services restart is the installer's decision, from the drop-ins in
`deploy/voice/components/` (`restart` and `restart_if_active`); the deployer adds only the gateway
restart above. No voice service is restarted during a voice request: the idle gate is checked
right before the installer runs (after the build and the dry run, which can take minutes), and a
request that starts during the installer run itself is the one case the gate cannot cover,
because the build is already done and the restarts come within seconds.

The `iris-listen` restart has one more rule. The microphone firmware hangs when the listener
restarts twice in quick succession, so the tick keeps the time of the last restart it caused
(in the state file) and waits until 60 seconds have passed before an installer run that restarts
it again, and before every rollback, whether or not the deploy restarted it.

## Rollback

When the installer or the deploy check fails, the tick installs the previous commit again. A
failed build or dry run installed nothing, so it is reported without a rollback:

- The previous commit is the one `deployed.json` named before the deploy. It is checked out
  detached in the deployer's own worktree (`<data dir>/autodeploy/rollback-tree`), and
  `install.sh --restart --force-branch all` runs from there. The installer refuses a tree that
  is not a clean `master`, so the rollback passes `--force-branch`. Both runs build into the
  checkout's `target/`, so the rollback reuses the build cache.
- The rollback follows the same rules as a deploy: the 60 second listener gap first, then the idle
  wait (past the 10 minute limit the rollback runs anyway and the post says so: a broken deploy
  must not stay installed), then the installer, the waits for the units, and the deploy check.
  The check's result is in the post (`deploy check after the rollback: pass`, or `... FAILED`
  with the state `rollback-check-failed`).
- The failed commit is remembered and not tried again; the next commit that lands is.
- The post is `Deploy of <short sha> failed at <step>; rolled back to <prev sha>.` followed by
  the last lines of the failing output, cut to a short excerpt with anything that looks like
  a token, a secret assignment or a long random string replaced.
- A build or a dry run that fails installed nothing, so there is nothing to roll back. A failure with no
  earlier deploy on record has nothing to roll back to. A rollback that itself fails is said
  so in the post (`ROLLBACK ... FAILED`), and the installed files need a look.
- If the gateway had been restarted for the failed deploy, a restart is left pending so the
  old plugins load again.
- The installer only copies: a file the failed commit added (a new unit, a new binary) stays
  where it is after the rollback unless the earlier commit installs it too.

## Pause, resume and status

```
iris-autodeploy pause     # stop deploying until resume; a flag file
iris-autodeploy resume
iris-autodeploy status    # deployed commit, origin/master (as of the last fetch), CI, last result,
                          # remembered failure, gateway restart owed, last problem
iris-autodeploy tick --dry-run   # decide and say what would happen; posts, writes and installs nothing
```

Pause before sensitive work on the machine (a recording session, an experiment with the listener).
A paused tick checks nothing and changes nothing.

## Setup

`deploy/voice/install.sh autodeploy` installs the command and the two units; it never enables
them and prints these steps.

1. Make the deploy checkout, a worktree that nothing else edits: `git worktree add <path> master`.
   It must stay clean and on `master`. Do not develop in it.
2. Add `IRIS_DEPLOY_CHECKOUT=<path>` to `~/.config/iris/env` (the template is
   `deploy/voice/iris.env.example`). The other settings are in the
   [crate README](../../services/iris-autodeploy/README.md).
3. `iris-autodeploy status`, then `iris-autodeploy tick --dry-run`.
4. `systemctl --user enable --now iris-autodeploy.timer`.

The service runs with `Nice=15`, `CPUWeight=20` and `IOWeight=20`, below the voice services, and a
timeout of one hour for a tick that builds and waits for the gateway. Its `PATH` holds
`~/.cargo/bin` (the installer builds with `cargo`) and `~/.local/bin`.

## Why the deploy pulls

The repository is public, which does not make the machine that runs Iris reachable: it is not
reachable from GitHub. A GitHub
hosted job could not push a deploy in, and a self-hosted runner on the voice machine would let
any workflow code run there with the owner's rights: the machine holds the microphone, the
speaker, the Matrix session and the Hermes credentials. So the machine asks instead: a timer
runs a small program that fetches `origin/master`, reads the check runs GitHub already
produces for the merge commit, and runs the repository's own installer. Nothing from the
internet can start a deploy; the worst a repository write can do is merge a commit that
passes CI, and that is the same commit a person would have deployed by hand.

## Not covered

- A post that fails (the Hermes gateway is down) is logged to the journal and not retried. The
  state file and `iris-autodeploy status` still hold the result.
- A voice request that starts while the installer runs is not stopped; see above.
- The smoke step needs `iris-probe`, which is a separate piece, and its suite (the unit sets
  `IRIS_AUTODEPLOY_SMOKE_SUITE`, see the [crate README](../../services/iris-autodeploy/README.md));
  without either the step is skipped.
- A check run that is still running when a newer merge lands is read for the newer commit
  only; the older commit is never deployed alone.
