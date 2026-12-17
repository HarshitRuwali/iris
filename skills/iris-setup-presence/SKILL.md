---
name: iris-setup-presence
description: Sets up home or away detection from the person's phone on Tailscale (iris-presence), so Iris stops greeting an empty room and acts when they leave or arrive. Use when the person has Tailscale on the box and on their phone and wants that.
---
# Home or away (presence)

`iris-presence` decides by itself whether the owner is home, away or unknown, and writes the decision to a file that other parts read: the morning brief is sent to the owner target instead of spoken while away, the notices of `iris-notify` are sent there instead of spoken, the lamp is switched off when they leave, and put on at sunset when they are home or when they come home after dark, and a line to the owner target says what changed (the owner channel, `IRIS_OWNER_TARGET`, set during setup in `iris-setup-site`: Matrix by default, the voice notes room, else the home room; the Hermes Mobile app or another platform if they chose one, with the Matrix home room as the fallback when it cannot send). It runs every 2 minutes from a user timer. When this part is done, `iris-presence status` says `home` while the phone is on the home network, and the person can tell Iris "I'm away until Tuesday" or "I'm back" (the Hermes skill `iris-presence`). It is optional: nothing else needs it, and everything that reads the decision treats a missing one as "unknown". The lamp actions need the lamp part (`iris-setup-lamp`), the owner line needs `iris-matrix-send` (from `iris-setup-hermes`) and, for the fallback, the Matrix home room from `iris-setup-matrix`, and the sunset lamp needs the place from `iris-setup-site` (`IRIS_WEATHER_LATLON`; without it the lamp is not switched at sunset); none of them is required for the decision itself.

Follow the ground rules in `skills/iris-setup/RULES.md`.

**How the signal works.** The box asks `tailscale ping -c 3 --timeout 3s <phone>`. A reply that came over an address in the home LAN counts as "phone on the LAN" and means `home` at once. A reply only through Tailscale's relay (DERP) or any other address (mobile data, another network) is "off the LAN". No reply is "unseen" (a sleeping iPhone may not answer). A failure to read at all (`tailscale` missing or not answering, or this box's own Tailscale not running) is an error and changes nothing. A second signal: when a ping did show the phone on the LAN, the box learns the phone's LAN address and its Wi-Fi hardware address from the neighbour table, and later a sleeping phone is still seen at home through that address. A third: the owner's voice (kept speech from the corpus collector, a local command run by the relay, or a wake or follow session the relay accepted, in the last 12 hours of the user journal; a name the listener heard and the relay dropped as not their voice does not count). The voice is evidence for `home`, never for the sunset lamp. **Away** needs the phone off the LAN or unseen for 3 hours in a row **and** no voice for 3 hours; a gap of more than 10 minutes between two checks (the box was off) is not counted. Nothing here knows where the owner is, only whether the phone is on the home LAN.

What it needs: **Tailscale installed and signed in on the box, and on the phone with the Tailscale app switched on, both in the same tailnet.** The `tailscale` command must be on the box's PATH. If the person does not use Tailscale, skip this part: the repo has no other signal.

## Ask the person

Ask all of these in one round. Nothing here is secret.

1. **Is Tailscale on their phone and on this box, in the same tailnet?** If not, skip the part and say why.
2. **Which device in their tailnet is the phone?** You can list the candidates yourself (Check first) and ask them to pick; a name to confirm is enough. The value is the phone's tailnet name as `tailscale ping` accepts it, for example `my-phone`. Stored in `~/.config/iris/env` as `IRIS_PRESENCE_PHONE=my-phone`.
3. **Which network is "home"?** You can read the box's own network yourself (Check first) and only confirm with them: the box must be on the same home network as the phone's Wi-Fi. Stored as `IRIS_PRESENCE_LAN=<network in CIDR form, for example 192.168.1.0/24>`.
4. **Which actions on a change?** Defaults are: switch the lamp (`IRIS_PRESENCE_LAMP=1`, which includes putting it on at sunset, `IRIS_PRESENCE_DUSK=1`) and send one line to the owner target (`IRIS_PRESENCE_MATRIX=1`; the name is historical: the line goes to the owner channel, Matrix by default, and to the Matrix home room as the fallback). Off by default: say "Welcome back." aloud on arrival (`IRIS_PRESENCE_GREET=1`) and pause the speech collector while away (`IRIS_PRESENCE_PAUSE_CORPUS=1`). Ask only whether they want either of the two optional ones (the second one makes sense only when they use the speech collector). With no answer, set none of these four.
5. **Leave their phone's Tailscale app on**, and note that an iPhone that sleeps may not answer at once; the Wi-Fi address signal covers that after the first answer on the home network.

