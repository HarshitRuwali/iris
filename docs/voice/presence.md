# Presence

`iris-presence` decides by itself whether he is home, so that nothing greets an empty room
for a week and nothing needs switching on his return. `iris-presence.timer` runs
`iris-presence tick` 2 minutes after each run ends (Nice 10, CPU and IO weight 20, not
persistent) and writes `~/.local/share/iris/presence.json` (mode 0600, through a temporary
file and a rename): `state` (`home`, `away` or `unknown`), `since`, `reason`,
`last_seen_lan`, `last_voice` (epoch seconds), `checked`, the phone's LAN address and Wi-Fi
address (`phone_lan_ip`, `phone_lan_mac`, see Signals), the automatic decision
(`auto_state`), the override and the counters the rules need. One log line per change goes
to the journal: `journalctl --user -u iris-presence`.

**Signals.** `tailscale ping -c 3 my-phone` shows the path of each pong. A pong via an
address in the home LAN (`IRIS_PRESENCE_LAN`, default `192.168.0.0/24`) is `lan`; any one
such pong in the run counts, because the first pong of a run usually goes through DERP
while the direct path is found. A pong only via DERP or another address (mobile IPv6, any
other network) is `off`. No pong is `unseen`; an iPhone that sleeps may not answer. A
failure to read at all (`tailscale` missing or not answering, or no pong while this box's own
tailscale is not running) is `error`. The voice signal is the newest of three times: the
newest `ms` in `~/.local/share/iris/corpus/index.jsonl` (`iris-corpus` appends to it each time
it keeps his speaker-verified voice, but only stretches of 1.5 s or more that match the
voiceprint, so short commands rarely count), the newest relay `local <intent> (` line (a local
command ran) and the newest listener `SHADOW name wake` line (her name, not a sound-alike),
both read from the user journal for the last 12 hours.

**Wi-Fi address (a second way to see the phone at home).** A sleeping iPhone may not answer
`tailscale ping`, but its Wi-Fi chip still answers the router and ARP. Whenever the ping
shows the phone on the LAN, `iris-presence` reads the LAN address from the pong (`via
192.168.0.14:41641`), looks it up with `ip -s neigh show <address>` and stores both in
`presence.json` (`phone_lan_ip`, `phone_lan_mac`). An iPhone uses one fixed private
address per Wi-Fi network, so the MAC identifies it. The default gateway's MAC is never
learned (a router that answers for every address would keep the state `home` for good). On a
tick where the ping does not show the phone on the LAN (`off`, `unseen` or `error`) and a MAC
is stored:

1. `ip -s neigh show` is read (the whole table, read-only) and the MAC is looked up at any
   address, because the DHCP lease may have changed;
2. one `ping -c 1 -W 1` goes to the stored address and one to the address the table shows
   for the MAC when that differs (two at most, IPv4 in the home LAN only), which makes the
   kernel ask for the address again; the ping itself may go unanswered, the point is the ARP
   exchange; an entry still in DELAY or PROBE is waited for, 10 seconds at most;
3. an entry for the MAC that is `REACHABLE`, or `STALE` and confirmed in the last 5 minutes
   (the `used` field of `ip -s`, second number), makes the signal `neigh`: the phone is on
   the LAN. `FAILED`, `INCOMPLETE`, a probe that did not finish and an older `STALE` entry
   count for nothing.

`neigh` is treated exactly like a pong on the LAN (`home` at once, away clock cleared,
`last_seen_lan` updated), with the reason "phone's Wi-Fi address answered on the home LAN".
It only adds evidence for home: it never produces `off`, `unseen` or `away`. Both commands run
as the normal user, no `sudo`: `ping` works unprivileged here, while `arping` needs root and
is not used. Nothing is looked up until a first pong on the LAN has taught the MAC.

**Rules.** The state keeps its last value unless one of these applies:

| Signals | Result |
|---|---|
| phone `lan` or `neigh`, or his voice kept in the last 10 minutes | `home` at once, and the away clock is cleared |
| phone `off` or `unseen` without a break for 3 hours, and no voice for 3 hours | `away` |
| phone `off` or `unseen` for less, or a voice less than 3 hours old | the last state (`unknown` before the first decision) |
| `error` | the last state; the stretch it covers is not counted toward the 3 hours |

A gap of more than 10 minutes between two ticks (the box was off) is not counted either, so
a reboot never turns into an absence.

