---
name: iris-setup-notifications
description: Sets up the proactive notices (meeting heads-up, finished T3 threads, infrastructure alerts, the evening wrap, the weekly summary) and the weekday morning brief. Use when the person wants Iris to tell them things nobody asked for, quietly on their owner channel first.
---
# Proactive notices and the morning brief

Two small programs that speak or post on their own. `iris-notify` runs one short pass a minute (`iris-notify.timer` starts `iris-notify.service`) and says things nobody asked for: the heads-up before a meeting, a thread that finished in T3 Code, a new infrastructure alert, the evening wrap and the weekly summary. `iris-morning` (`iris-morning.timer`) composes a short "Good morning" announcement on weekdays at 09:00 with the date and the weather. A notice is **spoken** (an announcement file in the voice spool, which the relay says and posts) when the owner is home and **sent to the owner target** when away or at night; some kinds are never spoken. The owner target is the owner channel, `IRIS_OWNER_TARGET` in `~/.config/iris/env`, set during setup in `iris-setup-site`: `matrix` by default (the voice notes room, else the home room), `push` for the Hermes Mobile app, or another gateway platform such as `telegram` or `telegram:<chat_id>`; when a channel other than Matrix cannot be reached for certain, the outbox falls back to the Matrix home room by itself. When this part is done the person gets these on that channel and, if they choose, spoken. It needs the core: the Matrix pieces (`iris-matrix-send` and the running gateway from `iris-setup-hermes`, the voice notes room from `iris-setup-matrix`), the place from `iris-setup-site` for the morning brief's weather, and, for anything spoken and for `iris-morning`, the voice loop from `iris-setup-voice`. It owns the `alerts-log` Hermes plugin (step 7), with the one gateway restart that needs. Presence (`iris-setup-presence`) is optional but decides home or away; without it a notice is spoken only when the owner's voice was seen in the last 2 hours, and sent to the owner target otherwise.

Follow the ground rules in `skills/iris-setup/RULES.md`.

Each notice kind depends on something different, so ask and set up only what the person has:

| Kind | What it says | Where it goes | Depends on |
|---|---|---|---|
| Meeting heads-up | "Standup starts in 15 minutes." | Spoken or app | The command `iris-mail calendar upcoming` (Google Calendar access for the account `personal`). **That command does not exist in this repo's `iris-mail`, see below.** |
| T3 finished | "<project>: <title> finished", "failed" or "needs an answer" | App only | T3 Code and the `t3-digest` job (writes `~/.local/share/iris/context/t3-digest.json`), set up by the T3 setup skills |
| Evening wrap | Counts of the day: wakes, commands, Hermes runs, failures | App only | Nothing external: it reads the user journals of `iris-listen` and `iris-voice-relay` |
| Weekly summary | "Iris this week": wakes per day, false wakes, path split, latency, failures | App only | The same journals |
| Infra alerts | "Alert: <title>" for each newly firing alert | Spoken or app | The `alerts-log` Hermes plugin enabled, and a Matrix room that carries the alerts (default room name `Homelab Alerts`) |
| Morning brief | "Good morning. It is Wednesday, the 22nd of October. In <place> it is 24 degrees and partly cloudy now, with a high of 30." | Spoken (home) or app (away) | `IRIS_WEATHER_LATLON` and `IRIS_PLACE`; the relay installed; the weather is fetched from Open-Meteo (no key) |

"App" in the table is the owner target, the owner channel (Matrix by default). Work notices (T3 threads of a work environment) never go there: they go to the work room.

**Optional: another owner channel.** `iris-setup-site` asks where notices should go and sets `IRIS_OWNER_TARGET`. With the Hermes Mobile app (`push`) notices arrive once the app is connected to the gateway and notifications are set up in it (Settings, Notifications, Instances, Set up notifications); follow Hermes's own "Hermes Mobile" guide instead of repeating it here. Until then every notice falls back to the Matrix home room. `iris-matrix-send --ping -t "$IRIS_OWNER_TARGET"` prints `ready` when that channel can send now, and `ready` plus a `fell back to Matrix:` line when only Matrix can (`docs/voice/matrix-sends.md`).