## Needs root

Nothing. `iris-presence` runs as the person's user: `tailscale ping`, `ip -s neigh show` and `ping -c 1` all work unprivileged (the docs say `arping`, which needs root, is not used). The one thing that can need root is Tailscale itself if it is not installed on the box, which belongs to the person's own network setup, not to this repo: report it and let the person decide. If `tailscale` is installed but the user may not run it, the repo does not say how to grant that; report what `tailscale status` printed.

## Check first

```
command -v tailscale
tailscale status | head -3
```
Good: a path, and the first line of `tailscale status` shows this box. `tailscale status` printing a login or "stopped" message means Tailscale is not running here: the part cannot work.

List the tailnet's devices (name as `tailscale ping` accepts it, system, state) to find the phone:
```
python3 -I -c "
import json, subprocess
s = json.loads(subprocess.check_output(['tailscale', 'status', '--json']))
print('backend:', s['BackendState'])
for p in s.get('Peer', {}).values():
    print(p['DNSName'].split('.')[0], p.get('OS'), 'online' if p.get('Online') else 'offline')
"
```
Good: `backend: Running`, then one line per device; the phone shows `iOS` or `android`. Confirm which one is theirs. The first label of a device's DNS name is what `tailscale ping` takes; a name the person recognises from the Tailscale app should match it.

The box's own home network:
```
dev=$(ip -4 route show default | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')
ip -4 route show scope link dev "$dev" | awk '{print $1}' | head -1
```
Prints a network such as `192.168.1.0/24`. That is the value for `IRIS_PRESENCE_LAN`. The program's default is `192.168.0.0/24`; if the box's network is something else, **the default makes every reply count as "off the LAN" and the state can never become `home` from the phone**, so always set it from this output.

Existing install and state:
```
ls -l ~/.local/bin/iris-presence ~/.config/systemd/user/iris-presence.service ~/.config/systemd/user/iris-presence.timer
grep -E '^IRIS_PRESENCE_(PHONE|LAN)=' ~/.config/iris/env
systemctl --user is-enabled iris-presence.timer
systemctl --user is-active iris-presence.timer
iris-presence status
```
Good (already done): the three files exist, both settings are there (do not print other lines of the file), `enabled`, `active`, and `status` shows a state with `checked 0m ago` or a few minutes. `status` printing `unknown (no decision yet; the timer has not run)` means no tick has run yet. `status` with `(STALE: the timer is not running)` means the timer died or was never enabled. A line `override: away until ...` was set by the person (or by Hermes at their request): leave it alone and mention it; never run `iris-presence home`, `away` or `auto` to "test", they change the person's state.

## Steps

1. **Install the component.** From the checkout (clean `master`, see RULES.md):
   ```
   deploy/voice/install.sh --dry-run presence
   deploy/voice/install.sh presence
   ls ~/.hermes/skills/iris-presence/SKILL.md
   ```
   Good: `installed` or `unchanged` for `~/.local/bin/iris-presence`, `~/.local/bin/iris_morning.py`, `~/.local/bin/iris_weather.py` (the modules it loads from beside itself to write its spool announcements), `~/.config/systemd/user/iris-presence.service` and `~/.config/systemd/user/iris-presence.timer`, then `systemctl --user daemon-reload` when a unit changed. Nothing is enabled or started. Component source: `deploy/voice/components/presence.sh`. The Hermes skill `iris-presence` ("I'm away until Tuesday") was installed by `iris-setup-hermes` (step 7, `hermes-skills`); if the `ls` finds nothing, run `deploy/voice/install.sh hermes-skills` (it only copies files; Hermes reads a skill on its next session).

