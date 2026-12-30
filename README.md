<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/brand/logo-option-a-dark.svg">
  <img src="docs/assets/brand/logo-option-a.svg" alt="Iris" height="80">
</picture>

**A self-hosted voice assistant for your desk.** Local speech recognition, a wake word, instant local commands, and an agent for everything else.

[![ci](https://img.shields.io/github/actions/workflow/status/HarshitRuwali/iris/ci.yml?branch=master&label=ci)](https://github.com/HarshitRuwali/iris/actions/workflows/ci.yml)
[![license](https://img.shields.io/github/license/HarshitRuwali/iris)](LICENSE)
[![release](https://img.shields.io/github/v/release/HarshitRuwali/iris)](https://github.com/HarshitRuwali/iris/releases)
![rust](https://img.shields.io/badge/rust-stable-orange)
![python](https://img.shields.io/badge/python-3-blue)

[Quickstart](#quickstart) · [How it works](#how-it-works) · [Documentation](#documentation) · [Contributing](#contributing)

</div>

## What is Iris

Iris is a voice assistant for a desk: a microphone and a speaker on a small Linux machine
("the box"), a wake word, local commands that answer at once, and a
[Hermes](https://github.com/NousResearch/hermes-agent) agent behind her for everything else,
with a Matrix room as the written record. Speech recognition, the wake word and text to
speech run on the box. The repo holds the voice loop (Rust and Python), the Hermes plugins,
skills and jobs, policy files, deploy files and tests. Nothing in it names a particular
owner's machines, accounts or places: those are settings (see
[Site settings](docs/site-settings.md)).

## Highlights

- **Local speech.** Parakeet runs through sherpa-onnx on the box; Kokoro speaks the replies.
- **A wake word.** Say "Iris" or "Hey Iris" (or "Friday" at the start of a sentence), and
  keep talking: a follow-up window means no second wake word.
- **Instant local commands.** Music, volume, timers, the lamp and the time are answered
  without a model, in well under a second.
- **An agent for the rest.** Anything else goes to Hermes, which answers in a sentence or
  two out loud, and starts to speak while it is still writing.
- **A Matrix room as the record.** Every handled session is posted with your words and
  Iris's reply; the full answer is always there, even when only the start is read out.
- **A voiceprint gate.** In a busy room (a TV that says her name), wakes that are not your
  voice are dropped before anything runs.
- **Privacy.** Speech is recognised on the box; what goes to the agent is the text of a
  request, not the audio. Your devices, place and accounts live under `~/.config/iris/`,
  never in the checkout.

## Example

```text
You:   Hey Iris, set a timer for 5 minutes.
Iris:  (a local command, answered at once, no model involved)
...
Iris:  Your 5 minute timer is done.

You:   Iris, lamp on.
You:   Iris, set volume to 40.
You:   Iris, what time is it?

You:   Iris, summarise where the build stands and what is left.
Iris:  (goes to Hermes; a sentence or two is spoken, the whole reply lands in the Matrix room)
```

The commands the box answers itself are listed in
[The local fast path](docs/voice/fast-path.md#the-local-fast-path). Speech is recognised in
English.

## How it works

```mermaid
flowchart LR
  mic["Microphone"] --> listen["iris-listen<br/>wake word, transcription"]
  listen --> spool[("voice-spool")]
  spool --> relay["iris-voice-relay"]
  relay --> local["Local commands<br/>music, volume, timers, lamp, time"]
  relay --> hermes["Hermes agent"]
  local --> tts["iris-tts"]
  hermes --> tts
  tts --> speaker["Speaker"]
  relay --> matrix["Matrix room<br/>Iris voice notes"]
  listen -. "acknowledgement clip" .-> speaker
  relay -. ".arm, .follow, .barge" .-> listen
```

`iris-listen` records, transcribes every utterance and decides whether it is a request.
Finished sessions go to the spool directory. `iris-voice-relay` takes them, answers plain
commands itself and starts a Hermes run for the rest; replies are spoken sentence by sentence
by `iris-tts` while Hermes is still writing them, and every handled session is posted to
the Matrix room. The full walkthrough is [Data flow and the spool](docs/voice/data-flow.md).

## Quickstart

You need a Linux machine that stays on, with systemd user services, PipeWire, a microphone
and a speaker; about 1 GB of disk for the speech models; a Rust toolchain (the setup
installs one for your user if it is missing); Hermes with a model provider and its key (the
setup installs Hermes if it is not there); and a Matrix account for Iris and one for you.
[docs/setup.md](docs/setup.md) has the details.

```sh
git clone https://github.com/HarshitRuwali/iris.git
cd iris
```

Then pick one route.

**Agent-led (recommended).** Ask a coding agent (Claude Code, Codex, Hermes or another) to
set the project up. It follows [skills/iris-setup/SKILL.md](skills/iris-setup/SKILL.md),
asks you once for the model provider and its key, the Matrix details, your nearest city and
the optional parts you want, and shows every command that needs root before it runs one.
The last step is yours: say "Hey Iris, what time is it?".

**By hand.** Follow [docs/voice/install.md](docs/voice/install.md). The first commands:

```sh
deploy/voice/install.sh --list          # the components
deploy/voice/install.sh --dry-run all   # every command a full install would run
deploy/voice/install.sh all             # install (needs a clean master and a Rust toolchain)
deploy/voice/fetch-models.sh            # the speech models, each checked against its sha256
```

The install page continues with the clips, the Matrix room, the microphone and speaker
settings, and starting the services.

The optional parts (music, lamp, presence, notifications, memory, voiceprint, dashboard,
phone, learning, mail, Google, T3 Code, updates) each have a skill; the table is in
[docs/setup.md](docs/setup.md#the-parts).

## Status and limitations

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

The desk voice loop runs as `services/iris-listen`, `services/iris-tts` and
`services/iris-voice-relay` (see [docs/voice/index.md](docs/voice/index.md)). Iris's own
memory, shared by every agent behind her, is `services/iris-memory`. The page to talk to her
and answer her questions from a phone is `services/iris-app`.

## Documentation

- [Setting Iris up](docs/setup.md): requirements, the agent-led route, the parts.
- [The voice loop](docs/voice/index.md): every page about the running loop, from
  [behaviour](docs/voice/behaviour.md) and [wake detection](docs/voice/wake.md) to
  [operations](docs/voice/operations.md).
- [Site settings](docs/site-settings.md): where your own values live.
- [Rules the code relies on](docs/invariants.md) and the checks that hold them.
- [Releasing](docs/releasing.md): how versions and release notes are made.
- [Contributing](docs/contributing.md): dependency rules and working rules.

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
apps/        the iPhone and Apple Watch apps (Swift), built on a Mac, one folder per app, each with a README.md
tests/       checks over the repo (see tests/README.md)
skills/      agent skills that set Iris up on a machine, one per part (see docs/setup.md), and
             two for working on the code (see AGENTS.md); Iris's own skills are in hermes/skills/
```

The dependency rules between these folders are in [docs/contributing.md](docs/contributing.md#layout-and-dependencies).
[CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) are the community files.

## Contributing

Agents start at [AGENTS.md](AGENTS.md). Branch from `master`, open a PR, and title commits
and PRs as Conventional Commits (`feat(fleet): ...`, `fix: ...`); release-please makes the
versions and notes from them. Run the checks in [tests/README.md](tests/README.md) and the
pre-commit hooks before pushing. No secrets and no personal values go into the repo. The
full rules are in [docs/contributing.md](docs/contributing.md#working-rules).

## License

Apache License 2.0, see [LICENSE](LICENSE). How to contribute is in
[CONTRIBUTING.md](CONTRIBUTING.md); report a vulnerability privately as
[SECURITY.md](SECURITY.md) describes. Files that come from other projects (the
recogniser vocabularies under `services/iris-listen/data/`) keep the licence of their source.