**Override.** `iris-presence away [--until DATE | --for N days]` wins over the signals until
it expires: `--until` takes `YYYY-MM-DD` or `YYYY-MM-DD HH:MM` (a bare date is the start of
that day), a weekday name (the next one) or `tomorrow`; `--for 7 days` counts from now; with
neither it lasts until `iris-presence home` or `iris-presence auto`. The signals keep being
read underneath, so when it expires the state is what they say. Coming home ends an
override too, once there was an absence: after the signals have said `away` under it (the
phone off the LAN for the 3 hours), the phone answering on the LAN again clears it, the
state is `home` and the arrival actions run. A phone that never left the LAN does not end
it, and neither does a voice in the room (it may not be the owner's). `iris-presence home` ("I'm back") clears the
override and sets `home` now; the normal rules apply again from the next tick, so it takes 3
hours off the LAN to turn `away` again. `iris-presence auto` clears the override and decides
from the signals. `iris-presence status` prints the state, since when, the reason, the
override and the last sightings (`--json` prints the file); `iris-presence tick --dry-run`
decides and prints without writing or acting. Hermes does the same by voice or Matrix through the skill
`hermes/skills/iris-presence/SKILL.md` ("I'm away until Tuesday", "I'm back"); it just runs
this command.

**Actions on a change.** They run once, after the new state is written, from `home` or
`unknown` to `away`, and from `away` to `home` (the first `home` after `unknown` does
nothing):

| Change | Lamp (`IRIS_PRESENCE_LAMP`, on) | Matrix line (`IRIS_PRESENCE_MATRIX`, on) |
|---|---|---|
| to `away` | `iris-lamp off` | "Away mode on: no spoken briefs, lamp off; say 'I'm back' or come home to end it." For an override with a date it names the date. |
| to `home` | `iris-lamp preset default` after sunset or before sunrise | "Welcome back: spoken briefs are on again", with ", lamp on" when it switched the lamp |

Nothing is spoken on arrival; `IRIS_PRESENCE_GREET=1` makes the spool say "Welcome back."
The line goes to the voice notes room (else the home room) through `iris-matrix-send` (the text on its stdin, never in an argument), never
`hermes send`. Sunset and sunrise are computed for `IRIS_WEATHER_LATLON` (the sunrise
equation, good to about a minute); without it, or in polar day or night, "dark" means 18:00
to 06:30 on the clock. A failed lamp or Matrix call is logged and not retried.

**Speech collector pause (optional, off).** `IRIS_PRESENCE_PAUSE_CORPUS=1` creates
`~/.config/iris/corpus-paused` (`CORPUS_PAUSE_FILE`), the file `iris-corpus` already honours,
when the state becomes `away`, since no one is talking, and removes it on the way back. It
creates the file only if it was not there, and removes only a file it created, so a pause he
set himself stays. The pause also stops the voice signal; the phone alone then brings `home`.

**Settings** are read from the environment, then from `~/.config/iris/env`
(`deploy/voice/iris.env.example` lists them): `IRIS_PRESENCE_PHONE` (required, no default: the phone's tailnet name, for example `my-phone`),
`IRIS_PRESENCE_LAN`, `IRIS_PRESENCE_LAMP`, `IRIS_PRESENCE_MATRIX`, `IRIS_PRESENCE_GREET`,
`IRIS_PRESENCE_PAUSE_CORPUS`, `IRIS_WEATHER_LATLON`. The commands can be pointed elsewhere
with `IRIS_PRESENCE_TAILSCALE`, `IRIS_PRESENCE_LAMP_BIN`, `IRIS_PRESENCE_JOURNALCTL` and
`IRIS_MATRIX_SEND`, the corpus index with `IRIS_PRESENCE_CORPUS_INDEX`, and the Wi-Fi address
lookups with `IRIS_PRESENCE_IP` (`ip`) and `IRIS_PRESENCE_PING` (`ping`).

**Install.** `deploy/voice/install.sh presence` installs `iris-presence`, the modules it loads
from beside itself (`iris_morning.py`, `iris_weather.py`: it writes its spool announcements with
the morning brief's writer), the unit and the timer, and `deploy/voice/install.sh hermes-skills`
installs the skill; neither enables anything. Turn it on with
`systemctl --user enable --now iris-presence.timer`, then `iris-presence status`. The timer is
new, so there is no catch-up to worry about.

**Limits.** The phone is the only location signal. A phone that is asleep at home may not
answer the ping (not measured); the Wi-Fi address signal covers that once a pong on the LAN
has taught the MAC (`iris-presence status` says whether it is learned). It does not help
when: the MAC was never learned (the first pong on the LAN is needed); the owner turns on
"Rotate Wi-Fi address" for the network, which makes the stored MAC useless until the next
pong on the LAN teaches the new one; the phone's Wi-Fi is off or the access point isolates
clients; or the router answers ARP for devices that left (proxy ARP; a MAC found on the
gateway is never learned, but a router that answers for the phone only cannot be told apart).
A DHCP change is handled, the MAC is looked up at any address. A stale entry confirmed within 5
minutes counts, so leaving the LAN can show as `home` for up to 5 minutes longer, small
next to the 3 hours. Without either signal, a night with no voice and no pong for 3 hours reads as
`away` until the phone or his voice is seen again, which then says `home` at once (the Matrix
lines make it visible). The voice signal needs the speech collector or the voice loop
running. Nothing here
knows where he is, only whether the phone is on the home LAN.
