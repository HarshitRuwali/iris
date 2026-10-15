# iris

Iris: the desk assistant. Private monorepo.

The design and the decisions live in the vault note `agent-notes/iris/iris-plan.md`;
the build order and every test in `agent-notes/iris/iris-build-and-tests.md`.
This repo holds what is Iris: policy files, the voice edge and API (Rust),
speaker-ID training (Python), Hermes skills and persona, deploy files, tests.
Reusable infrastructure lives in the public `homelab-infra` repo instead.

Status: Part A, phase A4 in progress (workspace skeleton and images). The
binaries under `bins/` are still stubs. The one exception is the desk voice loop,
which runs on the box today as `crates/iris-listen`, `crates/iris-tts` and
`python/voice-relay` (see `docs/voice-loop.md`); `irisd` will replace it.

## Layout

```
policy/      git-policy.yaml, tiers.yaml (B3)
docs/        approval-bridge.md, fleet-reshape.md, tailscale-policy.md,
             feasibility-rust-audio.md, voice-loop.md, ...
hermes/      SOUL.md, config templates, cron definitions (never secrets)
bins/        irisd, iris-api, iris-bridge (stubs)
crates/      iris-core, iris-audio, iris-hermes, iris-matrix, iris-gochi,
             iris-listen (the voice listener, runs on the box),
             iris-tts (her speech, a resident Kokoro server on the box)
python/      speaker-id/ (training), hermes-skills/, voice-relay/ (voice loop relay)
deploy/      compose.yaml, images/<name>/Containerfile, fleet/ (see deploy/README.md),
             voice/ (voice loop units and install scripts, see docs/voice-loop.md)
tests/       foundation/ (Part A checks), fixtures/, later b1..b7/ and e2e/
```

Cargo workspace: `bins/` and `crates/`. Container images, the compose file and
how CI builds them are in `deploy/README.md`. Shared code belongs in a crate; CI
runs `tests/duplicate-code-test.sh` over `bins/` and `crates/` and fails on
duplicates.

## Working rules

- Branch from `master`, commit, push the branch, open a PR. Harshit merges.
  Branch names: `feature/<topic>`, `hotfix/<topic>`, `refactor/<topic>`,
  `docs/<topic>`. Iris's own branches follow the same scheme under
  `iris/` (for example `iris/feature-<topic>`).
- Commits under Harshit's name and git config, no `Co-Authored-By`.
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
