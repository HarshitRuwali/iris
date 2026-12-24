# For agents working in this repository

## Setting the project up

When the person asks to set this project up, install it or get it running, do not improvise
from the docs: follow the setup skills. Start with `skills/iris-setup/SKILL.md`, which names
the parts, their order and the one round of questions to ask, and read
`skills/iris-setup/RULES.md` before the first command. Each part has its own skill
(`skills/iris-setup-<part>/SKILL.md`) with the checks, the steps, the verification and the
known failures. The person gives credentials and a few facts; you do the rest.

`.claude/skills` is a link to `skills/`, so an agent that discovers skills there finds them
without this file.

## Working on the code

Two skills cover it: `skills/iris-dev/SKILL.md` for changing the code (where it goes, which
checks to run, what changes with it, how a merge deploys) and
`skills/iris-voice-debug/SKILL.md` for finding out why the voice loop misbehaves.

- `README.md` has the layout and `docs/contributing.md` the working rules; `tests/README.md` says how to run the
  checks (`tests/run-tests.sh shell` and `python`, and the Rust checks).
- No value of one person's machines, accounts, organisation or place goes into a tracked
  file: `docs/site-settings.md` says where each lives, and `tests/site-details-test.py`
  fails when one is written into the tree.
- A change to a command, a flag, a unit or a setting is also a change to every page and
  skill that names it. `tests/docs-consistency-test.sh` checks the pages against the code
  and `tests/setup-skills-test.sh` the skills under `skills/`.