**The meeting heads-up cannot work from this repo as it stands.** `services/iris-notify/iris_notify_meetings.py` runs `iris-mail calendar upcoming --hours 2 --json --account personal`, and the `iris-mail` in `hermes/jobs/iris-mail/` has no `calendar` command (its commands are `gmail`, `proton`, `fetch`, `digest`, `todos`, `drain-queue`, `serve-queue`, `queue`; `iris-mail calendar --help` fails with `invalid choice: 'calendar'`). The source treats that as "not signed in": it says nothing and writes one journal line a day. Google Calendar access itself exists separately as `iris-google` (`deploy/voice/install.sh google`, `services/iris-google/README.md`), but `iris-notify` does not call it. Tell the person that meeting heads-ups are not available yet and why; do not try to wire it up. The morning brief's day schedule is likewise not wired: `iris_morning.py` builds the brief from the date and the weather only (the schedule line exists in code but nothing passes it entries).

## Ask the person

Ask all of these in one round.

1. **Quiet or spoken?** Everything starts as notices on the owner channel only (nothing spoken) so they can judge the notices first; this is what the component's own next steps suggest ("Matrix-only first": not spoken). Ask whether they want spoken ones from the start instead. Spoken notices only happen when the owner is home, outside quiet hours (23:30 to 08:00), and only the kinds meeting and alert are ever spoken.
2. **Do they want the morning brief at all?** Weekdays at 09:00 local time, spoken when home, sent to the owner target (the owner channel) when away. If not, skip step 5. Its weather uses the place `iris-setup-site` set; nothing about the place is asked here.
3. **An alerts room?** Is there a Matrix room where their monitoring posts alerts (messages like `[FIRING:1] DiskFull` and `[RESOLVED] DiskFull`)? If yes: the room's id (`!...:example.org`) or exact name (the plugin watches `Homelab Alerts` by default), and a yes to admitting that room to Hermes (step 7: Hermes then reads it and answers there when mentioned) and to one Hermes gateway restart at the end of this skill. If no, skip alerts.

The test notice in step 9 goes to the owner target (their owner channel, or the Matrix home room as the fallback); tell them it will come, it is not a question. Nothing here is a secret. `IRIS_NOTIFY_SPEAK` goes into `~/.config/iris/env` (mode 0600); the alerts-room settings go into `~/.hermes/.env` (step 7).

## Needs root

Nothing.

## Check first

```
ls -l ~/.local/bin/iris-notify ~/.local/bin/iris-morning ~/.local/bin/iris-matrix-send
ls ~/.config/systemd/user/iris-notify.service ~/.config/systemd/user/iris-notify.timer ~/.config/systemd/user/iris-morning.service ~/.config/systemd/user/iris-morning.timer
```
A missing file means the component is not installed: `iris-notify` and its units come from `notify`, `iris-morning` and its units from `relay`, `iris-matrix-send` from `hermes-plugins`.

```
systemctl --user is-enabled iris-notify.timer iris-morning.timer
systemctl --user list-timers iris-notify.timer iris-morning.timer --no-pager
grep -E '^(IRIS_NOTIFY[A-Z_]*|IRIS_PLACE|IRIS_WEATHER_LATLON)=' ~/.config/iris/env
iris-notify status
```
Good (already done): `enabled` twice (or only the ones they chose), a next run for each timer, the settings present (do not print other lines of the file), and `iris-notify status` printing `iris-notify: on, ...`. `iris-notify status` shows what is on (`speaking on` or `speaking off`), the presence it sees, where a speakable notice would go now, and one line per source. It reads files only. A line `alerts on  no alerts.jsonl (the alerts-log plugin is not installed)` means the alerts plugin is not recording; `work room: none` is normal unless the person has a work room.

