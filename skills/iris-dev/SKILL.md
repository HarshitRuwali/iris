---
name: iris-dev
description: Changes Iris's code the way this repository expects, from where a file goes to which checks to run, what has to change with it and how a merge reaches the box. Use when asked to add, fix, change or refactor anything in the relay, listener, TTS, a service, lib, crate, Hermes plugin, job or skill, the installer or CI, or to "make a PR", "run the tests", "why is CI red", release or autodeploy. Not for setting Iris up on a machine (iris-setup) or finding why the voice loop misbehaves (iris-voice-debug).
---
# Change Iris's code

For work on the code in this repository. The order: place the change, make it with everything
that names it, run the checks for what was touched, then title the PR, because a merge to
`master` is deployed on its own. Details live in the docs named here; read the one for the
step in hand.

## 1. Place it

`README.md` ("Layout") says what each folder holds, `docs/contributing.md` the dependency
rules. Dependencies run one way, and `tests/layout-test.sh` enforces it:

- `libs/` depends only on `libs/`. `services/` use `libs/` only and never name another service.
- `deploy/` installs `services/`; no program reads `deploy/` (the exception is
  `services/iris-autodeploy`, which runs the installer).
- `hermes/` runs inside Hermes and reads nothing else in the repo. `apps/` reach the relay
  over HTTP only. Nothing reads `tests/` or `.github/`.
- `skills/` is for agents setting Iris up or working on this repo; what Iris herself loads is
  `hermes/skills/`.

## 2. Keep the invariants

Read `docs/invariants.md` before changing parsing, spool or control files, or intents. Easy
to break without noticing:

- A `heard` or `armed` session never starts a Hermes request (it may be the TV).
- Nothing that waits on the network or a child process runs under `Relay.lock`
  (`docs/voice/development.md`, "The relay lock").
- The listener never unmutes the microphone (`tests/mic-unmute-test.sh`).
- The command grammar exists twice, `services/iris-voice-relay/iris_intents.py` and
  `libs/iris-intents`; change both, the parity test compares them.
- `services/iris-relay` is a Rust shadow of the Python relay with parity tests, so a routing
  change in Python can fail `cargo test`.
- A test uses its own temporary directory and no fixed port (tests run in parallel). A new
  relay test calls `guard_speaker()` first, or it can reach the real speaker and room.
- No value of one person's machines, accounts or place in a tracked file: placeholders and
  `docs/site-settings.md`.

## 3. Change what names it in the same commit

| Changed | Also change |
|---|---|
| Relay behaviour (spoken, posted, journal lines, control files) | a scenario in `libs/iris-scenarios/scenarios/` (`docs/voice/development.md`, "The relay scenarios") |
| `aliases.json` or the command table | scenario transcripts hold a hash of the fast tier prompt: re-record the failing ones and read that only the hash moved |
| An environment variable | its page under `docs/voice/config/`, the header of the listener's `main.rs` or the relay's docstring, and the scenario sandbox if the relay reads it |
| A value of one site | `docs/site-settings.md`, `deploy/voice/iris.env.example` |
| A command or flag | `--help`, the pages, the setup skills, the component's `next_steps` |
| A unit or installed file | `deploy/voice/components/` (format in its README), the setup skill for that part |
| A listener unit setting | `deploy/voice/smoke-test.sh`, which repeats the settings it needs |
| Lamp words or names | `tests/lamp-vocab-test.sh` says which places disagree |

Never `record` a scenario only to make it green: read the diff, it is the behaviour change.

## 4. Adding a service or crate

1. `services/<name>/` or `libs/<name>/` with its own `README.md`.
2. Rust: add it to `members` in `Cargo.toml`, set `version.workspace = true`, and add
   `@.name.value=='<package name>'` to the `Cargo.lock` jsonpath in
   `release-please-config.json` (the package name, which can differ from the folder).
3. A service must be deployed: a unit under `deploy/`, or a component drop-in that installs
   the command. `tests/docs-consistency-test.sh` fails otherwise.

`tests/release-config-test.sh` names a missing registration. Never edit a version or
`.release-please-manifest.json` by hand.

## 5. Run the checks

`tests/README.md` owns the runner and naming rules (a new test is picked up by its name).

| Touched | Run |
|---|---|
| Anything | `tests/run-tests.sh shell` and `tests/run-tests.sh python` |
| Rust, or what the scenarios cover | `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets --locked -- -D warnings`, `cargo test --workspace --locked`, in a container (`docs/contributing.md`, "Working rules") |
| Either intent matcher | build first, then `python3 -I services/iris-voice-relay/tests/test_intents_parity.py` (it skips with no binary) |
| `services/iris-claude-runs`, or relay code it is driven by | the tests `tests/not-in-ci.txt` marks for the `claude-runs` job (they need PyYAML; `.github/workflows/ci.yml` has the steps) |
| `tools/asr-decode/` | the `uv run --with numpy` line in `tests/README.md`; the plain run skips |

Then the pre-commit hooks in the container command from `docs/contributing.md`. They check
only files git tracks, so `git add` new files first. The runner does not cover what
`tests/not-in-ci.txt` lists; say which of those you did not run.

## 6. Commit, PR, and what a merge does

- Branch from `master`, never push to it, the owner merges. Branch names and rules:
  `docs/contributing.md`, "Working rules".
- The PR title is a Conventional Commit and becomes the squash subject and release note. Check
  it with `tests/conventional-commits.sh --title "fix(relay): ..."`. `test`, `build`, `ci`,
  `chore` and `style` release nothing on their own.
- Fill `.github/pull_request_template.md`. release-please reads the body too: a paragraph
  starting `type(scope): `, or a `BREAKING CHANGE:` or `Release-As:` footer, takes effect
  (`docs/releasing.md`).
- A pull request from a fork runs no CI.
- After the merge, `iris-autodeploy` on the box installs the commit once every CI job is green
  and the voice loop is idle, then checks it and rolls back if it fails, without waiting for a
  release (`docs/voice/autodeploy.md`). So merging is deploying.

## Needs the owner's explicit yes

Merging; `deploy/voice/install.sh` without `--dry-run`, `--check`, `--list` or `--build-only`;
restarting or enabling units; `iris-autodeploy pause`, `resume` or a real `tick`; anything that
posts to Matrix or calls a live model or Hermes.
