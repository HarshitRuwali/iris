# tests/

Checks over the repository itself. CI runs the scripts below; each one
`cd`s to the repo root, so run them from anywhere:

    bash tests/docs-consistency-test.sh
    bash tests/layout-test.sh
    bash tests/duplicate-code-test.sh
    bash tests/hermes-autoupdate-test.sh
    bash tests/soloist-update-test.sh
    bash tests/hermes-t3-login-test.sh
    bash tests/deploy-check-test.sh

## docs-consistency-test.sh

Docs must not drift from the repo. It checks every tracked `README.md` and every
file under `docs/`:

- Every backticked repo-relative path that starts with a tracked top-level
  directory must exist.
- Every relative Markdown link must resolve to an existing file.
- Every `.sh` named in a doc under `tests/` or `deploy/` must be executable.

It also compares the voice loop doc, the install plan, the units and the sources
of `services/iris-listen` and `services/iris-voice-relay`, and the
`hermes-autoupdate` README, units and script. Every folder under `services/`
must be deployed as a systemd unit.

Prints `MISSING ...`, `BROKEN link ...` or a sentence naming the drift, and exits
non-zero if any is found.

## layout-test.sh

Keeps the folder layout and the dependency direction described in the README.
Needs Python 3.11 or later (standard library only). It checks that the README
Layout block lists every top-level folder and every folder under `services/`
and `libs/`, that the Cargo workspace members are exactly the crates
under `services/` and `libs/`, that path dependencies point only into `libs/`,
and that code under `services/` and `libs/` does not reach into
`deploy/`, `.github/` or the repo root, and that `deploy/` files do not read
`tests/` or `.github/`. Prints `FAIL <check>: <message>` for each problem and
`layout ok` when there is none.

## duplicate-code-test.sh

Shared-code rule: fails when `jscpd` finds duplicated Rust code under
`services/` (thresholds in `.jscpd.json`). It re-runs itself in
`node:lts-slim` when `npx` is not installed.

## soloist-update-test.sh

Runs `deploy/voice/soloist/soloist-update.sh` against stub commands (a fake CDN
tarball, a fake `soloist` that answers `--version` and `ctl now`, a fake
`systemctl` that records its calls) in a temporary home. It checks that a new
build is installed, that the service is restarted only when no track is playing,
that a deferred restart is done by a later run once playback has stopped, and
that `--dry-run` installs and restarts nothing. Prints `FAIL <check>` per
problem and `soloist-update ok` when there is none.

## hermes-t3-login-test.sh

Runs `deploy/hermes/t3-mcp-login.sh` against stubs (a fake `t3` that mints and
revokes pairing tokens, a fake `hermes` whose `mcp login` prints an authorize
URL and waits on a loopback port, a fake T3 server answering the decision
route) in a temporary home. It checks that the approval carries the pairing
credential and the access level, that the callback reaches the login, that a
refused approval fails, revokes the token and stops the login, that nothing
secret is printed, and that `--dry-run` calls nothing. Prints `FAIL <check>`
per problem and `hermes-t3-login ok` when there is none.

## deploy-check-test.sh

Runs `deploy/voice/deploy-check.py` (cases in `tests/deploy_check_test.py`, standard
library only) against fakes in a temporary directory: stub `systemctl`, `journalctl`,
`ffmpeg`, `iris-listen` (it speaks the `--transcribe` protocol) and `iris-matrix-send`, a
fake `iris-tts` socket, a fake `/proc` and a fake relay that consumes spooled test sessions
and writes journal lines. It checks the parsing and decision functions, a full passing run, each
kind of failure (inactive or missing unit, no hotwords, missing model dir, wrong or empty
transcript, `iris-tts` or ffmpeg failing, a relay that never answers or that acts on a test
session), that `--quiet` posts nothing, that a failed post fails the run, that `--units`
narrows the list, that `--dry-run` changes nothing and that no file is left in the spool.
Prints the unittest result and exits non-zero on a failure. Nothing real is started,
spoken, spooled or posted.

## hosts/

Hand-run checks against real hosts, not part of CI. See `tests/hosts/README.md`.
