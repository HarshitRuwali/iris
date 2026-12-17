---
name: iris-setup
description: Sets up the whole Iris project on a person's machine, from a fresh checkout to a voice assistant that answers, asking the person only for credentials and a few facts. Use when someone says "set this project up for me", "install Iris" or "get this running", and as the place to start before any other iris-setup skill.
---
# Set Iris up

Iris is a voice assistant for a desk: a microphone and a speaker on a small Linux machine
("the box"), a wake word, local commands that answer at once (music, volume, timers, a lamp),
and a Hermes agent behind her for everything else, with a Matrix room as the written record.
This skill takes a machine from a checkout of this repo to a working assistant. It does not
do the work of the parts itself: each part has its own skill under `skills/`, and this one
says which to run, in which order, and what to ask the person once at the start.

Follow the ground rules in `skills/iris-setup/RULES.md`. Read them now.

## The parts

The core, in this order. Each needs the ones before it.

| Order | Skill | What it does |
|---|---|---|
| 1 | `iris-setup-machine` | Checks the machine (systemd user services, PipeWire, Rust, Python, tools, disk) and installs what is missing; lingering; picks the microphone and the speaker |
| 2 | `iris-setup-hermes` | Hermes Agent, its model provider, the API server the voice relay calls (and its key), Iris's Hermes skills and plugins, `iris-matrix-send` |
| 3 | `iris-setup-matrix` | Iris's Matrix account in Hermes, the voice notes room, the home room, the optional work room. The relay does not start without the voice notes room: there is no mode without Matrix |
| 4 | `iris-setup-site` | Owns `~/.config/iris/env` and the helper every skill uses to set a line: the microphone and the speaker (`SRC`, `IRIS_SINK`), the place for the weather, the fast tier's model server or turning it off; the work terms |
| 5 | `iris-setup-voice` | The speech models, the listener, the speech server, the relay, the clips; checks that the four parts before it are in place, starts the loop once and checks the result |

The extras, each optional and independent once the core works. Offer them; set up the ones
the person wants.

| Skill | What the person gets | What it needs |
|---|---|---|
| `iris-setup-music` | "Play ...", "pause", "next" on a speaker named Iris | Spotify Premium, access to Spotify's Soloist client |
| `iris-setup-lamp` | "Lamp on", looks and modes | One kind of Bluetooth lamp controller, named in the skill |
| `iris-setup-presence` | Home or away from the phone, acts on leaving and arriving; also puts the lamp on at sunset, or on arrival after dark, when they are home | Tailscale on the box and the phone |
| `iris-setup-notifications` | Notices nobody asked for, and a weekday morning brief | The owner channel (Matrix by default; the Matrix core is still required); some notices need other parts; the meeting heads-up does not work yet (see below) |
| `iris-setup-memory` | A store of facts and daily summaries, readable by Hermes | Nothing, a model server for the writer if wanted; nothing logs voice exchanges into it yet (see below) |
| `iris-setup-voiceprint` | Wakes that are not the owner's voice are dropped in a noisy room | A cohort mean file the repo cannot make (see below), then about ten minutes of the person speaking |
| `iris-setup-dashboard` | A status page on the person's own devices | Tailscale |
| `iris-setup-phone` | Push to talk from a phone or watch | Tailscale, a client app |
| `iris-setup-learning` | A weekly job that learns misheard commands | The owner channel (Matrix by default; the Matrix core is still required) |
| `iris-setup-mail` | A newsletter digest and to-dos from Gmail, read-only | A Google Cloud project of the person's own, a model server on their own machine or network |
| `iris-setup-google` | Gmail and Calendar through Google's hosted MCP servers | A Google Cloud project of the person's own |
| `iris-setup-t3` | Coding work sent to T3 Code, "where are we on ..." | A running T3 Code with the provider and models its Hermes skill names (see below) |
| `iris-setup-updates` | A nightly Hermes update with checks | Read its warning first: it is built for a two-machine setup |

What the repo cannot do yet, to say when the part is offered (each part's skill has the
details; none of these is a step the agent can fix):

- There is no mode without Matrix: the relay needs Hermes and a Matrix voice notes room.
- The voiceprint needs a cohort mean file (`cohort-mean.txt`) that no script in the repo
  produces, and the repo has no enrolment command (`iris-setup-voiceprint`).
- The meeting heads-up of `iris-notify` runs `iris-mail calendar upcoming`, which the mail
  job does not have (`iris-setup-notifications`).
- Nothing calls `iris-memory` to log voice exchanges yet (`iris-setup-memory`).
- `hermes-autoupdate` has only the roles `box` and `worker`, built for a two-machine setup;
  a single fresh machine fails some of its checks every night (`iris-setup-updates`).
- The Hermes skill `hermes/skills/iris-mail/SKILL.md` is installed by neither installer;
  `iris-setup-mail` copies it by hand.
- `hermes/skills/t3-code/SKILL.md` names one T3 provider and two models (`iris-setup-t3`).

## Ask the person

Ask everything in one round, before the first command. Build the round like this:

1. Say in three sentences what will be installed, that it takes about an hour (most of it
   a download of about 900 MB of speech models and a Rust build), and that they will be
   asked for credentials and a few facts now and for a yes before anything needs root.
2. Ask which extras they want, from the table above. A person who does not know yet gets
   the core only; an extra can be added later by running its skill.
3. Open the skill of each part that will run (the five core ones and the chosen extras) and
   collect its "Ask the person" section. Leave out what you can find out yourself (the audio
   devices, the home network, the coordinates of a place name). Put what is left into one
   list, secrets last.