```
ls -l ~/.local/share/iris/voice-notes-room ~/.local/share/iris/presence.json
```
`voice-notes-room` (one line, the room id) is where the relay posts what it speaks, and where owner notices go only when `IRIS_OWNER_TARGET=matrix`; without it those go to the gateway's home room. `presence.json` exists once the presence part runs.

**The default speaks.** In the code, `IRIS_NOTIFY_SPEAK` defaults to `1` (`docs/voice/config/iris-notify.md`), and `deploy/voice/iris.env.example` says so: its `#IRIS_NOTIFY_SPEAK=0` line is commented out, like every line of the template, so a file made from the template keeps notices spoken. Therefore this skill sets `IRIS_NOTIFY_SPEAK` **before** the timer is enabled (step 2). If `iris-notify status` already says `speaking on` and the person did not choose that, set it to `0` first.

## Steps

1. **Install the components.** From the checkout (clean `master`, see RULES.md):
   ```
   deploy/voice/install.sh --dry-run notify
   deploy/voice/install.sh notify
   ```
   Good: `+ install ...` (dry run) or `installed` or `unchanged` (real run) for `~/.local/bin/iris-notify`, its modules (`iris_notify_*.py`, `iris_morning.py`, `iris_weather.py`, `iris_work.py`, `iris_latency.py`) and `iris-notify.service` and `iris-notify.timer`, then `systemctl --user daemon-reload` when a unit changed. Nothing is enabled or started. For the morning brief, `iris-morning` and its two units come from the `relay` component (`iris-setup-voice`); if the files from Check first are missing, finish the core first. `iris-matrix-send` comes from `iris-setup-hermes` (step 7). Component sources: `deploy/voice/components/notify.sh` and `deploy/voice/components/relay.sh`.

2. **Write the setting.** Set `IRIS_NOTIFY_SPEAK` in `~/.config/iris/env` with the helper `iris_env_set` from `iris-setup-site` (section "The helper"; paste its definition into the same shell call). `0` keeps every notice out of the speaker (they go to the owner target); `1` only when the person chose spoken notices in question 1:
   ```
   iris_env_set IRIS_NOTIFY_SPEAK 0
   ```
   If it answers `already holds another value`, the person chose before: ask before passing `replace`. The notifier reads this file itself every run (and the units load it through `EnvironmentFile=`), so no restart is needed for `iris-notify` or `iris-morning`. The place for the morning brief (`IRIS_WEATHER_LATLON`, `IRIS_PLACE`) belongs to `iris-setup-site`. Optional settings, with their defaults, only if the person asks to change them (set the same way): `IRIS_NOTIFY_MEETING_MINUTES` (15), `IRIS_NOTIFY_WRAP_AT` (`21:30`), `IRIS_NOTIFY_WEEKLY_AT` (`Sun 20:00`), `IRIS_NOTIFY_QUIET_FROM` and `IRIS_NOTIFY_QUIET_TO` (`23:30`, `08:00`), `IRIS_NOTIFY_SPEAK_GAP_S` (120), `IRIS_NOTIFY_HOLD_S` (600), `IRIS_NOTIFY_UNKNOWN_VOICE_S` (7200), and one switch per source, each `1` by default: `IRIS_NOTIFY_MEETINGS`, `IRIS_NOTIFY_T3`, `IRIS_NOTIFY_WRAP`, `IRIS_NOTIFY_WEEKLY`, `IRIS_NOTIFY_ALERTS` (set one to `0` to turn that source off); `IRIS_NOTIFY=0` switches the whole thing off. A bad value falls back to the default. The full list is in `docs/voice/config/iris-notify.md`.

3. **See what a pass would do, writing nothing.**
   ```
   iris-notify status
   iris-notify dry-run
   ```
   `status` should say `iris-notify: on, speaking off` and show where a speakable notice would go (`matrix`, the name of the non-spoken route; the owner target decides which channel). `dry-run` runs a pass on a copy of the state, so it uses up no meeting and no alert, and prints `would speak:` and `would post to the personal room:` (the owner target, whichever it is) instead of doing either, followed by the wrap and the weekly summary as they read now. On a machine without the calendar command it also prints `iris-mail calendar upcoming failed: no new meeting heads-ups`; that is expected (see above). A `would post` line for the wrap appears when the clock is between the wrap time (21:30) and 3 hours after it and none was sent yet: enabling the timer in that window posts one wrap at once; a wrap or weekly summary more than 3 hours late is skipped.

