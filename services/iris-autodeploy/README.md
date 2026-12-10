# iris-autodeploy

Deploys Iris on the machine that runs it when a pull request merges to `master` and CI is green. A systemd
timer runs `iris-autodeploy tick` every 5 minutes; a tick fetches `origin/master`, waits for the
commit's check runs, waits for the voice loop to be idle, runs `deploy/voice/install.sh --restart all`, verifies
with `iris-deploy-check`, and posts one Matrix message. When the installer or the deploy check
fails it installs the previous commit again and says so.

The gates, what is restarted and when, rollback, pause and why the deploy is pull-based are in
[docs/voice/autodeploy.md](../../docs/voice/autodeploy.md). Setup is the `autodeploy` install
component (`deploy/voice/install.sh autodeploy`, which prints the next steps).

```
iris-autodeploy tick [--dry-run]    one pass; --dry-run decides and posts, writes and installs nothing
iris-autodeploy status              deployed commit, origin/master, CI, last result, remembered failure
iris-autodeploy pause | resume      a flag file; a paused tick deploys nothing
```

## Settings

Read from the environment; the unit loads `~/.config/iris/env`.

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_DEPLOY_CHECKOUT` | none, required | The deploy checkout: a clean worktree on `master`, made with `git worktree add <path> master`. |
| `IRIS_AUTODEPLOY_MATRIX_TARGET` | `matrix` | Where the posts go (`matrix` is the gateway's home room, or `matrix:<room>`). |
| `IRIS_AUTODEPLOY_SMOKE_SUITE` | `<checkout>/tools/iris-probe/smoke.toml` | The suite `iris-probe run --suite` runs after a deploy; with no `iris-probe` or no such file the smoke step is skipped. |
| `SPOOL_DIR` | `<data dir>/voice-spool` | The voice spool, where `.pending` and `.speaking` mean the loop is busy (the same variable the listener's unit sets). |
| `IRIS_DATA_DIR`, `HERMES_HOME`, `XDG_RUNTIME_DIR` | the usual | As for every Iris program (`libs/iris-core` `paths`). |

## Files

| File | Holds |
|---|---|
| `<data dir>/autodeploy/state.json` | What the installer does not record: the commit whose deploy failed, the commit whose CI failure was posted, the last problem posted, the last result, a gateway restart still owed, the time of the last `iris-listen` restart. |
| `<data dir>/autodeploy/paused` | The pause flag. |
| `<data dir>/autodeploy/rollback-tree/` | The deployer's own worktree, detached at the commit to roll back to. |
| `<data dir>/deployed.json` | The installer's record; read, never written. |
| `$XDG_RUNTIME_DIR/iris-autodeploy.lock` | The lock that keeps ticks from overlapping. |

## Tests

`cargo test -p iris-autodeploy`. The decision logic is pure functions; git, `gh`, the installer,
systemctl and Matrix sit behind the `Host` trait, which the tests replace with a fake. Fixtures in the
`fixtures` folder of its tests are the check-runs API replies, the installer's record, and the installer's
output (a `--dry-run` captured from a real run, and the lines a real run prints).
