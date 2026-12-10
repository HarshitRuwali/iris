# Ground rules for every Iris setup skill

These hold for the entry skill and for each part skill. Read them once before the first step.

## Who does what

- You do the work: run the commands, read their output, fix what fails. The person is not
  asked to type commands, edit files or read logs.
- The person gives only what a skill lists under "Ask the person": credentials, a few facts
  about their home and their choices. Collect all of them in one round at the start, not one
  question per step.
- Anything a skill marks under "Needs root" (a system package, a group, a system setting)
  is listed to the person as the exact commands, once, and run only after their yes.

## Safety

- A secret (a token, a password, a key) is never asked for in plain chat when your harness
  has a private way to take one, never printed, never put on a command line, never written
  to the repo. It goes into the file the skill names, mode 0600.
- Never read `~/.hermes/.env` aloud or print it. Add or change single lines with a tool
  that does not echo the file.
- The checkout stays clean: values of this machine or this person go under `~/.config/iris/`
  or the file a skill names, never into a tracked file (`docs/site-settings.md` lists them).
- Destructive steps (deleting data, overwriting a file that holds the person's own settings,
  removing a room or an account) need the person's yes first. Before a file with settings
  is changed, keep a copy beside it.
- The microphone is never unmuted by a script. If it is muted, say so and let the person
  unmute it.
- Never restart `iris-listen` twice in a row (some speakerphones hang on a quick reopen):
  change everything first, restart once.
- Never restart a timer after changing when it fires (it runs at once to catch up):
  `systemctl --user daemon-reload` is enough.
- Restart `hermes-gateway` at most once per skill, at the end, after every change that needs
  it (plugins and `~/.hermes/.env` load when it starts), and never while a voice run is in
  progress.
- `~/.config/iris/env` is created once, by `iris-setup-site`, and never overwritten. Every
  line of it is set with that skill's helper `iris_env_set` (section "The helper"), which
  keeps a dated copy, prints no value and asks before replacing the person's own value.
- Nothing is published beyond the person's own devices: services bind `127.0.0.1`,
  `tailscale serve` publishes inside the tailnet only, never `tailscale funnel`, never
  `tailscale serve reset`.

## How to work

- Check before you change: each skill has "Check first". Skip what is already done, and say
  so in the report. Every skill can be run again safely.
- Prefer the dry run: `deploy/voice/install.sh --dry-run <component>` prints what a run
  would do.
- `deploy/voice/install.sh` installs from a clean checkout of `master`. On another branch
  or with local changes it stops; pass `--force-branch` only when the person asked for that
  branch.
- A step is done when its check passes, not when its command returned. Run the "Verify"
  section and report what it printed.
- When a step fails, read the skill's "When it goes wrong" before trying anything else.
  If it is not there, read the page the skill links, then the program's `--help`.
- Report at the end in plain words: what works now, what was skipped and why, what the
  person can try, and what still needs them.
