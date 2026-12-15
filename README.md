# iris

Iris is a voice assistant for a desk: a microphone and a speaker on a small Linux machine
("the box"), a wake word, local commands that answer at once (music, volume, timers, a
lamp), and a [Hermes](https://github.com/NousResearch/hermes-agent) agent behind her for
everything else, with a Matrix room as the written record.

This repo holds what is Iris: the voice loop (Rust and Python), the Hermes plugins,
skills and jobs, policy files, deploy files, tests. Speech recognition, the wake word and
text to speech run on the box; nothing in the repo names a particular owner's machines,
accounts or places: those are settings (see [Site settings](docs/site-settings.md)).

## What she does

Say "Hey Iris" and then what you want. Commands the box knows are done at once, without a
model: "play some music", "pause the music", "set volume to 40", "set a timer for 5
minutes", "lamp on", "what time is it". Everything else goes to the Hermes agent, which
answers in a sentence or two out loud and writes the session into a Matrix room. Speech is
recognised in English.

## What you need

- A Linux machine with systemd user services and PipeWire, with a microphone and a speaker
  (a USB speakerphone works well). It stays on. x86_64 is what runs today; the speech library
  also has aarch64 builds, which are untested here.
- About 1 GB of disk for the speech models, and a Rust toolchain to build the listener and
  the speech server (the setup installs one for your user if it is missing).
- [Hermes Agent](https://github.com/NousResearch/hermes-agent) with a model provider and
  its key. The setup installs Hermes when it is not there.
- A Matrix account for Iris and one for you. The voice loop does not start without its
  Matrix room.

## Setting it up

Clone the repo on that machine and ask a coding agent (Claude Code, Codex, Hermes or
another) to set the project up. It follows the setup skills under `skills/`:
[skills/iris-setup/SKILL.md](skills/iris-setup/SKILL.md) is the entry, with one skill per
part beside it and the ground rules in [skills/iris-setup/RULES.md](skills/iris-setup/RULES.md).
`AGENTS.md` points agents there, and `.claude/skills` is a link to `skills/`.

What the agent asks of you, once, at the start: the model provider and its key, the Matrix
homeserver with Iris's account and your own id, your nearest city for the weather, which
microphone and speaker when the machine has several, and which of the optional parts you
want. It shows you every command that needs root before it runs one. The rest it does
itself: the machine check, Hermes, the Matrix room, the settings, the speech models, the
build and install, and the final check. The last step is yours: say "Hey Iris, what time
is it?".

The parts, each with its own skill:

| Part | Skill | What you get |
|---|---|---|
| The machine | `iris-setup-machine` | The checks and packages the rest needs, the microphone and the speaker picked |
| Hermes | `iris-setup-hermes` | The agent behind Iris, with her skills and plugins |
| Matrix | `iris-setup-matrix` | Iris's account and the voice notes room |
| Settings | `iris-setup-site` | `~/.config/iris/env`: the devices, your place, the fast tier |
| The voice loop | `iris-setup-voice` | The speech models, the listener, the speech server and the relay, started and checked |
| Music | `iris-setup-music` | "Play ...", "pause", "next" on a Spotify speaker named Iris |
| Lamp | `iris-setup-lamp` | "Lamp on", looks and modes on one kind of Bluetooth lamp |
| Presence | `iris-setup-presence` | Home or away from your phone; the lamp comes on at sunset, or when you arrive after dark |
| Notifications | `iris-setup-notifications` | Notices nobody asked for, and a weekday morning brief |
| Memory | `iris-setup-memory` | Facts and summaries kept across sessions |
| Voiceprint | `iris-setup-voiceprint` | Wakes that are not your voice are dropped in a noisy room |
| Dashboard | `iris-setup-dashboard` | A status page on your own devices |
| Phone | `iris-setup-phone` | Push to talk from a phone or watch |
| Learning | `iris-setup-learning` | A weekly job that learns misheard commands |
| Mail | `iris-setup-mail` | A newsletter digest and to-dos from Gmail, read-only |
| Google | `iris-setup-google` | Gmail and Calendar through Google's hosted MCP servers |
| T3 Code | `iris-setup-t3` | Coding work sent to T3 Code |
| Updates | `iris-setup-updates` | A nightly Hermes update with checks |

The first five are the core, in that order; the others are optional and can be added later
by running their skill. By hand, the same steps are in
[docs/voice/install.md](docs/voice/install.md). Your own values (devices, place, accounts)
live under `~/.config/iris/`, never in the checkout:
[docs/site-settings.md](docs/site-settings.md) lists them.

## What does not work yet

The setup skills say these where they apply. None is something the setup can fix:

- There is no mode without Matrix: the relay needs Hermes and a Matrix voice notes room.
- The voiceprint needs a cohort mean file that no script in the repo produces, and there
  is no enrolment command.
- The meeting heads-up calls a mail command that does not exist yet.
- Nothing logs voice exchanges into `iris-memory` yet.
- The nightly update is built for a two-machine setup; a single machine fails some of its
  checks.
- No skill has been run end to end on a fresh machine yet: the skills were checked against
  the code and with dry runs.

Status: the desk voice loop runs as `services/iris-listen`,
`services/iris-tts` and `services/iris-voice-relay` (see `docs/voice/index.md`). Iris's own
memory, shared by every agent behind her, is `services/iris-memory`.

## Layout

Every folder is named for what it holds.

```
policy/      git-policy.yaml, tiers.yaml (data; no program reads them yet)
docs/        design notes and runbooks; docs/voice/ is the voice loop, docs/invariants.md the rules
             the code relies on and their checks, docs/history/ is not maintained
services/    programs that run as services or commands, one folder per program, each with a README.md
libs/        shared Rust crates, one folder per crate, each with a README.md
hermes/      what runs inside Hermes or as its jobs on the box: plugins, config, jobs, skills
deploy/      how the programs are installed and run (see deploy/README.md)
tools/       command-line tools: offline developer tools, and iris-learn, the weekly learning job installed on the box
tests/       checks over the repo (see tests/README.md)
skills/      agent skills that set Iris up on a machine, one per part (see "Setting it up");
             the skills Iris herself uses are under hermes/skills/
```

At the root: `release-please-config.json` and `.release-please-manifest.json`
configure releases (see `docs/releasing.md`); [CONTRIBUTING.md](CONTRIBUTING.md),
[SECURITY.md](SECURITY.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) are the
community files.

The rules the code relies on without a type or a test saying so, how strongly each is known
(enumerated, argued, bounded or refuted) and the checks that hold them are catalogued in
[docs/invariants.md](docs/invariants.md).

Dependencies run one way. A shared crate goes in `libs/` and
depends on nothing in the repo but other `libs/`; `services/` use `libs/` only,
and a service never depends on another service. `deploy/` installs `services/`,
and nothing reads `deploy/`. `tests/` and `.github/` may read
anything, and nothing reads them. `hermes/` holds code that runs inside Hermes and
reads nothing else in the repo. `docs/` and `policy/` are read, never depend
on code. `tests/layout-test.sh` enforces the layout above and checks that code
under `services/` and `libs/` does not name `deploy/`, `.github/`,
`tests/` or another service, and does not climb with a literal `../..` or
`parents[N]` (N >= 2); a component's own `tests/` folder may climb, to read a
lib's fixtures and the build output. The one exception is `services/iris-autodeploy`, which
runs the installer and so names it.

Cargo workspace: the crates under `services/` and `libs/`,
listed in `Cargo.toml`. CI runs `tests/duplicate-code-test.sh` over `services/` and `libs/`
and fails on duplicates.

Read-only mail access for Iris (Gmail, Proton Mail Bridge, newsletter digest, to-do
extraction) lives in `hermes/jobs/iris-mail/`; setup, credentials and tests are in its
[README](hermes/jobs/iris-mail/README.md); the Hermes skill is `hermes/skills/iris-mail/`.
Its tests run in CI's `iris-mail` job.

Gmail and Calendar access through Google's hosted MCP servers, which Google requires of AI
agents from 2027-02-01, is the Rust command `iris-google` (read mail, events and tasks, create
events and tasks) over the `libs/iris-google` library; setup, commands and limits are in its
[README](services/iris-google/README.md). Hermes calls it through the skill
`hermes/skills/iris-google/`. It does not change the mail job.

The T3 project digest (a background refresh of every T3 Code project's state, so "where are we
on <project>" is answered from one file) lives in `hermes/jobs/t3-digest/`; setup and limits
are in its [README](hermes/jobs/t3-digest/README.md); the Hermes skill is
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
  Details in `docs/releasing.md`.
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

## Licence

Apache License 2.0, see [LICENSE](LICENSE). How to contribute is in
[CONTRIBUTING.md](CONTRIBUTING.md); report a vulnerability privately as
[SECURITY.md](SECURITY.md) describes. Files that come from other projects (the
recogniser vocabularies under `services/iris-listen/data/`) keep the licence of their source.
