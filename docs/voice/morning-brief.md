# Morning brief

On weekdays at 09:00 (`iris-morning.timer`, `OnCalendar=Mon..Fri *-*-* 09:00:00`, not
persistent: a morning the box was off is skipped) `iris-morning` composes one announcement
and drops it into the spool, so the relay says it at once and posts it to the voice notes
room like any announcement (the announce file is described under
[Background jobs](background-jobs.md#background-jobs)):

    Good morning. It is Wednesday, the 22nd of October. In Greenwich it is 24 degrees and
    partly cloudy now, with a high of 30 and a 40 percent chance of rain.

No fillers: a part without details is left out. The weather sentence needs
`IRIS_WEATHER_LATLON` and `IRIS_PLACE`, which the relay and the brief both read from
`~/.config/iris/env` (`EnvironmentFile=` in their units; the template is
`deploy/voice/iris.env.example`); the rain clause appears from a 20 percent chance.
Without a place there is no weather sentence, and a failed fetch is logged
(`weather unavailable: ...`) and skipped. The day's schedule ("Today: 10:00 standup,
14:30 dentist.") is said only once a calendar is connected and the day has entries;
until then the brief ends with the weather. The text stays under the relay's
announcement limit (300 characters): the schedule is dropped first, then the weather.
`iris-morning --dry-run` prints today's brief without writing it, and
`iris-morning --date 2026-10-22` composes for another day. Enable with
`systemctl --user enable --now iris-morning.timer`; `systemctl --user list-timers
iris-morning.timer` shows the next run. The weather code is shared with the fast tier
(`services/iris-voice-relay/iris_weather.py`).

While `iris-presence` says he is away (see [Presence](presence.md#presence)) the brief is not
spoken: `iris-morning` sends the same text to the owner target (`IRIS_OWNER_TARGET`, default `push`: his phone) through
`iris-matrix-send` (the text on its stdin; with `IRIS_OWNER_TARGET=matrix` it goes to the voice notes room, else the home room) and writes nothing to the spool; the spool file it writes
when he is home is still published with a hard link, as before. A failed send is logged and the unit
exits 1; nothing is spoken either way. With the state `home` or `unknown`, no
`presence.json`, an unreadable one, or an `away` that was last checked more than 6 hours
ago (the timer is dead), the brief is spoken as above.
