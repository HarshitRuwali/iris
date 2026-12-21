# iris-brain

The native layer that answers most voice requests without an agent. Standard library only,
Python 3.11 or newer. It is not a program of its own: the voice relay loads it by path when
`IRIS_BRAIN=1` (default off), see [Hook in the relay](#hook-in-the-relay).

```
relay -> try_local (tier 0: iris_intents.match, patterns, ~0.05 s)
      -> iris_brain.route (tier 1: ONE model call picks a skill, then the skill runs, ~1 s)
      -> fast tier, then Hermes (tier 2: everything the brain leaves, unchanged)
```

A skill never calls an agent and never installs anything. The router never loops: one model
call, strict JSON back, validated; anything else is tier 2. The model proposes and plain
Python disposes: a skill that acts on a device or writes something runs only when the words
hold an anchor for it ([Anchors](#anchors)), and a calendar event is created only after a
spoken yes ([Calendar add](#calendar-add-asks-first)).

## Skills

One module each in `services/iris-brain/skills/`. `route` runs the one the router picked.

| Skill | Does | Arguments | How |
|---|---|---|---|
| `lamp` | desk lamp: on, off, toggle, a look, brightness, colour, party mode, music mode, state | `action` (`on`, `off`, `toggle`, `preset`, `brightness`, `color`, `party`, `music`, `status`), `value` | runs `iris-lamp <action> [value]` (`IRIS_LAMP_BIN`, default `~/.local/bin/iris-lamp`); the command validates names and values. A command that worked is posted, not said |
| `music` | play (a track and artist, or an artist), pause, resume, next, previous, what is playing, volume up and down, a level, mute, unmute | `action`, `track`, `artist`, `level` (0 to 100) | returns the relay's own player command as an intent; the relay's handler runs it (Soloist, Spotify, volume ducking, the Spotify search for "play X by Y"), and hands the request to the agent when nothing matches |
| `timer` | timers and reminders for a duration (up to 24 hours), a clock alarm, cancel the latest, time left | `action` (`set`, `alarm`, `cancel`, `left`), `hours`, `minutes`, `seconds`, `at` (`HH:MM`, 24 hour), `what` | returns the relay's timer command as an intent (the relay owns the timers). An alarm is a timer for the time until the next `HH:MM`, rounded to the nearest minute when over 16 minutes; over 999 minutes that is not whole hours is the agent's |
| `calendar` | personal calendar: today, the next hours, a search by words, add an event | `action` (`today`, `upcoming`, `find`, `add`), `hours`, `days`, `text`, `title`, `start` (local ISO `YYYY-MM-DDTHH:MM`), `minutes` (default 60) | runs `iris-mail calendar ...` (`IRIS_MAIL_BIN`) on the `personal` account only. Adding is asked first, see [Calendar add](#calendar-add-asks-first); events are never edited or deleted |
| `mail` | important personal mail from real people (default last 3 days) | `days` (1 to 90) | runs `iris-mail gmail important --format=glance` on the `personal` account; read-only |
| `project_status` | what is running, waiting, failed or last finished in a project's T3 threads, and its open pull requests | `project` (spoken name) | reads `t3-digest.md` and `t3-aliases.json` from `<data dir>/context/` (the t3-digest job keeps them fresh); never calls T3. An unknown project or a missing digest goes to the agent. A work project, or a name that also means one, returns `work=True` |
| `alerts` | open infra alerts | `limit` | reads an alerts file through a small reader, see [Infra alerts](#infra-alerts) |
| `weather` | weather at home: now, today, tomorrow | `when` | the relay's `iris_weather` (Open-Meteo, `IRIS_WEATHER_LATLON`); no place or no answer goes to the agent |
| `time` | the time, the date, or both | `what` | the clock of the machine |

When Google access is missing, `calendar` and `mail` say so: "Calendar access is not set up
yet: the personal Google account still has to be signed in." (the same for mail), or that the
command is not installed. They do not fall back to anything.

### What a skill returns

`run(args, ctx) -> Result(text, speak, work, focus, intent)`:

| Field | Meaning |
|---|---|
| `text` | the reply; posted to the voice notes room. Empty only with an `intent` |
| `speak` | `True` says `text` aloud; `False` only posts it (the light changing is the answer) |
| `work` | `True` when `text` holds content from his work: spoken, never posted to the personal room, never remembered |
| `focus` | the subject this action makes the focus (`lamp`, `music`, `timer`), or `None` |
| `intent` | a relay command `{"name": ..., "args": {...}}` in the shape of the listener's intent, for what the relay owns (the player, the timers); the relay checks it with `iris_intents.listener_intent` and runs its own handler |
| `confirm` | `(do, declined)`: `text` is a question ending in "yes or no?"; nothing has been done. The relay asks it through its own yes/no flow and calls `do()` (which returns the `Result` to say) only on a spoken yes; `declined` is said on a no |

A skill raises `Decline` when it cannot do the request (arguments that do not fit, a thing it
does not know); the request then goes to the agent.

## Router

`router.py`. One model call gets the static system prompt (the rules, then every skill's
name, description and argument schema; identical on every call, so a provider can cache it)
and a user message with the time, how the request was heard (after her name, or a follow-up
with no name; a sound-alike wake; how many other utterances came just before), the subject of
the last action, an optional memory block, the last few exchanges and the request. The reply
must be one JSON object:

| Reply | Meaning |
|---|---|
| `{"skill": "<name>", "args": {...}}` | run that skill, once its [anchor](#anchors) is in the words |
| `{"ignore": "<reason>"}` | only for a follow-up or a sound-alike wake that is plainly not meant for Iris (a TV, a song, people talking): the relay drops it without a word, like a Hermes `[IGNORE]`. On a named wake it is the agent's |
| `{"agent": "<reason>"}` | the agent |

There is no free-text answer kind. A model that writes a sentence can state a fact it made
up, and a misheard "thanks" or a TV line has no safe answer, so chit-chat goes to the agent
(`{"answer": ...}` is a bad reply, tier 2).

Invalid JSON, a reply with other keys, an unknown skill, arguments that fail the skill's
schema (unknown keys included), a model that is down or slower than the budget: all tier 2.

Memory: when the package `iris_memory` (Iris's own memory, the iris-memory service) can be
imported, the router builds `iris_memory.Memory()` once and adds `profile()` and
`recall(text, 3)` (each note's `.description` and `.body`) to the user message, within 0.3 s.
It uses keyword search only: no semantic client is given, so a lookup never touches the
network. The package is looked up in `IRIS_MEMORY_DIR`, else `~/.local/bin`, where
`deploy/voice/install.sh memory` puts it next to the `iris-memory` command; the store is the one the
package opens (`IRIS_MEMORY_DB`, default under `~/.local/share/iris/memory`). Without the
package, or on any failure, the block is left out.

Models, tried in order (`IRIS_BRAIN_MODELS`, default `local,anthropic`):

- `local`: the model-queue proxy on the tailnet, qwen3.8-27b with `reasoning_effort: none`.
  It is often down, so after a failure it is skipped for `IRIS_BRAIN_BREAK_S` seconds, and
  only that model: a local failure never benches Anthropic. In the relay it is called only
  while it is known to be loaded, see [Local model loading](#local-model-loading).
- `anthropic`: the Messages API with `claude-haiku-5-5`, used only when the key file exists.
  The key is read from `~/.config/iris/anthropic.key` on each call; the file must not be
  readable by group or others (mode 0600) or it is refused. The key is never logged, printed
  or put in an error. The system prompt carries a cache marker. It always gets at least
  `IRIS_BRAIN_ANTHROPIC_S` seconds (default 0.8), even when the local model used up the
  budget before failing, so a slow local call costs a little over the budget instead of the
  whole decision.

## Anchors

`anchors.py`. A speech recogniser turns noise into words ("See it's it.", "I'm"), and a model
asked to pick a skill for noise will sometimes pick one. So before a skill that acts runs, plain
Python checks the transcript itself (not a model's opinion) for a word that belongs to it; the
active focus counts too (the relay's follow-up focus: after a lamp command "and now blue" is
about the lamp). Without an anchor the request goes to the agent (`reason=no anchor`).

| Skill | Anchor in the words, or the focus |
|---|---|
| `lamp` | lamp, light, lights, lamb, lump (the recogniser's spellings), a look (`warm`, `cozy`, `night`, `candle`, `white`, `daylight`, `reading`, `sunset`, `ocean`, `forest`, `rose`, `lavender`) or a mode (`party`, `disco`, `chill`, `rainbow`, `breathe`); or the focus is `lamp` |
| `music` | a music word (music, song, track, play, pause, resume, skip, next, previous, volume, louder, quieter, mute, unmute, spotify, artist, album); or the focus is `music` |
| `timer` | a timer word (timer, alarm, remind, minutes, hours, seconds, countdown, cancel, left, wake); or the focus is `timer` |
| `calendar` `add` | add, put, schedule, remind, book or block (reading the calendar needs none) |

The other skills only read (weather, time, mail, alerts, project status): a wrong guess costs
a wrong sentence, not a changed light, so they need no anchor.

## Calendar add asks first

A calendar event is written, so it is never created on the first hearing. The skill returns the
title, the day and the time as a question ("Add Dentist on Friday December 4 at 5:00 PM for 45
minutes. Yes or no?") with `Result.confirm`. The relay puts it through its own yes/no flow (the
same one as Hermes's confirmation questions: the mic is armed, the answer window is
`ANSWER_WINDOW_S`, a yes waits `YES_GRACE_S` for a veto, an unanswered question lapses as a no
after `YESNO_LAPSE_S`) and the skill creates the event only on a yes. A no, a lapse or no
answer creates nothing.

## Local model loading

The model queue loads a model on demand (about 11 s for the 27B) and the box holds one model at
a time, so a call for a model that is not loaded stalls and evicts another. `/_proxy/status`
shows `current_model` only for a request in flight (`null` while idle), so it cannot say what
is loaded. The relay therefore calls the local model only when its own traffic to that same
model (the fast tier's requests and its keepalive, `FAST_KEEPALIVE_S`) is recent: less than a
keepalive interval plus a minute old. With the fast tier off, or on another model
(`IRIS_FAST_MODEL`), nothing proves it and the local model is skipped (not marked down) and
the next model, Anthropic, answers, or the request goes to tier 2.

### Settings

Environment of the relay (read when the router is built; a change needs the relay restarted):

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_BRAIN_MODELS` | `local,anthropic` | models tried, in order; `anthropic` is skipped without a key file |
| `IRIS_BRAIN_BUDGET_S` | `1.5` | seconds the whole decision may take |
| `IRIS_BRAIN_LOCAL_S` | `1.0` | the most the local model may take of the budget |
| `IRIS_BRAIN_ANTHROPIC_S` | `0.8` | the least an Anthropic call is given, even when the local model used up the budget |
| `IRIS_BRAIN_BREAK_S` | `60` | seconds a failed model is skipped |
| `IRIS_BRAIN_LOCAL_URL` | `IRIS_FAST_URL`, else `http://127.0.0.1:8099/v1/chat/completions` | the local model server; unset, it is the fast tier's server |
| `IRIS_BRAIN_LOCAL_MODEL` | `qwen3.8-27b` | the local model |
| `IRIS_BRAIN_ANTHROPIC_MODEL` | `claude-haiku-5-5` | the Anthropic model |
| `IRIS_BRAIN_KEY_FILE` | `~/.config/iris/anthropic.key` | the key file |
| `IRIS_MEMORY_DIR` | `~/.local/bin` | the folder that holds the `iris_memory` package |
| `IRIS_LAMP_BIN` | `~/.local/bin/iris-lamp` | the lamp command |
| `IRIS_MAIL_BIN` | `~/.local/bin/iris-mail` | the mail and calendar command |
| `IRIS_ALERTS_FILE` | `<data dir>/context/alerts.json` | the alerts file |
| `IRIS_DATA_DIR` | `~/.local/share/iris` | the data directory (the digest is under `context/`) |

`IRIS_BRAIN` and `IRIS_BRAIN_DIR` (where the relay loads this from, default
`~/.local/share/iris-brain`) are the relay's own settings; see
[docs/voice/brain.md](../../docs/voice/brain.md).

### Measured

The local model through the model queue, on 2026-11-26 with the real prompt (about 4 KB of
system text): one cold call took 2.3 s, the next four 0.74 to 0.85 s, and each picked the
right skill and arguments (a lamp look, a track and artist, a 12 minute timer) or the agent (that
run predates the removal of the free-text answer kind). With the 1.0 s cap on the local model, a cold model therefore falls to the
agent once and the breaker skips it for a minute; the fast tier's keepalive keeps the same model
loaded. With the port closed the failure takes about 6 ms.

## Metrics

One line per request in the relay's journal:

```
brain: tier=<0|1|2> skill=<name|-> ms=<n> model=<name|->
```

Tier 0 is a local command (`skill` is the intent name); tier 1 a skill, or an `ignore` (`skill=-`;
`ms` includes the skill's run); tier 2 the agent (`model` is the model
that said so, `-` when none answered). Count the requests that skipped the agent with
`journalctl --user -u iris-voice-relay | grep -c 'brain: tier=[01]'`.

## Hook in the relay

`Relay.try_brain` in the voice relay, after `try_local`, only with `IRIS_BRAIN=1` and the
brain installed. It does not take a weak wake heard in a busy room (probably other people
talking): that goes the old way, where Hermes is told it may answer `[IGNORE]`, so a skill can
never fire on TV speech. For the rest, a thread calls
`iris_brain.route(text, origin, focus, history, ctx=...)`, the `Context` carrying `weak` and `busy`:

- a skill with `text` runs in the Local pattern: the reply is posted, said when `speak`, and
  remembered (`record_local`);
- a skill with an `intent` runs the relay's own handler;
- a skill with a `confirm` asks its question through the relay's yes/no flow and acts on a yes;
- an `ignore` drops the request without a word;
- anything else, or any failure, starts the run the relay always started (the fast tier, then
  Hermes).

The history shown to the model is `recent_history(fast=True)`: exchanges whose reply held work
content are left out, so a hosted router never sees them.

A wake request gets its Hermes run held (the relay's `HeldRun`, `IRIS_PARALLEL_HERMES`) the
moment the brain starts deciding, so a request for the agent does not wait for the brain first:
a skill that takes the request stops the held run, and an agent outcome hands it to the fast tier
or adopts it (the same `spec=adopted` the fast tier logs). The choice between this and moving
the brain to where the fast tier sits: the fast tier holds a run the same way, so moving it
changes nothing about the wait, and serial costs every agent request the brain's whole call
(0.74 to 0.85 s warm, up to the 1.5 s budget; `test_brain_hook.py` simulates a 0.8 s brain and a
0.3 s Hermes start: 1.10 s serial, 0.80 s held beside the brain; the Hermes start time is a
stand-in, not measured). Risk, as with the fast tier: a held run may start a tool before it is
stopped, and Hermes has the lamp, the player, timers and the calendar. So a request whose words
could be a command that acts (`anchors.may_act`: an anchor word of lamp, music, timer or
calendar add, or an active focus on one) gets no held run and waits for the brain; only the
rest (read-only skills and the agent) are held. Set `IRIS_PARALLEL_HERMES=0` to run the brain
first and the agent after it for everything.

Open items in the hook, marked `TODO` in the relay:

- Work results: the relay on master has no work room (PR 35), so a `work=True` result is spoken
  only: never posted, never remembered. When the work room lands, post his words and the reply
  there and record the exchange as work (`add_exchange(..., work=True)` already hides it from
  the brain).
- Focus: `Result.focus` and the `focus` argument are used where the relay has a `Focus` (the
  follow-up work); on a relay without it they are ignored, and so is the focus anchor.

## Offline A/B

`eval_route.py` replays spool sessions through `route` and reports what would happen, to
compare models or prompts before the relay is switched. It never touches a device: skills run
against a recorder that only keeps the command line they would have run, and a calendar add is
only asked.

```
python3 services/iris-brain/eval_route.py SESSIONS EXPECT.jsonl [--models local,anthropic] \
        [--intents PATH | --no-intents] [--json]
```

`SESSIONS` is a folder of the listener's `<ms>.json` files (`text`, `origin`, `wake`, `busy`;
see [The spool directory](../../docs/voice/data-flow.md#the-spool-directory)) or one file.
`EXPECT.jsonl` has one object per line: `{"session": "<file stem>", "expect_skill": "lamp"}`,
`"none"` for a request the agent should have or that is not hers, or an inline
`{"text": "...", "origin": "follow", "expect_skill": "none"}`. The tier 0 patterns of the
relay (`iris_intents.py`) run first, as in the relay. The report has one line per session
(`ok`, `MISS` or `FALSE ACTION`, the tier, the skill, the argv it would have run) and the
counts; the exit status is 1 with any `FALSE ACTION` (a skill or command where none was
expected), 2 for bad input. Model calls are real network calls to the configured endpoints
(`--models` picks which); a model that is not configured is not called.

## Infra alerts

No path into the "Homelab Alerts" room exists without a new secret: the alerts arrive in
Matrix from the Grafana alerting webhook relay, the only Matrix session is the Hermes
gateway's and its store is encrypted, and Grafana's own API needs a token. The skill therefore
reads through a reader with `latest(limit)` (the default reads `alerts.json`):

```json
{"generated_at": "2026-11-26T16:05:17Z",
 "alerts": [{"at": "2026-11-26T15:58:00Z", "state": "firing", "severity": "critical",
             "summary": "disk 91% on build-host"}]}
```

Until something writes that file the skill answers "Infra alerts are not wired in yet". To wire
it, one of: a small job that reads Grafana's alert list with a read-only token and writes the
file every minute or two; or a Hermes tool or webhook that mirrors each alert to the file.
Either needs a decision on where the token lives, so it is not done here.

## Adding a skill

1. Add `services/iris-brain/skills/<name>.py` with `NAME` (lower case and underscores),
   `DESCRIPTION` (one line: what it does and when to pick it), `ARGS` (a JSON schema of type
   `object`; unknown keys are refused) and `run(args, ctx)`. A module whose name starts with
   an underscore is a helper, not a skill. Skills are found by name; `skills.load()` refuses a
   module that is not valid.
2. Use the `ctx` seams (`ctx.run`, `ctx.now`, `ctx.env`, `ctx.data_dir`, `ctx.program`) so a
   test can fake them. Call existing commands only. For what the relay owns, return an
   `intent` the relay's handlers already know.
3. Raise `Decline` for what the skill cannot do. Set `work=True` for anything from his work.
4. Add tests in `services/iris-brain/tests/test_skills.py` with a fake runner. Keep the
   description short: every skill adds to the prompt of every request.

## Tests

Standard library, fakes only (no lamp, player, mail, network or model):

```
for t in services/iris-brain/tests/test_*.py; do python3 -I "$t"; done
python3 -I services/iris-voice-relay/tests/test_brain_hook.py
```

The second one covers the relay's hook with a fake brain, and checks that every intent the
skills can return is one the relay accepts. CI runs both. `test_memory_real.py` runs the router's
memory block against the real `iris_memory` package (from `IRIS_MEMORY_DIR`, `~/.local/bin`,
or the branch `origin/feature/iris-memory` through `git archive`) and is
skipped with a message when none of them exists.
