# iris

Iris: the desk assistant. Private monorepo.

The design and the decisions live in the vault note `agent-notes/iris/iris-plan.md`;
the build order and every test in `agent-notes/iris/iris-build-and-tests.md`.
This repo holds what is Iris: the voice loop (Rust and Python), the Hermes plugins,
skills and jobs, policy files, deploy files, tests.
Reusable infrastructure lives in the public `homelab-infra` repo instead.

Status: the desk voice loop runs on the box as `services/iris-listen`,
`services/iris-tts` and `services/iris-voice-relay` (see `docs/voice-loop.md`).

## Layout

Every folder is named for what it holds.

```
policy/      git-policy.yaml, tiers.yaml (data; no program reads them yet)
docs/        approval-bridge.md, fleet-reshape.md, tailscale-policy.md,
             feasibility-rust-audio.md, voice-loop.md, hermes-t3code.md, releasing.md, ...
services/    programs that run as services, one folder per program, named after it
  iris-listen/       the voice listener, runs on the box; data/ holds its wake-word files
  iris-tts/          her speech, a resident Kokoro server on the box
  iris-lamp/         the desk RGB floor lamp over Bluetooth LE: the iris-lamp command and daemon (Python)
  iris-voice-relay/  the voice loop relay (Python); phrases/ holds the clip texts
hermes/      what runs inside Hermes or as its jobs on the box
  plugins/           Hermes plugins (a2a-handoff, sudo-approval-gate)
  config/            Hermes configuration fragments the plugins read
  jobs/              scheduled jobs that run through Hermes (iris-mail, t3-digest)
  skills/            Hermes skills (iris-background, iris-lamp, iris-mail, t3-code, t3-status)
deploy/      how the programs are installed and run (see deploy/README.md)
  voice/             voice loop units and install scripts; soloist/ is the music speaker
  hermes/            Hermes-side setup on the box (the T3 Code MCP sign-in)
  fleet/             Matrix failover script and the nightly Hermes update
tools/       offline developer tools; reading/ cuts reading takes into labelled clips, asr-finetune/ trains the speech model on them
tools/       offline developer tools; voice-eval replays a recorded take and scores it
tests/       checks over the repo (see tests/README.md)
  hosts/             hand-run checks against real hosts (Part A)
```

At the root: `release-please-config.json` and `.release-please-manifest.json`
configure releases (see `docs/releasing.md`).

Dependencies run one way. A shared crate would go in `libs/` (none today) and
depend on nothing in the repo but other `libs/`; `services/` use `libs/` only,
and a service never depends on another service. `deploy/` installs `services/`,
and nothing reads `deploy/`. `tests/` and `.github/` may read
anything, and nothing reads them. `hermes/` holds code that runs inside Hermes and
reads nothing else in the repo. `docs/` and `policy/` are read, never depend
on code. `tests/layout-test.sh` enforces the layout above and checks that code
under `services/` and `libs/` does not name `deploy/`, `.github/`,
`tests/` or another service, and does not climb with a literal `../..` or
`parents[N]` (N >= 2).

Cargo workspace: the crates under `services/` (and `libs/`, if one is added),
listed in `Cargo.toml`. CI runs `tests/duplicate-code-test.sh` over `services/`
and fails on duplicates.

Read-only mail access for Iris (Gmail, Proton Mail Bridge, newsletter digest, to-do
extraction) lives in `hermes/jobs/iris-mail/`; setup, credentials and tests are in its
[README](hermes/jobs/iris-mail/README.md); the Hermes skill is `hermes/skills/iris-mail/`.
Its tests run in CI's `iris-mail` job.

The T3 project digest (a background refresh of every T3 Code project's state, so "where are we
on <project>" is answered from one file) lives in `hermes/jobs/t3-digest/`; setup and limits
are in its [README](hermes/jobs/t3-digest/README.md); the Hermes skill is
`hermes/skills/t3-status/`. Its test runs in CI's `python` job.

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
