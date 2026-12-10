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
| CI | every check run of the commit is completed with the conclusion `success`, `neutral` or `skipped` | see below |
| idle | no `.pending` and no `.speaking` file in the voice spool directory (`SPOOL_DIR`, default `<data dir>/voice-spool`) | tried again next tick |

CI is read with `gh api repos/<owner>/<repo>/commits/<sha>/check-runs`; owner and repository come
from `git remote get-url origin`, and `gh` must be signed in on the machine. A check run that is
not completed, or a commit with no check run yet, is pending: the tick stops and waits. A check
run that completed with any other conclusion (including `cancelled` and `timed_out`) is a
failure: the tick posts `Not deploying <short sha>: CI failed (<check names>)` once for that
commit and does not post it again, but it reads CI on every tick, so a re-run that turns green
is deployed. A reply with more runs than one page holds is an error (the tick fails and says
so), never a pass.

The deployed commit is the one of the newest entry in `deployed.json`, which `install.sh`
writes for every component it installs.

## What a deploy does

1. `git merge --ff-only origin/master` in the deploy checkout.
2. `deploy/voice/install.sh --dry-run --restart all`. It changes nothing; it catches a broken
   drop-in before anything is installed, and its `systemctl --user restart` lines say whether
   `iris-listen` is about to be restarted.
3. `deploy/voice/install.sh --restart all`. The installer builds the Rust packages (`cargo build
   --release`, in the checkout's `target/`), copies the files that differ, and restarts the
   units whose files changed, once each ([install](install.md)). It never enables a unit.
4. If the installer copied a file under `$HERMES_HOME` for the `hermes-plugins` or
   `hermes-skills` component, `hermes-gateway` is restarted once, because plugins and skills load
   when it starts. It uses `systemctl --user reload hermes-gateway`, the unit's graceful restart:
   Hermes takes no new work, lets in-flight chat, cron and API turns finish, then restarts, so a
   Matrix message being answered is not cut off. The tick checks the idle gate again first. When a voice request is in flight
   it looks again every 10 seconds for up to 10 minutes. Past that it does not restart: the
   restart stays pending (in the state file and in the deploy post), and the first later tick
   that finds the loop idle does it and posts that it did. The `iris-matrix-send` binary that
   `hermes-plugins` also installs is outside `$HERMES_HOME` and needs no restart.
5. `iris-deploy-check --quiet` ([Deploy check](deploy-check.md#deploy-check)). Failure means a
   rollback.
6. If `iris-probe` is installed and its smoke suite exists, `iris-probe run --suite <suite>`. With
   either missing the step is skipped and the post says so. A failed smoke run is reported
   loudly in the post and does not roll back: a probe that fails for its own reasons must not
   restart the listener.
7. One post: `Deployed <short sha> (<n> PRs: <titles>). Components changed: <names>. Deploy
   check: pass. Smoke: <count>.` The titles are the subjects of the squash commits on `master`
   since the last deploy (for a merge commit, the pull request title in its body).

Which services restart is the installer's decision, from the drop-ins in
`deploy/voice/components/` (`restart` and `restart_if_active`); the deployer adds only the gateway
restart above. No voice service is restarted during a voice request: the idle gate is checked
before the installer runs, and a request that starts during an installer run is the one
case the gate cannot cover, because a voice request takes seconds and the installer's restarts
come at its end.

The `iris-listen` restart has one more rule. The microphone firmware hangs when the listener
restarts twice in quick succession, so the tick keeps the time of the last restart it caused
(in the state file) and waits until 60 seconds have passed before an installer run or a
rollback that restarts it again.

## Rollback

When the installer or the deploy check fails, the tick installs the previous commit again:

- The previous commit is the one `deployed.json` named before the deploy. It is checked out
  detached in the deployer's own worktree (`<data dir>/autodeploy/rollback-tree`), and
  `install.sh --restart --force-branch all` runs from there. The installer refuses a tree that
  is not a clean `master`, so the rollback passes `--force-branch`. Both runs build into the
  checkout's `target/`, so the rollback reuses the build cache.
- The failed commit is remembered and not tried again; the next commit that lands is.
- The post is `Deploy of <short sha> failed at <step>; rolled back to <prev sha>.` followed by
  the last lines of the failing output, cut to a short excerpt with anything that looks like
  a token, a secret assignment or a long random string replaced.
- A dry run that fails installed nothing, so there is nothing to roll back. A failure with no
  earlier deploy on record has nothing to roll back to. A rollback that itself fails is said
  so in the post (`ROLLBACK ... FAILED`), and the installed files need a look.
- If the gateway had been restarted for the failed deploy, a restart is left pending so the
  old plugins load again.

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

The repository is private and the machine that runs Iris is not reachable from GitHub. A GitHub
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
- The smoke step needs `iris-probe`, which is a separate piece; without it the step is skipped.
- A check run that is still running when a newer merge lands is read for the newer commit
  only; the older commit is never deployed alone.
