# Contributing

## Layout and dependencies

The folder list is in the [README](../README.md#layout). Dependencies run one way. A shared
crate goes in `libs/` and depends on nothing in the repo but other `libs/`; `services/` use
`libs/` only, and a service never depends on another service. `deploy/` installs `services/`,
and nothing reads `deploy/`. `tests/` and `.github/` may read anything, and nothing reads
them. `hermes/` holds code that runs inside Hermes and reads nothing else in the repo. `apps/` reach
the relay over HTTP only and read nothing else in the repo. `docs/`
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

## CI runner

Every workflow job (`.github/workflows/`) runs on a self-hosted runner VM, not on GitHub-hosted
runners.

- **Labels:** `runs-on: [self-hosted, linux, x64, iris-ci]` on every job. The VM is
  long-lived (not ephemeral), runs one job at a time and needs Docker (the duplicate-code check
  runs in a `node:lts-slim` container), `curl` and a C/C++ toolchain. The runner user is in the
  `docker` group.
- **Fork pull requests:** every job has the job-level condition
  `github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository`,
  so a pull request from a fork starts no job on the runner (the checks stay absent). A
  maintainer reviews the change and pushes the branch into this repository; the pull request
  from that branch is then checked. The workflows never use `pull_request_target`. Before the
  repository goes public, also set "Require approval for all external contributors"
  ([Publishing](publishing.md)). `tests/workflow-safety-test.sh` fails on a job without the
  guard or with another runner label.
- **Job order:** one runner runs one job at a time, so the cheap jobs go first: `changed paths`
  (decides what to skip), `repo checks` (gitleaks, the shell tests and the duplicate-code check
  as steps of one job), `pre-commit hooks`, `python`, `iris-claude-runs tests` (the tests that need
  PyYAML, from hash-pinned requirements), then `rust`. Each job runs even when an
  earlier one failed, so a run reports every failure. On a pull request the `rust` job is
  skipped when no Rust-relevant file changed and the `python` job when only `Cargo.lock`
  changed (`.github/scripts/changed-paths.sh` lists the paths); a push to `master` always runs
  everything. A new push to a pull request cancels its run in progress; a push to `master` is
  never cancelled.
- **Caches** live under `/srv/ci-cache` on the VM, owned by the runner user, and survive between
  jobs. A pull request and a push to `master` never share a tree: `.github/scripts/cache-env.sh`
  puts a `pull_request` run under `pr/` and everything else under `main/`, and a `main/` job
  never reads `pr/`.

  | Path | Holds |
  |---|---|
  | `cargo/<scope>` | `CARGO_HOME` (registry, git checkouts, `cargo` and `rustup`), with the toolchain in `cargo/<scope>/rustup` |
  | `target/<scope>/<runner>/rust` | `CARGO_TARGET_DIR` of the `rust` job (incremental builds), one per runner |
  | `uv/<scope>/cache`, `uv/<scope>/python` | the `uv` cache and the Python builds `uv` installs |
  | `pre-commit/<scope>` | `PRE_COMMIT_HOME` (hook environments) |
  | `sherpa/<scope>/v<version>` | the prebuilt sherpa-onnx static library, once per version (`SHERPA_ONNX_LIB_DIR`) |

  `<scope>` is `pr` or `main`; `<runner>` is the runner's name. Runners on one VM share every
  cache except the target directory: two jobs building different branches into one target
  directory could swap a test binary between one job's build and its run. A target directory
  over 6 GB (`CI_TARGET_MAX_GB`) is cleared before the build, so the disk cannot fill up.
- **Clearing a cache:** on the VM, as the runner user, remove the directory, for example
  `rm -rf /srv/ci-cache/target/pr` for a pull request build that misbehaves, or
  `rm -rf /srv/ci-cache/*/pr` for all pull request caches. The next job recreates what it
  needs and runs cold. Nothing else keeps state between jobs.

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
  `fmt`, `clippy` and `test` run in CI's `rust` job (see "CI runner" above) and, for development,
  through the `rust:1-slim` container, so nothing is installed on the host for them.
  `deploy/voice/install.sh all` is the exception: its `listen`, `corpus`, `tts`, `google`, `probe`, `autodeploy` and `hermes-plugins` components call `cargo build --release` themselves
  (`hermes-plugins` for the `iris-matrix-send` command, `google` for `iris-google`, `probe` for `iris-probe`), so
  installing the voice loop or the Hermes plugins on the box needs a Rust toolchain there. Run the
  hooks without installing anything:
  `docker run --rm -u "$(id -u):$(id -g)" -v "$PWD":/w -w /w -e HOME=/tmp -e PRE_COMMIT_HOME=/w/.pre-commit-cache python:3.12 bash -c 'pip install -q pre-commit && python -m pre_commit run --all-files'`
  `pre-commit run --all-files` only checks git-tracked files, so `git add` new files
  before running it, or untracked files pass locally and fail in CI.
- Audio fixtures (`tests/fixtures/audio/*.wav`) are not committed.
- How to run the checks: [tests/README.md](../tests/README.md).
