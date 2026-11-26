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
call, strict JSON back, validated; anything else is tier 2.

## Skills

One module each in `services/iris-brain/skills/`. `route` runs the one the router picked.

| Skill | Does | Arguments | How |
|---|---|---|---|
| `lamp` | desk lamp: on, off, toggle, a look, brightness, colour, party mode, music mode, state | `action` (`on`, `off`, `toggle`, `preset`, `brightness`, `color`, `party`, `music`, `status`), `value` | runs `iris-lamp <action> [value]` (`IRIS_LAMP_BIN`, default `~/.local/bin/iris-lamp`); the command validates names and values. A command that worked is posted, not said |
| `music` | play (a track and artist, or an artist), pause, resume, next, previous, what is playing, volume up and down, a level, mute, unmute | `action`, `track`, `artist`, `level` (0 to 100) | returns the relay's own player command as an intent; the relay's handler runs it (Soloist, Spotify, volume ducking, the Spotify search for "play X by Y"), and hands the request to the agent when nothing matches |
| `timer` | timers and reminders for a duration (up to 24 hours), a clock alarm, cancel the latest, time left | `action` (`set`, `alarm`, `cancel`, `left`), `hours`, `minutes`, `seconds`, `at` (`HH:MM`, 24 hour), `what` | returns the relay's timer command as an intent (the relay owns the timers). An alarm is a timer for the time until the next `HH:MM`, rounded to the nearest minute when over 16 minutes; over 999 minutes that is not whole hours is the agent's |
| `calendar` | personal calendar: today, the next hours, a search by words, add an event | `action` (`today`, `upcoming`, `find`, `add`), `hours`, `days`, `text`, `title`, `start` (local ISO `YYYY-MM-DDTHH:MM`), `minutes` (default 60) | runs `iris-mail calendar ...` (`IRIS_MAIL_BIN`) on the `personal` account only. Adding says back title and time; events are never edited or deleted |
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

A skill raises `Decline` when it cannot do the request (arguments that do not fit, a thing it
does not know); the request then goes to the agent.

## Router

`router.py`. One model call gets the static system prompt (the rules, then every skill's
name, description and argument schema; identical on every call, so a provider can cache it)
and a user message with the time, the subject of the last action, an optional memory block,
the last few exchanges and the request. The reply must be one JSON object:

| Reply | Meaning |
|---|---|
| `{"skill": "<name>", "args": {...}}` | run that skill |
| `{"answer": "<one sentence>"}` | small talk that needs no facts; spoken. An answer that matches a local command, or says one of her names (`Iris`, `Friday`), is refused: her own voice must not wake or command her |
| `{"agent": "<reason>"}` | the agent |

Invalid JSON, a reply with other keys, an unknown skill, arguments that fail the skill's
schema (unknown keys included), a model that is down or slower than the budget: all tier 2.