2. **Store the settings.** Set one line per setting of `~/.config/iris/env` with the helper `iris_env_set` from `iris-setup-site` (section "The helper"; paste its definition into the same shell call). It uncomments the template's line, keeps a dated copy of the file and leaves it mode 0600:
   ```
   iris_env_set IRIS_PRESENCE_PHONE 'my-phone'
   iris_env_set IRIS_PRESENCE_LAN '192.168.1.0/24'
   ```
   Use the phone's real tailnet name and the real network from Check first instead of the placeholders. If it answers `already holds another value`, that is the person's own earlier choice: ask before passing `replace`. Only if the person chose them in "Ask the person", also `iris_env_set IRIS_PRESENCE_GREET 1` and/or `iris_env_set IRIS_PRESENCE_PAUSE_CORPUS 1`; and `iris_env_set IRIS_PRESENCE_LAMP 0` or `iris_env_set IRIS_PRESENCE_MATRIX 0` to turn an action off (`iris_env_set IRIS_PRESENCE_DUSK 0` turns off only the sunset lamp). The values `1`, `true`, `yes` and `on` count as on; anything else is off. The program reads the file itself each run (and the unit loads it through `EnvironmentFile=`), so no restart is needed. The sunset lamp uses the place `IRIS_WEATHER_LATLON` from `iris-setup-site`; without it that rule does nothing and logs once a day that no place is set.

3. **Try one decision without acting.**
   ```
   iris-presence tick --dry-run
   ```
   It decides and prints; it writes no state and does not touch the lamp or Matrix. Good: a line such as `home: phone answered on the home LAN` (the wording after the state comes from the code and varies), or `unknown: ...` with a reason. The phone must be at home with Tailscale on for `home`. If it prints `unknown: phone signal unreadable, keeping unknown`, `tailscale ping` could not read anything (for example the name is not a tailnet device; run `tailscale ping -c 3 --timeout 3s <name>` by hand to see why). If it prints `IRIS_PRESENCE_PHONE is not set (the phone's tailnet name); doing nothing`, step 2 did not take.

4. **Enable the timer.** Once; the timer is new, so there is no catch-up to worry about:
   ```
   systemctl --user enable --now iris-presence.timer
   ```
   It runs `iris-presence tick` 15 seconds after it starts and then 2 minutes after each run ends. If you ever change the timer's schedule, only `systemctl --user daemon-reload`, never restart it.

5. **Read the decision after a minute.**
   ```
   sleep 30
   iris-presence status
   journalctl --user -u iris-presence -n 10 --no-pager
   ```
   Good: `status` prints a state (`home` when the phone is on the home network), `reason:`, `last seen on the LAN:`, a line about the phone's Wi-Fi address (`not learned yet` is normal until one ping has been answered on the LAN) and `checked 0m ago`. The journal has one line per change of state.

## Verify

```
systemctl --user is-active iris-presence.timer
iris-presence status
iris-presence tick --dry-run
tailscale ping -c 3 --timeout 3s <the phone's name>
```
`iris-presence status` ends with a line about the evening lamp: `evening lamp: waiting for sunset` (or `waiting for the phone on the home network` after dark, or `lit at HH:MM`) when the sunset lamp works, `evening lamp: off (no place set)` when `IRIS_WEATHER_LATLON` is missing (run `iris-setup-site`), `off (IRIS_PRESENCE_DUSK=0)` or `off (IRIS_PRESENCE_LAMP=0)` when it was turned off. Done when: the timer is `active`; `status` shows `checked` within the last few minutes and no `STALE` note; `tick --dry-run` prints a state with a reason and no `not set` message; and, with the phone at home and Tailscale on, `status` says `home` with a reason naming the home LAN (a reply via an address inside `IRIS_PRESENCE_LAN`, shown as `pong from ... via 192.168.x.y:41641 in ...ms` in the `tailscale ping` output). If the `pong` lines say `via DERP(...)` only and the phone is at home, the phone's Wi-Fi and the box's network are not the same LAN, or the phone is not yet on a direct path (try once more), or `IRIS_PRESENCE_LAN` does not match. If the phone is away from home the correct state is `unknown` until 3 hours have passed, then `away`: do not wait for that; say that the away direction was not exercised.

## Tell the person

