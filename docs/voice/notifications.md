# Notifications

`iris-notify` says things nobody asked for: the heads-up before a meeting, a thread that
finished in T3 Code, a new infrastructure alert, the evening wrap and the weekly summary. A
notice is **spoken** when he is home and **posted to Matrix** when he is away. It is one
short pass a minute (`iris-notify.timer` starts `iris-notify.service`, `Type=oneshot`, at
`Nice=15`, `CPUWeight=20`), stdlib Python only, in `services/iris-notify/`. `install.sh notify`
installs the program, its modules and the two units and enables nothing (see
[Turning it on](#turning-it-on)).

A Rust build of the same program can be installed beside it and is off until the unit is
pointed at it: [Rust program](../../services/iris-notify/README.md#rust-program).

## Where a notice goes

One function decides, `route` in `services/iris-notify/iris_notify_core.py`, in this order:

| # | Condition | Goes to |
|---|---|---|
| 1 | The notice is work content (see below) | The work room, or nowhere. Never spoken, never the personal room. |
| 2 | The kind is Matrix-only (`t3`, `wrap`, `weekly`) | The personal Matrix room |
| 3 | `IRIS_NOTIFY_SPEAK=0` | The personal Matrix room |
| 4 | Quiet hours (`IRIS_NOTIFY_QUIET_FROM` to `IRIS_NOTIFY_QUIET_TO`, 23:30 to 08:00) | The personal Matrix room |
| 5 | Presence `home` | Spoken |
| 6 | Presence `away` | The personal Matrix room |
| 7 | Presence `unknown`, and his voice or a command was seen in the last `IRIS_NOTIFY_UNKNOWN_VOICE_S` (2 hours) | Spoken |
| 8 | Presence `unknown` otherwise | The personal Matrix room |

Presence is `~/.local/share/iris/presence.json` (written by `iris-presence`): `state` and
`checked` decide the state, `last_voice` is the time his voice or a command was last seen. A
file that is missing, unreadable, or not re-checked for 6 hours counts as `unknown`, so a
dead presence timer neither keeps the room quiet nor claims he is home. Only the notice kinds
`meeting` and `alert` are speakable; results of long background work (T3 threads) and the two
summaries stay in Matrix and are never said out of the blue.

**Spoken notices** are an announcement file in the voice spool, the same
`{"announce": "<text>"}` file the morning brief and the background jobs write (it is written with
the morning brief's writer, `iris_morning.write_announce`, which publishes the file with a hard link
and never replaces one another writer made) (see
[The spool directory](data-flow.md#the-spool-directory)): the relay says it, opens the follow window and
posts it as `Iris: <text>` to the voice notes room. At most one announcement per
`IRIS_NOTIFY_SPEAK_GAP_S` (120 seconds). A burst is merged into one announcement of at most 300
characters, the relay's limit; what does not fit waits for the next gap. A notice held for more
than `IRIS_NOTIFY_HOLD_S` (10 minutes) is posted to Matrix instead. A notice is routed again on
every pass, so one held while he was home is posted if he has left by then.

**Matrix posts** go through `iris-matrix-send` only (never `hermes send`, see
[Matrix sends](matrix-sends.md#matrix-sends)), with the text on its standard input and never in an
argument, to the room in `~/.local/share/iris/voice-notes-room` (the
gateway's home room when the file is missing). A failed post stays in the outbox and is retried
on the next pass; one that keeps failing is given up after 6 hours.

**Work content.** A T3 thread of a work environment (the digest's `work` flag, or a work term in the project or thread title) is a work notice. The
terms are the relay's own, `iris_work` (the built-in terms and `context/work-terms.json`, whole words
only; see [Work room](work-room.md#work-room)), so a notice and a voice reply decide alike. It is posted to the
room whose id is in `~/.local/share/iris/work-room` (one line; nothing here creates the file,
whatever makes the work room writes it) and nowhere else: with no work-room file, an empty one, or one that names the voice notes room, it is
dropped and the journal says `work notice (t3) dropped: no work room`, without its title. The
calendar source reads the personal account only. Work threads are not counted in the wrap.

## Sources

Each source is a module of `services/iris-notify/` and has its own switch
(`IRIS_NOTIFY_MEETINGS`, `_T3`, `_WRAP`, `_WEEKLY`, `_ALERTS`, `_SPEAKER`, each `1` by default).

| Source | Module | When | Goes |
|---|---|---|---|
| Meeting heads-up | `iris_notify_meetings.py` | Once per event, `IRIS_NOTIFY_MEETING_MINUTES` (15) before it starts: "Standup starts in 15 minutes." | Spoken or Matrix |
| T3 finished | `iris_notify_t3.py` | A thread this program saw `running` is now `done` ("<project>: <title> finished"), `error` ("failed") or `waiting` ("needs an answer") | Matrix only |
| End-of-day wrap | `iris_notify_wrap.py` | Once a day at `IRIS_NOTIFY_WRAP_AT` (21:30), up to 3 hours late | Matrix only |
| Weekly summary | `iris_notify_weekly.py` | Once a week at `IRIS_NOTIFY_WEEKLY_AT` (`Sun 20:00`), up to 3 hours late | Matrix only |
| Infra alerts | `iris_notify_alerts.py` | A new `firing` alert in `alerts.jsonl` | Spoken or Matrix |
| Speaker silent | `iris_notify_speaker.py` | The desk speaker turns silent, and again when it is audible | Matrix only |

**Meetings.** The pass runs `iris-mail calendar upcoming --hours 2 --json --account personal`
(`IRIS_NOTIFY_CALENDAR_ACCOUNT`) at most every `IRIS_NOTIFY_CALENDAR_REFRESH_S` (300) seconds and
caches the events; each event that starts within the lead time becomes one notice, once (the state
file remembers it for a day). All-day events are skipped, and an event whose title iris-mail
withheld as sensitive is announced as "A meeting". An account that is not signed in, an iris-mail
without the calendar commands, or any other failure is silent: no notice, and one journal line per
day and kind (`the calendar account is not signed in: no meeting heads-ups`).

**T3.** The program reads `context/t3-digest.json` (written by the `t3-digest` job). It only
announces a thread it saw running, so the first start, or a thread that finished between two
digests, announces nothing. A thread that drops out of the digest window is forgotten without a
notice, and so is one that went idle or was stopped. A thread is announced once per update.

**Wrap and weekly.** Counts only, from the listener's and the relay's journals
(`journalctl --user -u iris-listen` and `-u iris-voice-relay`, filtered with `-g` so only the lines
that count are read). The wrap: wakes, commands (answered requests, split by path), Hermes runs,
failed runs, and the T3 threads that finished today. The weekly summary, "Iris this week": wakes
per day, false wakes (sessions dropped as background audio), the local, fast, lookup and Hermes
split, first-audio P50 and P95 per path, ASR retries and failed Hermes runs. The percentiles are
computed by `iris_latency.py` (the relay's `iris-latency`, installed beside the notifier as a
module), so there is one implementation of them in this repo; without that module the latency line
is left out. If a journal cannot be read the post says so instead of guessing.

**Speaker.** Every pass, `iris_notify_speaker.py` asks the reader the relay and `iris-deploy-check`
share (`iris_speaker.py`, installed beside the notifier): is the sink (`IRIS_SINK`, else the default
sink; a node name is looked up as the id `wpctl` needs) muted or under 5 %, is the card's playback
switch off, or is its volume at a minimum that is silence ([Operations](operations.md#troubleshooting)).
One of those makes one notice, `Speaker silent: <what is wrong>. Fix: <the one-line fix>`, and the
state `speaker.silent` in `notify-state.json` keeps the next pass from sending it again; when the
speaker is audible again one notice, `Speaker audible again.`, follows. A card with a bogus dB range
and no soft-mixer rule that is still audible (the sink at 100 %) is not silent: it makes one notice
worded as a risk, `Speaker at risk of going silent: <why>. Fix: <fix>` (state `speaker.risk`), and
never an "audible again". A pass that cannot tell (no
`wpctl`, no ALSA card, no `libasound`) changes nothing. It goes to Matrix only, because a silent
speaker cannot say it. It reads only: it never changes a volume or plays a sound.

**Alerts.** `iris_notify_alerts.py` reads `~/.local/share/iris/alerts.jsonl`, one line per message
of the "Homelab Alerts" room: `{"ts": ..., "room": "Homelab Alerts", "title": "...", "status":
"firing" or "resolved"}`, title and status only, no body and no secret. An alert is open from its
`firing` line until a later `resolved` line with the same title. The first read of an existing
file only learns what is open; after that each newly firing title is one notice, "Alert: <title>",
and an open title does not announce again.

The file is written by the **alerts-log** Hermes plugin (`hermes/plugins/alerts-log/`). It is a
`pre_gateway_dispatch` hook, which the gateway calls once for every incoming message before
authorisation; the hook records messages of the room named `IRIS_ALERTS_ROOM_NAME` (default
`Homelab Alerts`) or with an id in `IRIS_ALERTS_ROOMS`, and returns `None` for every message, so
it never answers, drops or changes one. `install.sh hermes-plugins` copies it to
`~/.hermes/plugins/alerts-log` but does **not enable** it: Hermes loads plugins when the gateway
starts, so enabling needs a `hermes-gateway` restart, which is his call. To turn it on: run
`hermes plugins enable alerts-log`, restart `hermes-gateway`, then post a test message in the room and read `iris-notify status`. Two things this has not been
checked against: the alert text format (the parser accepts `[FIRING:1] Name`, `[RESOLVED] Name`
and the usual emoji and markdown around them, and ignores a message that says neither), and
whether the Matrix adapter admits the room (a room it drops before dispatch, because it is not in
`MATRIX_ALLOWED_ROOMS`, never reaches the hook). Until the file exists the source does nothing and
`iris-notify status` says so.

## Commands

```
iris-notify status [--json]    what is on, presence, where a speakable notice would go now, what waits
iris-notify test KIND [--work] send one sample notice through the real routing (meeting, alert, t3, wrap, weekly, speaker)
iris-notify dry-run            a pass that writes nothing: what would be spoken or posted, plus the wrap
                               and the weekly summary as they read now
iris-notify tick               one pass (the timer runs this)
```

`dry-run` works on a copy of the state, so it never uses up a meeting or an alert, and prints
`would speak:` and `would post to the personal room:` instead of doing either. `test` is real: with
speaking on and him home it is spoken; use `IRIS_NOTIFY_SPEAK=0` to try the Matrix path.

## Turning it on

```
systemctl --user enable --now iris-notify.timer
iris-notify status
iris-notify dry-run
```

To bring it up quietly, put `IRIS_NOTIFY_SPEAK=0` in `~/.config/iris/env`: every notice is then a
Matrix post and nothing is spoken. Delete the line when the Matrix posts look right. The timer is
not persistent and starts no pass for the time it was off; a wrap or weekly summary that is more
than 3 hours late is skipped, so enabling the timer at night does not post a stale wrap.

## Settings

Every environment variable, with its default, is in [config/iris-notify.md](config/iris-notify.md).
They are read from the environment and then from `~/.config/iris/env`. `iris-notify` is run by
hand too (`status`, `dry-run`, `test`), which is why it reads that file itself as well as through
the unit's `EnvironmentFile=`.

State: `notify-state.json` in the data directory (mode 0600, written through a temporary file and
a rename, under a lock so two passes never interleave): per-source memory (the meetings announced,
the T3 threads seen running, the alerts open, the last wrap and weekly) and the outbox of notices
not delivered yet. `alerts.jsonl` is written by the plugin, not by the notifier. Nothing in either
file holds a message body or a secret.
