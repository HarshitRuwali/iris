# tests/

Checks over the repository itself. CI runs the three scripts below; each one
`cd`s to the repo root, so run them from anywhere:

    bash tests/docs-consistency-test.sh
    bash tests/layout-test.sh
    bash tests/duplicate-code-test.sh

## docs-consistency-test.sh

Docs must not drift from the repo. It checks every tracked `README.md` and every
file under `docs/`:

- Every backticked repo-relative path that starts with a tracked top-level
  directory must exist.
- Every relative Markdown link must resolve to an existing file.
- Every `.sh` named in a doc under `tests/` or `deploy/` must be executable.

It also compares the voice loop doc, the install plan, the units and the sources
of `services/iris-listen` and `services/iris-voice-relay`, and the container
files under `deploy/containers/` (an image, a compose service and a CI matrix
entry for each program that is built into an image, every compose and `irisd`
variable documented, ports bound to loopback). Every folder under `services/`
must be deployed as an image or a systemd unit.

Prints `MISSING ...`, `BROKEN link ...` or a sentence naming the drift, and exits
non-zero if any is found.

## layout-test.sh

Keeps the folder layout and the dependency direction described in the README.
Needs Python 3.11 or later (standard library only). It checks that the README
Layout block lists every top-level folder and every folder under `services/`,
`libs/` and `training/`, that the Cargo workspace members are exactly the crates
under `services/` and `libs/`, that path dependencies point only into `libs/`,
and that code under `services/`, `libs/` and `training/` does not reach into
`deploy/`, `.github/` or the repo root, and that `deploy/` files do not read
`tests/` or `.github/`. Prints `FAIL <check>: <message>` for each problem and
`layout ok` when there is none.

## duplicate-code-test.sh

Shared-code rule: fails when `jscpd` finds duplicated Rust code across `libs/`
and `services/` (thresholds in `.jscpd.json`). It re-runs itself in
`node:lts-slim` when `npx` is not installed.

## hosts/

Hand-run checks against real hosts, not part of CI. See `tests/hosts/README.md`.