4. Take the secrets through your harness's private input when it has one. Never ask for
   them in plain chat when there is another way, and never repeat one back.

For the core that list is short:

- a yes to the root commands the machine checks show are needed, and to a user-level Rust
  install when `cargo` is missing or old;
- whether the voice loop should keep running while nobody is logged in (lingering);
- which microphone and speaker, only when the machine has several (run the listing of
  `iris-setup-machine` step 6 first, so the choice can be offered in the round);
- the model provider for Hermes and its credential (entered through Hermes's own prompt);
- whether they have another agent reachable over A2A (most people do not);
- the Matrix homeserver, Iris's account and its password, and the person's own Matrix id;
- whether they keep work apart (a separate work room), and if so the names that mean work;
- the nearest city;
- where Iris should send things meant for them (notices, reports, results of background
  jobs): their Matrix room (the default, already set up), the Hermes Mobile app,
  or another channel their Hermes is connected to (Telegram, Discord, Slack, Signal, ntfy and
  so on); `iris-setup-site` writes the answer;
- whether they have a model server on their network for the fast tier (most people do not:
  it is then turned off).

Things only the person can do, which you say up front so they are not a surprise:

- create the Matrix account for Iris on their homeserver (no skill registers accounts);
- enter the model provider's key in Hermes's own prompt, when your harness has no terminal
  that can take it privately;
- accept the invitation to the voice notes room (and the work room) in their Matrix client;
- approve sign-ins in a browser (Spotify, Google), when those parts are chosen;
- unmute the microphone if it is muted;
- say "Iris, what time is it?" at the end.

## Needs root

Nothing in this skill. Collect the "Needs root" section of each part that will run, show the
person the full list of commands once, and run them only after their yes. A part whose root
commands are refused is skipped, and the report says so.

## Check first

```
git -C "$(git rev-parse --show-toplevel)" status --short --branch
deploy/voice/install.sh --check all
systemctl --user is-active iris-tts iris-listen iris-voice-relay hermes-gateway
```

- The first line shows the branch and whether the tree is clean. The installer wants a
  clean `master`.
- `--check` prints `same`, `differs`, `missing` or `unbuilt` (no build in the checkout to
  compare with) per file and exits 1 unless everything is installed and current. On a fresh
  machine everything is `missing` or `unbuilt`: that is the normal start.
- Four times `active` means the core is already running. Then run only the parts the person
  asks for, and `iris-deploy-check` to confirm the rest.

Each part skill has its own "Check first". Trust those over this overview.

## Steps

1. Read `skills/iris-setup/RULES.md`.
2. Run "Check first" above and decide which parts are needed.
3. Do the one round of questions ("Ask the person") and the one list of root commands
   ("Needs root").
4. Run the core skills in order: `skills/iris-setup-machine/SKILL.md`,
   `skills/iris-setup-hermes/SKILL.md`, `skills/iris-setup-matrix/SKILL.md`,
   `skills/iris-setup-site/SKILL.md`, `skills/iris-setup-voice/SKILL.md`. Finish each one's
   "Verify" before the next. If one cannot be finished, stop there, report what works so
   far and what is missing, and do not start the parts that depend on it.
5. Run the chosen extras, one at a time, each through its "Verify". An extra that fails does
   not undo the core: report it and go on to the next.
6. Run the final check below and report.

## Verify

```
systemctl --user is-active iris-tts iris-listen iris-voice-relay hermes-gateway
deploy/voice/install.sh --check listen tts relay deploy-check runbook hermes-skills hermes-plugins
iris-deploy-check --dry-run
```

Then the real check, which plays nothing and restarts nothing but posts one summary line
through `iris-matrix-send` to the gateway's Matrix home room (`iris-setup-matrix` step 5), so
tell the person first: `iris-deploy-check --units iris-listen,iris-voice-relay,iris-tts,hermes-gateway`
(its page is `docs/voice/deploy-check.md`; add `iris-lamp` when the lamp was set up: its
default list requires the lamp). Done means: the four units are active, `--check` prints
no `differs`, `missing` or `unbuilt` for the core components, and the deploy check passes.

The last check is the person's: they say "Iris, what time is it?" and hear the answer.

## Tell the person

- What works now, in their words: what they can say and what happens.
- Which extras were set up, which were skipped and why.
- Where their settings are: `~/.config/iris/env` and the other files under `~/.config/iris/`
  (`docs/site-settings.md` lists them), and that the checkout holds none of them.
- How to change something later: run the skill of that part again, it checks before it
  changes.
- How to update: `git pull` on `master`, then `deploy/voice/install.sh --restart` with the
  components that were installed (they are the keys of `components` in
  `~/.local/share/iris/deployed.json`), then `iris-deploy-check`. `docs/voice/install.md`
  says `--restart all`, which also installs (never enables) every component the person did
  not choose. The mail job and the nightly update have their own installers
  (`iris-setup-mail`, `iris-setup-updates`).
- Anything that still needs them.

## When it goes wrong

- **The installer stops with a message about the branch or a dirty tree.** It installs from
  a clean `master`. Commit or put aside local changes, or pass `--force-branch` when the
  person asked for another branch.
- **A part's check fails and its own "When it goes wrong" does not cover it.** Read the page
  that skill links, then the journal of the unit: `journalctl --user -u <unit> -n 50`.
  `docs/voice/operations.md` has the troubleshooting list of the voice loop.
- **The relay keeps restarting.** It exits at start without Hermes's API key or without the
  voice notes room file: finish `iris-setup-hermes` and `iris-setup-matrix`, then start it.
- **Something was half installed in an earlier attempt.** Every skill checks before it
  changes. Run the entry skill again from "Check first".
