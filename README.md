# iris

Iris: the desk assistant. Private monorepo.

The design and the decisions live in the vault note `agent-notes/iris/iris-plan.md`;
the build order and every test in `agent-notes/iris/iris-build-and-tests.md`.
This repo holds what is Iris: policy files, the voice edge and API (Rust),
speaker-ID training (Python), deploy files, tests.
Reusable infrastructure lives in the public `homelab-infra` repo instead.

Status: Part A, phase A4 in progress (workspace skeleton and images). The
stub services `irisd`, `iris-api` and `iris-bridge` print a line and exit. The
one exception is the desk voice loop, which runs on the box today as
`services/iris-listen`, `services/iris-tts` and `services/iris-voice-relay` (see
`docs/voice-loop.md`); `irisd` will replace it.

## Layout

Every folder is named for what it holds.

```
policy/      git-policy.yaml, tiers.yaml (B3)
docs/        approval-bridge.md, fleet-reshape.md, tailscale-policy.md,
             feasibility-rust-audio.md, voice-loop.md, hermes-t3code.md, releasing.md, ...
services/    programs that run as services, one folder per program, named after it
  irisd/             the voice edge daemon (stub)
  iris-api/          the phone endpoint and callbacks (stub)
  iris-bridge/       the approval bridge (stub)
  iris-listen/       the voice listener, runs on the box; data/ holds its wake-word files
  iris-tts/          her speech, a resident Kokoro server on the box
  iris-voice-relay/  the voice loop relay (Python); phrases/ holds the clip texts
libs/        shared Rust libraries
  iris-core/         types shared across the workspace (policy tiers, version)
  iris-audio/        audio pipeline traits: wake word, VAD, speech to text and back
  iris-hermes/       types for the Hermes run event stream
  iris-matrix/       Matrix client integration (empty for now)
  iris-gochi/        the Gochi display line protocol
training/    model training that never runs on the box's hot path
  speaker-id/        speaker-ID training (Python)
hermes/      what runs inside Hermes or as its jobs on the box
  plugins/           Hermes plugins (a2a-handoff, sudo-approval-gate)
  config/            Hermes configuration fragments the plugins read
  jobs/              scheduled jobs that run through Hermes (iris-mail)
  skills/            Hermes skills (iris-background, iris-mail, t3-code)
deploy/      how the programs are built, installed and run (see deploy/README.md)
  containers/        compose files and the image build files
  voice/             voice loop units and install scripts; soloist/ is the music speaker
  hermes/            Hermes-side setup on the box (the T3 Code MCP sign-in)
  fleet/             fleet cutover record and failover script
tests/       checks over the repo (see tests/README.md)
  hosts/             hand-run checks against real hosts (Part A)
```

At the root: `release-please-config.json` and `.release-please-manifest.json`
configure releases (see `docs/releasing.md`).

Dependencies run one way. `libs/` depend on nothing in the repo but other
`libs/`. `services/` and `training/` use `libs/` only, and a service never
depends on another service. `deploy/` builds and installs `services/` and
`training/`, and nothing reads `deploy/`. `tests/` and `.github/` may read
anything, and nothing reads them. `hermes/` holds code that runs inside Hermes and
reads nothing else in the repo. `docs/` and `policy/` are read, never depend
on code. `tests/layout-test.sh` enforces the layout above and checks that code
under `services/`, `libs/` and `training/` does not name `deploy/`, `.github/`,
`tests/` or another service, and does not climb with a literal `../..` or
`parents[N]` (N >= 2).

Cargo workspace: the crates under `services/` and `libs/`, listed in
`Cargo.toml`. Container images, the compose file and how CI builds them are in
`deploy/containers/README.md`. Shared code goes in `libs/`; CI runs
`tests/duplicate-code-test.sh` over `libs/` and `services/` and fails on
duplicates.

Read-only mail access for Iris (Gmail, Proton Mail Bridge, newsletter digest, to-do
extraction) lives in `hermes/jobs/iris-mail/`; setup, credentials and tests are in its
[README](hermes/jobs/iris-mail/README.md); the Hermes skill is `hermes/skills/iris-mail/`.
Its tests run in CI's `iris-mail` job.

## Working rules

- Branch from `master`, commit, push the branch, open a PR. Harshit merges.
  Branch names: `feature/<topic>`, `hotfix/<topic>`, `refactor/<topic>`,
  `docs/<topic>`. Iris's own branches follow the same scheme under
  `iris/` (for example `iris/feature-<topic>`).
- Commits under Harshit's name and git config, no `Co-Authored-By`.
- Commit subjects and PR titles follow Conventional Commits (`feat(fleet): ...`,
  `fix: ...`). Versions, tags and the GitHub release notes are produced by
  release-please from them, never edited by hand (the notes also go into `CHANGELOG.md`).
  Merge PRs with Squash and merge, so the PR title becomes the commit subject.
  Details in `docs/releasing.md`.
- No secrets in this repo: tokens, keys, `.env` files, room ids with tokens.
- Pre-commit hooks (`.pre-commit-config.yaml`): whitespace and YAML checks,
  `gitleaks`, `safelint` (Python and Rust safety rules), `ruff` and
  `ruff-format`, `shellcheck`, `yamllint`. CI runs the same hooks. Rust
  `fmt`, `clippy`, `test` and `build` run in CI's `rust` job and locally
  through the `rust:1-slim` container (no toolchain on the host). Run the
  hooks without installing anything:
  `docker run --rm -u "$(id -u):$(id -g)" -v "$PWD":/w -w /w -e HOME=/tmp -e PRE_COMMIT_HOME=/w/.pre-commit-cache python:3.12 bash -c 'pip install -q pre-commit && python -m pre_commit run --all-files'`
  `pre-commit run --all-files` only checks git-tracked files, so `git add` new files
  before running it, or untracked files pass locally and fail in CI.
- Audio fixtures (`tests/fixtures/audio/*.wav`) are not committed.
