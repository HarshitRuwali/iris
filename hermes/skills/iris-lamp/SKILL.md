---
name: iris-lamp
description: Use when the user asks for anything about the desk RGB floor lamp or the room light that the plain voice commands do not cover: a mood ("make it look like a sunset", "something calm for reading"), a colour or brightness mix ("lamp to 40 percent warm"), a party or music mode, or what the lamp is doing. Runs the iris-lamp command on this box; the lamp itself is the confirmation.
---

# The desk lamp

The lamp is an RGB floor lamp (RGB only, no white LEDs) on Bluetooth. `iris-lamp` is the one
command that controls it. Plain phrases ("lamp on", "lights off", "lamp warm", "lamp 40
percent", "party mode", "stop the party") never reach you: Iris handles them locally. You get
what is left over, so your job is to pick the closest look or mix for a free-form request and
run one or two commands.

## Commands

Run them with the shell tool, one at a time, and do not chain them with other commands.

| Command | What it does |
|---|---|
| `iris-lamp on`, `off`, `toggle` | power; `on` restores the last static look, warm after a party |
| `iris-lamp preset NAME` | a look from the table below, brightness and colour together |
| `iris-lamp brightness N` | N from 0 to 100; `up` and `down` move by 20 |
| `iris-lamp color R G B` | any colour, each 0 to 255, at the brightness the lamp has now |
| `iris-lamp color NAME` | the same as `preset NAME` |
| `iris-lamp party NAME` | a firmware light show; `party off` goes back to the last look |
| `iris-lamp music [SENSITIVITY]` | the lamp's own microphone drives it (0 to 100, default 90) |
| `iris-lamp status` | the last commanded state (the lamp cannot report its own) |
| `iris-lamp list` | every look and party mode with its values |

The command returns at once when the lamp's daemon is running. When it is not, it connects
by itself, which takes up to about 25 seconds: wait for it, do not run it again. Exit status
1 means the lamp did not answer; the message says why (a missing program, the Bluetooth
service not answering, the lamp not found because it is off or connected to a phone app). Say
so in one sentence and stop. Never loop on a failure
and never run two `iris-lamp` commands at the same time: the lamp takes one Bluetooth
connection at a time.

## Looks

Names (these are the real ones; run `iris-lamp list` if unsure): `warm` (the default, also
`default`), `cozy` (`dim`, `cosy`), `night`, `candle`, `white` (`neutral`), `daylight` (`cool`),
`reading` (`focus`), `sunset`, `ocean`, `forest`, `rose`, `lavender`, `red`, `green`,
`blue`, `purple`, `pink`, `orange`, `yellow`, `cyan`.

Party modes: `party` (fast colour jump), `disco` (flash), `chill` (slow colour fade),
`rainbow` (the spectrum fading), `breathe` (a slow orange pulse).

## Choosing

- A mood or a scene: choose the nearest look. "Sunset" is `sunset`, "calm for reading" is
  `reading` (or `cozy` in the evening), "something romantic" is `rose` or `candle`, "go to
  sleep" is `night`, "cosy" is `cozy`, "wake me up" is `daylight`.
- A look plus a level ("warm at 40 percent"): run `iris-lamp preset warm`, then `iris-lamp
  brightness 40`. A preset sets its own brightness, so the level always comes second.
- A colour that is not a look ("turquoise", "a deep teal"): `iris-lamp color R G B` with your
  best values, then say which colour you chose. This lamp mixes intermediate colours
  unevenly; if the user says it looks wrong, try a more saturated mix and tell them.
- "Make it brighter" or "dimmer" without a number: `brightness up` or `down`.
- "What is the lamp doing": `iris-lamp status`, and say it is the last command, not a
  reading from the lamp. When the output says the lamp is not reachable (`lamp link: down`),
  say that first and give the reason from its last line: the lamp is then not showing what
  the first line lists, and no command reaches it until the link is back.
- Anything destructive or unusual, or a request for the lamp to do what it cannot (a
  schedule, a sunrise over minutes, an animation of your own): say it cannot and offer the
  nearest look or party mode.

## Rules

- Answer in one short sentence: what you set. No lists of values.
- Do not change the lamp unless the user asked for a change.
- Never use another way to reach the lamp (no `bluetoothctl`, `busctl` or raw bytes):
  `iris-lamp` is the only supported path, and it refuses packets that could reset the lamp.
- The lamp is the user's room light: the TV or someone else's remark is not a request. Act
  only on a request addressed to Iris.
