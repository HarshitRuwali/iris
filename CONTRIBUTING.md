# Contributing

Thanks for looking at Iris. It is a personal home project, so changes are reviewed when
time allows and the design stays small on purpose. Open an issue before starting anything
large, so you do not spend a day on a change that will not fit.

By contributing you agree that your work is licensed under the Apache License 2.0, the
licence of this repository (see [LICENSE](LICENSE)).

Report a security problem privately, not as an issue: see [SECURITY.md](SECURITY.md).
Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Build and test

The pages below own the steps; this file only points at them.

- What the repo holds and how it is laid out: [README.md](README.md).
- The folder layout, the dependency rules between folders and where the extras live:
  [docs/contributing.md](docs/contributing.md).
- Building, running and testing the voice loop (Rust and Python), including the relay's
  tests: [docs/voice/development.md](docs/voice/development.md).
- The test runner, its naming rules and the repo-level checks: [tests/README.md](tests/README.md).
  CI runs `tests/run-tests.sh shell` and `tests/run-tests.sh python`, plus `cargo fmt`,
  `cargo clippy` and the Rust tests (`cargo nextest run --workspace`, which runs the test
  binaries side by side, and `cargo test --workspace --doc`; see `.github/workflows/ci.yml`), on
  GitHub-hosted runners, for pull requests from forks too
  ([docs/contributing.md](docs/contributing.md), "CI").
- Pre-commit hooks (formatting, `ruff`, `shellcheck`, `gitleaks` and others): the
  "Working rules" section of the README says how to run them without installing anything on
  your machine. `pre-commit` only checks files git tracks, so `git add` new files first.
- Releases and versions: [docs/releasing.md](docs/releasing.md).
- Preparing the repository for public review: [docs/publishing.md](docs/publishing.md).

A change is ready when the checks above pass, the docs that name what you changed are
updated (`tests/docs-consistency-test.sh` fails on a stale path, link or flag), and a test
covers new behaviour.

## Commits and pull requests

- Branch from `master`; never push to it. Branch names follow the "Working rules" section of
  the README.
- Commit subjects and the pull request title are Conventional Commits (`feat(relay): ...`,
  `fix: ...`, `docs: ...`). Versions, tags and release notes are produced from them, so
  never edit a version or `.release-please-manifest.json` by hand. The `pr-title` workflow
  rejects a title that is not conventional; check one locally with
  `tests/conventional-commits.sh`.
- A pull request describes what it changes, how it was tested and what it does not cover.
  The template asks for exactly that.
- A pull request that adds a workspace crate registers it for versioning in the same pull
  request: see [docs/releasing.md](docs/releasing.md).

## Site values never go in the repo

Nothing tracked may name a particular person's machines, accounts, rooms, organisation,
place or playlists. Such a value is a setting on the machine that runs Iris, see
[docs/site-settings.md](docs/site-settings.md). In docs, tests and examples use the
placeholders listed there (`100.64.0.x`, `*.example.ts.net`, `deskbox`, `devbox`,
`gpubox`, `example.org`, "the owner").

`tests/site-details-test.py` fails when a site value shows up in a tracked file. Never
commit a credential, token, key or `.env` file; the `gitleaks` hook and CI job look for
them.