4. **Enable the notifier.** Once:
   ```
   systemctl --user enable --now iris-notify.timer
   ```
   Good: `Created symlink`, and `systemctl --user list-timers iris-notify.timer --no-pager` shows a next run within a minute. The timer is not persistent and starts no pass for the time it was off. If you ever change a schedule in a unit file, run only `systemctl --user daemon-reload`; never restart a timer to apply it (restarting a timer runs it at once to catch up).

5. **The morning brief, if wanted.** Preview it without writing it. A hand run of `iris-morning` does **not** read `~/.config/iris/env` (only the unit does, through `EnvironmentFile=`), so load the file into a subshell first:
   ```
   ( set -a; . ~/.config/iris/env; set +a; iris-morning --dry-run )
   ```
   Good: a text such as `Good morning. It is Saturday, the 5th of December. In Greenwich it is 8 degrees and mostly clear now, with a high of 10.` (checked on a machine with a test place; the rain clause appears from a 20 percent chance). Without a place it is only `Good morning. It is <day>, the <date>.`; a failed fetch is logged as `weather unavailable: ...` and skipped. If the owner is away, a second line says `away: this would be sent to the owner target and not spoken`. `iris-morning --date YYYY-MM-DD` composes for another day (the weather is still today's). Then enable it:
   ```
   systemctl --user enable --now iris-morning.timer
   systemctl --user list-timers iris-morning.timer --no-pager
   ```
   It fires Mon to Fri at 09:00 local time and is not persistent: a morning the box was off is skipped, and enabling it after 09:00 runs nothing until the next weekday. Do not restart it; after any change of schedule use only `systemctl --user daemon-reload`.

6. **T3 notices** need no step here beyond the T3 setup skills: `iris-notify` only announces a thread it saw `running` turn `done`, `error` or `waiting` in `context/t3-digest.json`, so the first start announces nothing. Work threads never go to the personal room: they go to the room whose id is in `~/.local/share/iris/work-room` (one line) or are dropped, and the journal says `work notice (t3) dropped: no work room` without the title.

7. **Alerts, only if the person has an alerts room** (question 3). This skill owns the `alerts-log` plugin. The plugin was copied by `iris-setup-hermes` (step 7, `hermes-plugins`); check with `ls ~/.hermes/plugins/alerts-log/plugin.yaml`. Do every change of this step first, then restart the gateway once at its end.

   a. Enable the plugin:
   ```
   hermes plugins enable alerts-log --no-allow-tool-override
   ```
   b. Name the room. The plugin records the room whose id is listed in `IRIS_ALERTS_ROOMS` (comma separated) or whose name is `IRIS_ALERTS_ROOM_NAME` (default `Homelab Alerts`), read from the gateway's environment (`hermes/plugins/alerts-log/__init__.py`). The repo does not say which file feeds that environment; Hermes loads `~/.hermes/.env` into its process environment (seen in Hermes's own env loader, `v0.23.6`), so that file is the place: this is read, not run, and says so in the report. An id is safer than a name (two rooms can share a name). Add the line only when it is not there, without printing the file:
   ```
   grep -q '^IRIS_ALERTS_ROOMS=' ~/.hermes/.env || printf 'IRIS_ALERTS_ROOMS=%s\n' '!alerts-room-id:example.org' >> ~/.hermes/.env
   ```
   (Or `IRIS_ALERTS_ROOM_NAME=<exact name>` the same way, when the person gave only a name.)
   c. Admit the room, only with the person's yes from question 3. Hermes's Matrix adapter drops a message from a room that is not in `MATRIX_ALLOWED_ROOMS` before any plugin sees it, so the room id must be added there (not to `MATRIX_FREE_RESPONSE_ROOMS`: Hermes should not answer every alert). This changes which rooms the agent listens to. Use the room-admitting snippet of `iris-setup-matrix` step 5 with the alerts room id and only the name `MATRIX_ALLOWED_ROOMS` in its loop (it backs the file up, keeps the ids already there and prints only counts). Iris's account must also be a member of the room to see its messages: the person invites her from their client. Whether the gateway accepts that invite by itself was not checked here: if no `alerts.jsonl` appears after the test below, ask the person whether Iris shows as joined in that room.
   d. Restart the gateway once: `systemctl --user restart hermes-gateway`.

   Two things the repo itself says were never checked: the plugin parses `[FIRING:1] Name` and `[RESOLVED] Name` with the usual emoji and markdown around them and ignores any other message; and a room the adapter drops never reaches the plugin.
   After the restart, ask the person to post a test message such as `[FIRING:1] SetupTest` in the room, then check:
   ```
   ls -l ~/.local/share/iris/alerts.jsonl
   iris-notify status
   ```
   Good: the file exists (mode 0600) and the `alerts` line of `status` no longer says the plugin is not installed. The first read of an existing file only learns what is open; after that each newly firing title is one notice, and an open title does not announce again. Ask the person to post `[RESOLVED] SetupTest` afterwards.

