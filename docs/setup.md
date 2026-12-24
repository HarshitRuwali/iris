# Setting Iris up

What the machine needs, what the setup asks of you, and the parts you can install. The short
version is in the [README quickstart](../README.md#quickstart).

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

## Agent-led setup

Clone the repo on that machine and ask a coding agent (Claude Code, Codex, Hermes or
another) to set the project up. It follows the setup skills under `skills/`:
[skills/iris-setup/SKILL.md](../skills/iris-setup/SKILL.md) is the entry, with one skill per
part beside it and the ground rules in [skills/iris-setup/RULES.md](../skills/iris-setup/RULES.md).
`AGENTS.md` points agents there, and `.claude/skills` is a link to `skills/`.
The other two folders there, `iris-dev` and `iris-voice-debug`, are for working on the code,
not for setup.

What the agent asks of you, once, at the start: the model provider and its key, the Matrix
homeserver with Iris's account and your own id, your nearest city for the weather, which
microphone and speaker when the machine has several, and which of the optional parts you
want. It shows you every command that needs root before it runs one. The rest it does
itself: the machine check, Hermes, the Matrix room, the settings, the speech models, the
build and install, and the final check. The last step is yours: say "Hey Iris, what time
is it?".

## By hand

The same steps are in [voice/install.md](voice/install.md). Your own values (devices, place,
accounts) live under `~/.config/iris/`, never in the checkout:
[site-settings.md](site-settings.md) lists them.

## The parts

Each part has its own skill.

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
by running their skill.
