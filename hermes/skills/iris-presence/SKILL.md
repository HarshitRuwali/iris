---
name: iris-presence
description: Use when the user says they are going away, will be out or travelling ("I'm away until Tuesday", "I'll be gone for a week", "I'm out of town") or that they are back ("I'm back", "I'm home"), or asks whether Iris thinks they are home. Sets or clears Iris's away mode, which silences spoken greetings and briefs in an empty room.
---

# Home and away

Iris decides by herself whether the owner is home from the phone on the tailnet and from
the owner's voice at the desk (`iris-presence`, checked every 2 minutes). While away she
speaks no morning brief (it is posted to Matrix instead) and turns the lamp off. When the
owner is home she also puts the lamp on at sunset, or when they arrive after dark. This skill
is for telling her by hand, which wins over what she sees. Run the command with the
`terminal` tool; it takes up to a few seconds, then prints the new state.

```bash
iris-presence away --until 2026-12-01      # away until the start of that day
iris-presence away --until tuesday         # a weekday name means the next one
iris-presence away --for 7 days            # a week from now
iris-presence away                         # away until told otherwise
iris-presence home                         # back: clears the override, home now
iris-presence auto                         # drop the override, go by the signals
iris-presence status                       # the state and why
```

## What to do

1. "I'm away until Tuesday", "gone for a week", "out of town until the 5th": run
   `iris-presence away` with `--until` (resolve the words to a date or a weekday name; a
   date is the start of that day) or `--for N days`. With no end mentioned, no flags.
2. "I'm back", "I'm home": run `iris-presence home`.
3. "Am I home?", "what does Iris think?": run `iris-presence status` and relay the first two
   lines.
4. Answer in one short sentence with the end of the override if there is one: "Away mode on
   until Tuesday: no spoken briefs, lamp off." For "I'm back": "Welcome back, spoken briefs
   are on again." Do not read out the other lines.

## Rules

- An away override lasts until its date, until `home` or `auto`, or until the owner comes
  back from an absence (the phone seen on the home network again after it was gone for
  hours): `iris-presence` ends it by itself then. Run `home` when the owner says they are
  back.
- `iris-presence` posts its own Matrix line and drives the lamp when the state changes, and
  puts it on at sunset or on arrival after dark. Do not post or switch the lamp yourself for
  this, and never send a Matrix message with
  `hermes send`.
- If `iris-presence: command not found`, the install step is missing; say so, do not
  look for the script.
