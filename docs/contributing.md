# Contributing

## Layout and dependencies

The folder list is in the [README](../README.md#layout). Dependencies run one way. A shared
crate goes in `libs/` and depends on nothing in the repo but other `libs/`; `services/` use
`libs/` only, and a service never depends on another service. `deploy/` installs `services/`,
and nothing reads `deploy/`. `tests/` and `.github/` may read anything, and nothing reads
them. `hermes/` holds code that runs inside Hermes and reads nothing else in the repo. `docs/`
and `policy/` are read, never depend on code. `tests/layout-test.sh` enforces the layout and
checks that code under `services/` and `libs/` does not name `deploy/`, `.github/`, `tests/`
or another service, and does not climb with a literal `../..` or `parents[N]` (N >= 2); a
component's own `tests/` folder may climb, to read a lib's fixtures and the build output. The
one exception is `services/iris-autodeploy`, which runs the installer and so names it.

Cargo workspace: the crates under `services/` and `libs/`, listed in `Cargo.toml`. CI runs
`tests/duplicate-code-test.sh` over `services/` and `libs/` and fails on duplicates.

At the root: `release-please-config.json` and `.release-please-manifest.json` configure
releases (see [releasing.md](releasing.md)).

The rules the code relies on without a type or a test saying so, how strongly each is known
(enumerated, argued, bounded or refuted) and the checks that hold them are catalogued in
[invariants.md](invariants.md).

## Where the extras live

Read-only mail access for Iris (Gmail, Proton Mail Bridge, newsletter digest, to-do
extraction) lives in `hermes/jobs/iris-mail/`; setup, credentials and tests are in its
[README](../hermes/jobs/iris-mail/README.md); the Hermes skill is `hermes/skills/iris-mail/`.
Its tests run in CI's `iris-mail` job.

Gmail and Calendar access through Google's hosted MCP servers, which Google requires of AI
agents from 2027-02-01, is the Rust command `iris-google` (read mail, events and tasks, create
events and tasks) over the `libs/iris-google` library; setup, commands and limits are in its
[README](../services/iris-google/README.md). Hermes calls it through the skill
`hermes/skills/iris-google/`. It does not change the mail job.

The T3 project digest (a background refresh of every T3 Code project's state, so "where are we
on <project>" is answered from one file) lives in `hermes/jobs/t3-digest/`; setup and limits
are in its [README](../hermes/jobs/t3-digest/README.md); the Hermes skill is
`hermes/skills/t3-status/`. Its test is found by name and runs in CI's `python` job.

## Working rules

- Branch from `master`, commit, push the branch, open a PR. The owner merges.
  Branch names: `feature/<topic>`, `hotfix/<topic>`, `refactor/<topic>`,
  `docs/<topic>`. Iris's own branches follow the same scheme under
  `iris/` (for example `iris/feature-<topic>`).
- Commits under the owner's name and git config, no `Co-Authored-By`.
- Commit subjects and PR titles follow Conventional Commits (`feat(fleet): ...`,
  `fix: ...`). Versions, tags and the GitHub release notes are produced by
  release-please from them, never edited by hand (the notes also go into `CHANGELOG.md`).
  Merge PRs with Squash and merge, so the PR title becomes the commit subject.
  Details in [releasing.md](releasing.md).
- No secrets in this repo: tokens, keys, `.env` files, room ids with tokens.
- Pre-commit hooks (`.pre-commit-config.yaml`): whitespace and YAML checks,
  `gitleaks`, `safelint` (Python and Rust safety rules), `ruff` and
  `ruff-format`, `shellcheck`, `yamllint`. CI runs the same hooks. Rust
  `fmt`, `clippy`, `test` and `build` run in CI's `rust` job and, for development,
  through the `rust:1-slim` container, so nothing is installed on the host for them.
  `deploy/voice/install.sh all` is the exception: its `listen`, `corpus`, `tts`, `google`, `autodeploy` and `hermes-plugins` components call `cargo build --release` themselves
  (`hermes-plugins` for the `iris-matrix-send` command, `google` for `iris-google`), so
  installing the voice loop or the Hermes plugins on the box needs a Rust toolchain there. Run the
  hooks without installing anything:
  `docker run --rm -u "$(id -u):$(id -g)" -v "$PWD":/w -w /w -e HOME=/tmp -e PRE_COMMIT_HOME=/w/.pre-commit-cache python:3.12 bash -c 'pip install -q pre-commit && python -m pre_commit run --all-files'`
  `pre-commit run --all-files` only checks git-tracked files, so `git add` new files
  before running it, or untracked files pass locally and fail in CI.
- Audio fixtures (`tests/fixtures/audio/*.wav`) are not committed.
- How to run the checks: [tests/README.md](../tests/README.md).
