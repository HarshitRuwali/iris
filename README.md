# iris

Iris: the desk assistant. Private monorepo.

The design and the decisions live in the vault note `agent-notes/iris/iris-plan.md`;
the build order and every test in `agent-notes/iris/iris-build-and-tests.md`.
This repo holds what is Iris: policy files, the voice edge and API (Rust),
speaker-ID training (Python), Hermes skills and persona, deploy files, tests.
Reusable infrastructure lives in the public `homelab-infra` repo instead.

Status: Part A, phase A0 (groundwork). No product code yet.

## Layout

```
policy/      git-policy.yaml, tiers.yaml (B3)
docs/        approval-bridge.md, fleet-reshape.md, tailscale-policy.md, ...
hermes/      SOUL.md, config templates, cron definitions (never secrets)
deploy/      compose.yaml, Containerfiles, systemd units (A4)
tests/       foundation/ (Part A checks), fixtures/, later b1..b7/ and e2e/
```

Cargo workspace, `bins/` and `crates/` arrive in A4.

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
- Audio fixtures (`tests/fixtures/audio/*.wav`) are not committed.