8. **To turn speaking on later** (only when the person says so):
   ```
   iris_env_set IRIS_NOTIFY_SPEAK 1 replace
   iris-notify status
   ```
   (the helper from `iris-setup-site`, as in step 2; `replace` because the line holds `0`, and the person's request is the yes). `status` should say `speaking on` and show where a speakable notice would go now (`spoken` when presence is `home` and it is outside quiet hours, `matrix` otherwise: the owner target). Nothing is restarted. Only meetings and alerts are ever spoken; T3 results, the wrap and the weekly summary always go to the owner target. At most one announcement is spoken per 120 seconds, a burst is merged into one of at most 300 characters, and a notice held for more than 10 minutes is sent to the owner target instead.

9. **One end-to-end check**, after telling the person a sample will appear. This sends one sample to the owner target (the owner channel: the voice notes room, else the home room, with the default `matrix`; the chosen app or platform otherwise, and the Matrix home room when that channel cannot send), through the real routing:
   ```
   iris-notify test wrap
   iris-notify status
   ```
   Good: `test` prints `wrap: matrix (Matrix-only kind)` (`matrix` is the route's name for "not spoken"; a failed send prints `wrap: retry (the Matrix post failed)` instead), the person sees the sample on their owner channel (a send that fell back arrives in the Matrix home room, and the command still exits 0; `iris-matrix-send --ping -t "$IRIS_OWNER_TARGET"` says which), and `status` shows `waiting to be delivered: 0`. A post that failed stays in the outbox, is retried on the next pass and is given up after 6 hours; `waiting to be delivered: 1` that does not clear means the post is failing (see "When it goes wrong"). Do **not** run `iris-notify test meeting` or `test alert` with speaking on and the owner home: `test` is real and would be spoken. With `IRIS_NOTIFY_SPEAK=0` they go to the owner target.

## Verify

```
systemctl --user is-active iris-notify.timer
iris-notify status
iris-notify dry-run
systemctl --user list-timers iris-notify.timer iris-morning.timer --no-pager
( set -a; . ~/.config/iris/env; set +a; iris-morning --dry-run )
```
Done when: the notify timer is `active` with a next run; `status` shows `on, speaking off` (or `speaking on` when the person chose it) and a line per source; `dry-run` exits 0 and prints previews, without a traceback; the morning timer (if wanted) has a next run on a weekday at 09:00 and the dry run prints a brief with the weather sentence; the check of step 9 shows the sample on the owner channel, or in the Matrix home room when it fell back (this one rests on the person seeing it). Wait one or two minutes, then `journalctl --user -u iris-notify -n 20 --no-pager` has no repeated errors.

## Tell the person

- What works: Iris sends to the owner target (the owner channel; Matrix by default, the Matrix home room when the chosen channel cannot send) the evening wrap (21:30, up to 3 hours late) and a weekly summary (Sunday 20:00), tells them when a T3 thread finishes, fails or needs an answer, and sends new infrastructure alerts if an alerts room is set up. Nothing is spoken: every notice goes to the owner target until they say so. The morning brief comes on weekdays at 09:00 (spoken when home, sent to the owner target when away) if they chose it. They arrive where `iris-setup-site` pointed the owner channel; for the app, it must be connected to the gateway with notifications set up (Hermes's "Hermes Mobile" guide); to move them, change `IRIS_OWNER_TARGET`.
- Not available: the meeting heads-up (needs an `iris-mail calendar` command that this repo does not have), and the day's schedule in the morning brief.
- How to turn speaking on: tell you, and you set `IRIS_NOTIFY_SPEAK=1`; quiet hours are 23:30 to 08:00 and when they are away everything is sent to the owner target instead.
- What was skipped and why: sources whose dependency is missing (no T3, no alerts room, no place), and the alerts plugin if they said no to admitting the room or to the gateway restart. That the alerts settings in `~/.hermes/.env` rest on reading Hermes's env loader, not on a test.

## When it goes wrong

- **`iris-notify: ...` prints but nothing arrives.** Read `journalctl --user -u iris-notify -n 30 --no-pager` and `iris-notify status`. `waiting to be delivered: N` means sends are failing: the path needs `iris-matrix-send` and a running Hermes gateway (`iris-matrix-send --ping -t "$IRIS_OWNER_TARGET"` posts nothing and says whether that channel or the Matrix fallback could send; `iris-matrix-send -t "$IRIS_OWNER_TARGET" "test"` is a real send, use it only with the person's yes). A send to another channel that cannot go out falls back to the Matrix home room (stderr `fell back to Matrix: <reason>`, exit 0), so nothing arriving on the chosen channel while the Matrix home room gets the notices means that channel is not connected (for the app: not paired or the connector plugin is missing). Never use `hermes send` for this.
- **Everything is spoken on the first day.** The default is speaking on, and every line of `iris.env.example` is commented out. Set `IRIS_NOTIFY_SPEAK` to `0` (step 2).
- **A notice is not spoken though speaking is on.** The route decides: work content goes to the work room only; the kinds T3, wrap and weekly are never spoken; quiet hours; presence `away`; presence `unknown` with no voice in the last 2 hours; a file `presence.json` that is missing or not re-checked for 6 hours counts as `unknown`. `iris-notify status` prints where a speakable notice goes now and why.
- **No meeting heads-ups.** Expected today: `iris-mail` has no `calendar` command, so the journal says once a day `the calendar account is not signed in: no meeting heads-ups` or `iris-mail calendar upcoming failed: no new meeting heads-ups`. Nothing to fix in the setup.
- **`alerts on  no alerts.jsonl`.** The `alerts-log` plugin is not installed or not enabled, the gateway was not restarted, the room's name differs from `IRIS_ALERTS_ROOM_NAME`, or Hermes's Matrix adapter does not admit the room. The room never reaching the plugin is a case the repo documents but has not tested.
- **The morning brief has no weather.** `IRIS_WEATHER_LATLON` or `IRIS_PLACE` is missing from `~/.config/iris/env` (`iris-setup-site` step 4); or the hand-run did not load the file (use the subshell in step 5); or the fetch failed (`weather unavailable: ...` in the journal).
- **The morning brief did not run.** The timer is not persistent: a morning the box was off, or enabled after 09:00, is skipped. `systemctl --user list-timers iris-morning.timer` shows the next run. If the owner is away the brief goes to the owner target and nothing is spoken; a failed send exits 1 and the journal says `away: the send failed; nothing was spoken either`.
- **A stale wrap or weekly summary at enable time.** One at most; the timer skips one more than 3 hours late.
- **A timer fires at once after a change.** Someone restarted it. After changing when a timer fires, `systemctl --user daemon-reload` is enough.