Memory: when `iris_memory` can be imported (from `IRIS_MEMORY_DIR` or the Python path), the
router adds `profile()` and `recall(text, 3)` (each note's `.description` and `.body`) to the
user message, within 0.3 s; without the module, or on any failure, the block is left out.

Models, tried in order (`IRIS_BRAIN_MODELS`, default `local,anthropic`):

- `local`: the model-queue proxy on the tailnet, qwen3.8-27b with `reasoning_effort: none`.
  It is often down, so after a failure it is skipped for `IRIS_BRAIN_BREAK_S` seconds.
- `anthropic`: the Messages API with `claude-haiku-5-5`, used only when the key file exists.
  The key is read from `~/.config/iris/anthropic.key` on each call; the file must not be
  readable by group or others (mode 0600) or it is refused. The key is never logged, printed
  or put in an error. The system prompt carries a cache marker.

### Settings

Environment of the relay (read when the router is built; a change needs the relay restarted):

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_BRAIN_MODELS` | `local,anthropic` | models tried, in order; `anthropic` is skipped without a key file |
| `IRIS_BRAIN_BUDGET_S` | `1.5` | seconds the whole decision may take |
| `IRIS_BRAIN_LOCAL_S` | `1.0` | the most the local model may take of the budget |
| `IRIS_BRAIN_BREAK_S` | `60` | seconds a failed model is skipped |
| `IRIS_BRAIN_LOCAL_URL` | `http://100.88.214.113:8099/v1/chat/completions` | the model-queue proxy (never LM Studio directly) |
| `IRIS_BRAIN_LOCAL_MODEL` | `qwen3.8-27b` | the local model |
| `IRIS_BRAIN_ANTHROPIC_MODEL` | `claude-haiku-5-5` | the Anthropic model |
| `IRIS_BRAIN_KEY_FILE` | `~/.config/iris/anthropic.key` | the key file |
| `IRIS_MEMORY_DIR` | unset | a folder to import `iris_memory` from |
| `IRIS_LAMP_BIN` | `~/.local/bin/iris-lamp` | the lamp command |
| `IRIS_MAIL_BIN` | `~/.local/bin/iris-mail` | the mail and calendar command |
| `IRIS_ALERTS_FILE` | `<data dir>/context/alerts.json` | the alerts file |
| `IRIS_DATA_DIR` | `~/.local/share/iris` | the data directory (the digest is under `context/`) |

`IRIS_BRAIN` and `IRIS_BRAIN_DIR` (where the relay loads this from, default
`~/.local/share/iris-brain`) are the relay's own settings; see
[docs/voice-loop.md](../../docs/voice-loop.md#iris-brain).

### Measured

The local model through the model queue, on 2026-11-26 with the real prompt (about 4 KB of
system text): one cold call took 2.3 s, the next four 0.74 to 0.85 s, and each picked the
right skill and arguments (a lamp look, a track and artist, a 12 minute timer) or the agent or
a one-line answer. With the 1.0 s cap on the local model, a cold model therefore falls to the
agent once and the breaker skips it for a minute; the fast tier's keepalive keeps the same model
loaded. With the port closed the failure takes about 6 ms.

## Metrics

One line per request in the relay's journal:

```
brain: tier=<0|1|2> skill=<name|-> ms=<n> model=<name|->
```

Tier 0 is a local command (`skill` is the intent name); tier 1 a skill or a one-line answer
(`skill=-` for an answer; `ms` includes the skill's run); tier 2 the agent (`model` is the model
that said so, `-` when none answered). Count the requests that skipped the agent with
`journalctl --user -u iris-voice-relay | grep -c 'brain: tier=[01]'`.

## Hook in the relay

`Relay.try_brain` in the voice relay, after `try_local`, only with `IRIS_BRAIN=1` and the
brain installed. A thread calls `iris_brain.route(text, origin, focus, history, ...)`:

- a skill with `text` runs in the Local pattern: the reply is posted, said when `speak`, and
  remembered (`record_local`);
- a skill with an `intent` runs the relay's own handler;
- an `answer` is spoken;
- anything else, or any failure, starts the run the relay always started (the fast tier, then
  Hermes).

Open items in the hook, marked `TODO` in the relay:

- Work results: the relay on master has no work room, so a `work=True` result is spoken only.
  When the work room lands, post his words and the reply there and record the exchange as work.
- Focus: `Result.focus` and the `focus` argument are used where the relay has a `Focus` (the
  follow-up work); on a relay without it they are ignored.
- The history shown to the model should leave work exchanges out, as the fast tier's does,
  once the relay marks them.

## Infra alerts

No path into the "Homelab Alerts" room exists without a new secret: the alerts arrive in
Matrix from the Grafana alerting webhook relay, the only Matrix session is the Hermes
gateway's and its store is encrypted, and Grafana's own API needs a token. The skill therefore
reads through a reader with `latest(limit)` (the default reads `alerts.json`):

```json
{"generated_at": "2026-11-26T16:05:17Z",
 "alerts": [{"at": "2026-11-26T15:58:00Z", "state": "firing", "severity": "critical",
             "summary": "disk 91% on ubuntu-dev"}]}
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
skills can return is one the relay accepts. CI runs both.