- What works: the box now tells home from away by the phone on the home network (and by their voice at the desk). `iris-presence status` shows it; Hermes can set it by hand ("I'm away until Tuesday", "I'm back", "gone for a week"), and an away override lasts until its date, until they say they are back, or until they come home after an absence: once the signals have said `away` under the override (the phone off the home network for 3 hours), the phone answering on the home network again ends it and the state is `home`. A phone that never left the network does not end it, and neither does a voice in the room.
- What happens: after 3 hours with the phone off the network and no voice, the state becomes `away`: the lamp is switched off (if `IRIS_PRESENCE_LAMP` is on), one line to the owner target says "Away mode on: no spoken briefs, lamp off; ...", the morning brief and the notices are sent to the owner target instead of spoken. When the phone is back on the home network, or their voice is kept, it is `home` at once: one line to the owner target. While it is dark at their place and the phone is on the home network, the lamp is put on its default look once per evening: on the first check after sunset if they are home, or when the phone joins the home network after dark (a voice alone never does it; saying "I'm back" after dark does). A lamp that is already on is left alone, and the lamp is lit again only after the phone has been off the home network for 30 minutes. Nothing is spoken on arrival unless `IRIS_PRESENCE_GREET` is on.
- Limits: the phone is the only location signal. A phone asleep at home may not answer the ping until the Wi-Fi address signal has been learned (the first answer on the home network teaches it). A phone with "Rotate Wi-Fi address" turned on for the network makes the learned address useless until the next answer on the LAN teaches the new one. Leaving the network can still show `home` for up to 5 minutes.
- What was skipped: the optional actions they did not choose, and the lamp or owner-line actions if those parts are not set up (a failed lamp or Matrix call is logged and not retried).

## When it goes wrong

- **`IRIS_PRESENCE_PHONE is not set ...; doing nothing`.** The setting is missing. Without it `tick`, `home`, `away` and `auto` log that once, change nothing (no state file, no lamp, no Matrix line, no greeting) and exit 0; `status` still prints the saved state. Everything that reads the decision then sees "no decision": the morning brief is spoken and notices follow their "unknown" rule (spoken only if the owner's voice was seen in the last 2 hours). Set it (step 2).
- **`docs/voice/presence.md` shows `my-phone` as the default of `IRIS_PRESENCE_PHONE`.** It is a placeholder only: the code has no default for it (`Config` in `services/iris-presence/iris_presence.py` uses an empty string). Always set it.
- **The state stays `unknown`.** Every check was an error or inconclusive: `tailscale` missing, not running on the box, or the name wrong. Run `tailscale ping -c 3 --timeout 3s <name>` by hand and read it. The time covered by an error is not counted toward the 3 hours, and a gap of more than 10 minutes between checks (the box was off) is not counted either.
- **The phone is at home but the state is not `home`.** The reply did not come over an address in `IRIS_PRESENCE_LAN` (wrong network in the setting, or the phone is on another VLAN or guest Wi-Fi), or the phone's Tailscale app is off. Compare the `via` address in the `tailscale ping` output with `IRIS_PRESENCE_LAN`.
- **`status` ends with `(STALE: the timer is not running)`.** The timer is not enabled or died: `systemctl --user status iris-presence.timer`, enable it (step 4). Readers ignore an `away` older than 6 hours for the same reason.
- **The state flips to `away` unexpectedly.** The phone was off the network (or off Tailscale) and nothing was heard for 3 hours. The journal (`journalctl --user -u iris-presence`) has the reason line.
- **Away mode will not end when they walk in.** An `away` override beats the signals until the phone has been off the network for 3 hours under it; only then does the phone answering on the home network end it by itself. A phone that never left, or a voice alone, does not. Otherwise `iris-presence home` ends it (only when the person says they are back), or `iris-presence auto`.
- **No owner line or lamp change on a change.** The line goes to the owner target (the owner channel, `IRIS_OWNER_TARGET`, set in `iris-setup-site`: Matrix by default, the voice notes room, else the home room; another channel falls back to the Matrix home room) through `iris-matrix-send`; the lamp through `iris-lamp`. Both must be installed and working (their own setup skills). A failed call is logged and not retried; the journal says which.
- **The lamp did not come on at sunset.** Run `iris-presence status` and read its `evening lamp:` line. `off (no place set)`: `IRIS_WEATHER_LATLON` is missing, run `iris-setup-site` (the rule does nothing without it). `waiting for the phone on the home network`: the phone is not answering on the home LAN (see "The phone is at home but the state is not `home`"; a voice does not count for the lamp). `lit at HH:MM`: it already put the lamp on, or found it on, this evening, and it tries again only after the phone has been off the network for 30 minutes or it is light again. `gave up for this evening`: five switches failed; the lamp link is down, see `iris-setup-lamp` and `iris-lamp status`. `off (IRIS_PRESENCE_DUSK=0)` or `(IRIS_PRESENCE_LAMP=0)`: turned off in `~/.config/iris/env`. An `away` state or override also blocks it.
- **The pause file.** With `IRIS_PRESENCE_PAUSE_CORPUS=1` the program creates `~/.config/iris/corpus-paused` when the state becomes `away` and removes it only if it created it; a pause the person set themselves stays.
