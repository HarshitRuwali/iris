---
name: iris-setup-lamp
description: Sets up the Bluetooth desk lamp (a DoHome VC-BLELIGHT RGB floor lamp controller) so Iris can switch it and change its look by voice. Use when the person has that kind of lamp and wants "lamp on", "lamp warm" or "party mode".
---
# The desk lamp

Iris controls one RGB floor lamp over Bluetooth LE through a single command, `iris-lamp`, and a small daemon (`iris-lamp.service`) that keeps the Bluetooth link open, because connecting takes up to about 25 seconds and the lamp accepts one connection at a time. When this part is done the person can say "Iris, lamp on", "lamp warm", "lamp 40 percent", "make the light red", "party mode", "stop the party", and "good night" also switches the lamp off. Free-form requests ("make it look like a sunset") go to Hermes, which has the `iris-lamp` skill. For the voice commands this part needs the voice loop (`listen`, `tts`, `relay`, owned by the other setup skills); the command and the daemon work without it. The presence part (`iris-setup-presence`) uses this lamp too, but does not require it.

Follow the ground rules in `skills/iris-setup/RULES.md`.

**What the person gets and what it needs.** A lamp they can control by voice. It needs **one specific kind of lamp**: a DoHome "VC-BLELIGHT" controller (the app protocol of the "Raingel" app), RGB5050, so red, green and blue only and no white LEDs. The lamp must use a **public** Bluetooth address, because the transport finds the device by its public address. The command talks to it with fixed packets (service 0xAE30, write characteristic AE01, handle `0x0006`, write without response; the table is in the header of `services/iris-lamp/src/packet.rs`). **A lamp with another chip family or protocol will not work without code changes**: the repo documents only this one, and `iris-lamp` refuses to send any opcode it does not list, so there is no setting that makes it speak another protocol. If the person's lamp is not this kind (or they have no lamp), skip this whole part, say so in the report, and do not try to make it work. It also needs a Bluetooth adapter on the box that supports LE, the BlueZ service (`bluetooth.service`) running, and two programs: `busctl` (ships with systemd) and `bluetoothctl` (ships with BlueZ). Nothing else is needed.

## Ask the person

Ask all of these in one round.

1. **Do they have this kind of lamp?** What the lamp is or what app controls it: "VC-BLELIGHT", "DoHome" or the "Raingel" app means it matches. If they do not know, ask for the lamp's brand and the name of the app that controls it. If it is not this kind, skip.
2. **Is the lamp powered at the wall and in range of the box?** It must be powered at the wall, not just switched off with `iris-lamp off`, and close enough for Bluetooth LE.
3. **Close the lamp's phone app** (and anything else connected to the lamp) before the scan and for the whole setup: the lamp accepts one Bluetooth connection at a time.
4. Nothing secret. The lamp's Bluetooth address (example: `AA:BB:CC:00:00:01`) is found by you in step 3 and stored in `~/.config/iris/env` as `IRIS_LAMP_MAC=...`, mode 0600. Later, only if the scan in step 3 is not clear: the address as their lamp's app shows it, and a look at the lamp when you switch it (step 7).

## Needs root

Only if a Bluetooth piece is missing; check first (Check first), then list the exact commands to the person once and run them only after their yes. This skill owns the Bluetooth packages; `iris-setup-machine` points here.

- The BlueZ package (provides `bluetoothctl` and the `bluetooth.service` daemon). `busctl` comes with systemd, which the other units already need. On a Debian-family system: `sudo apt install bluez`.
- The Bluetooth service if it is not running: `sudo systemctl enable --now bluetooth`.
- Nothing else for the link: the daemon talks to the system BlueZ daemon through `busctl` as the person's own user, and `bluetoothctl` runs only as a scan child to find the lamp. Do not change `/etc/bluetooth/main.conf`. If a program is not on the `PATH` of the unit, `IRIS_LAMP_BUSCTL` or `IRIS_LAMP_BLUETOOTHCTL` (a full path) in `~/.config/iris/env` names it; if the adapter is not `hci0`, `IRIS_LAMP_ADAPTER` does.

## Check first

```
command -v busctl bluetoothctl
bluetoothctl --version
systemctl is-active bluetooth
bluetoothctl show | grep -E 'Powered|Controller'
```
Good: two paths, a version, `active`, `Powered: yes`. A missing program or an inactive service is the case described under Needs root. `Powered: no`: `bluetoothctl power on` (no root needed normally). "No default controller available": the box has no Bluetooth adapter (or it is blocked: `rfkill list`); this part cannot be set up.

```
ls -l ~/.local/bin/iris-lamp ~/.config/systemd/user/iris-lamp.service
grep -E '^IRIS_LAMP_MAC=' ~/.config/iris/env
systemctl --user is-enabled iris-lamp.service
systemctl --user is-active iris-lamp.service
iris-lamp status
```
Good (already done): both files exist, an `IRIS_LAMP_MAC=` line is there (do not print other lines of the file), `enabled` and `active`, and `iris-lamp status` ends with `lamp link: connected`. The first line of `status` is only the last command sent (for example `off, warm, brightness 100 (last command, not read back)`); the lamp cannot report its own state. While the link is down that first line says `the lamp is NOT reachable` and a third line, `not reachable: <reason> (N tries in a row)`, gives the reason. `lamp link: no daemon running` means the daemon is not up. `lamp link: down` means two connects in a row failed; read the reason on the third line. `lamp link: connecting` means it is still trying (up to about 25 s per try).

```
grep -c 'EnvironmentFile' ~/.config/systemd/user/iris-lamp.service
```
`0` means an older copy of the unit is installed that does not load `~/.config/iris/env`, so `IRIS_LAMP_MAC` never reaches the daemon: re-run the install (step 1).

## Steps

1. **Install the component.** From the checkout (clean `master`, see RULES.md):
   ```
   deploy/voice/install.sh --dry-run lamp
   deploy/voice/install.sh lamp
   ```
   The command is a Rust binary, so the install builds it (`cargo build --release -p iris-lamp`): `cargo` must be on the `PATH` (`. "$HOME/.cargo/env"` in the same call when it came from `rustup`; `iris-setup-machine` step 4). Good: `installed` or `unchanged` for `~/.local/bin/iris-lamp` and `~/.config/systemd/user/iris-lamp.service`, then `systemctl --user daemon-reload`. It enables and starts nothing. A re-run does not restart a running daemon (a restart makes the next command wait for a reconnect, up to about 25 s) unless you pass `--restart`; with `--restart` it restarts `iris-lamp.service` only when it is already running and the files changed. The source of the component is `deploy/voice/components/lamp.sh`.

2. **The Hermes skill** for free-form lamp requests is installed by `iris-setup-hermes` (step 7, the `hermes-skills` component, which copies every Hermes skill; Hermes reads a skill on its next session, nothing to enable). Check it is there:
   ```
   ls ~/.hermes/skills/iris-lamp/SKILL.md
   ```
   Missing: run `deploy/voice/install.sh hermes-skills` (it only copies files and restarts nothing).

3. **Find the lamp's address.** Make sure the lamp is powered and the phone app is closed. First list what the box already knows (this only reads):
   ```
   bluetoothctl devices
   ```
   Then scan for 20 seconds (discovery only: nothing is paired or connected, no file is changed):
   ```
   bluetoothctl --timeout 20 scan on
   ```
   Lines like `[NEW] Device AA:BB:CC:00:00:01 <name>` list what is nearby. The repo does not say what name this lamp advertises; the controller is a "VC-BLELIGHT", so a name containing `BLELIGHT` is the first candidate. If several unknown devices show up and none is named like that, find the lamp by difference: scan once with the lamp powered off at the wall, once with it on, and take the address that appears only in the second scan. If still unclear, ask the person to read the address from their lamp's app (it is shown in the device details, in the form `AA:BB:CC:00:00:01`). Do not guess between two candidates: a wrong address makes the daemon retry forever without harm, but the lamp never answers. Note the address.

4. **Store it.** Set one line of `~/.config/iris/env` with the helper `iris_env_set` from `iris-setup-site` (section "The helper"; paste its definition into the same shell call). It uncomments the template's `#IRIS_LAMP_MAC=` line, keeps a dated copy of the file and leaves it mode 0600:
   ```
   iris_env_set IRIS_LAMP_MAC 'AA:BB:CC:00:00:01'
   ```
   (Use the real address you found instead of the placeholder.) If it answers `already holds another value`, that is the person's own earlier choice: ask before passing `replace`. Good: `grep '^IRIS_LAMP_MAC=' ~/.config/iris/env` prints the address. Without this setting the daemon and every command that has to reach the lamp stop at once with `IRIS_LAMP_MAC is not set` (exit status 2) and no Bluetooth tool starts. Other settings (`IRIS_LAMP_HANDLE`, `IRIS_LAMP_ADAPTER`, `IRIS_LAMP_SOCKET`, `IRIS_LAMP_STATE`, `IRIS_LAMP_BUSCTL`, `IRIS_LAMP_BLUETOOTHCTL`) have working defaults; leave them alone unless the adapter is not `hci0` or a program is not on the `PATH` (set the same way).

5. **Enable the daemon.** Once:
   ```
   systemctl --user enable --now iris-lamp
   ```
   Good: no error. The daemon needs up to about 25 seconds to connect; `journalctl --user -u iris-lamp -n 20` then has no `connect failed` lines. If the daemon was already running (a re-run), it must be restarted once to read a changed address: `systemctl --user restart iris-lamp`. Do not do that more than once; each restart makes the next command wait for a reconnect.

6. **Wait and check the link.**
   ```
   sleep 30
   iris-lamp status
   ```
   Good: the last line is `lamp link: connected`. `connecting` after 30 s: wait once more; `down`: see "When it goes wrong".

7. **Switch the lamp.** Tell the person you are about to switch it, then:
   ```
   iris-lamp preset warm
   ```
   Good: exit status 0, and the lamp turns to its warm look (brightness 100, colour 255 126 30). The lamp itself is the confirmation. Then `iris-lamp off` and `iris-lamp on` (`on` restores the last look). Exit status 1 prints `The lamp didn't answer`; exit status 2 means a bad command or a missing setting. `iris-lamp list` prints every look and party mode.

8. **By voice** (needs the voice loop running): "Iris, lamp on", "Iris, lamp warm", "Iris, lamp 40 percent", "Iris, party mode", "Iris, stop the party", "Iris, lamp off". Each needs the word lamp (or light, lights) or a party name in a sentence of its own. Iris says nothing when it works, because the light is the confirmation; when it fails she says "The lamp didn't answer." The relay journal says `local lamp_<name>` when it matched and `local lamp_<name> failed` with the reason when it did not (`journalctl --user -u iris-voice-relay | grep lamp`).

## Verify

```
systemctl --user is-active iris-lamp.service
iris-lamp status | tail -1
iris-lamp preset warm; echo "exit $?"
iris-lamp off; echo "exit $?"
```
Done when: `active`; `lamp link: connected`; both commands print `exit 0` and the person confirms the lamp changed. The first two are checks that fail when the address, the Bluetooth tools or the daemon are wrong; the last one rests on the person seeing the lamp. If the person is not there to look, report that the link check passed and the visual check did not run. Do not leave the lamp in a look the person did not ask for: finish with `iris-lamp on` (it restores the last static look) or ask which look they want.

## Tell the person

- What works: the lamp answers `iris-lamp` commands from the shell, by voice ("lamp on", "lamp warm", "lamp 40 percent", "make the light red", "party mode", "stop the party", "lamp off"), and through Hermes for free-form requests; "good morning" turns it on warm and "good night" turns it off. After one lamp command a bare "chill", "brighter", "red", "off" or "stop" acts on the lamp for 120 seconds without the word lamp (`IRIS_CONTEXT_S`).
- Looks: `warm` was tuned by eye on the real lamp and is exact; the other looks are first guesses (an RGB5050 mixes intermediate colours unevenly), so a colour may come out a different hue from its name. They can be tuned in `services/iris-lamp/src/tables.rs` (that is a code change, tell the person only if they ask).
- Limits: `iris-lamp status` shows the last command, not the lamp: after a remote, a wall switch or a power cut it can be wrong; the first command after a power cut sets the whole look again. The lamp takes one Bluetooth connection at a time: stop the daemon (`systemctl --user stop iris-lamp`) before using the phone app, and start it again afterwards.
- What was skipped or still needs them: anything already done from Check first; if the lamp is not the supported kind or `busctl`, `bluetoothctl` or the Bluetooth service is missing and was not installed, this part is not set up and the reason.

## When it goes wrong

- **`IRIS_LAMP_MAC is not set (the lamp's Bluetooth address)`, exit 2.** The setting is missing, or the installed unit is older and has no `EnvironmentFile=` line (Check first). Do step 4 and re-run step 1, then restart the daemon once.
- **Nothing happens for about 25 s after a command.** With no daemon the command connects by itself (up to about 25 s). Enable the unit (step 5) so the link is already up.
- **`The lamp didn't answer` (exit 1), or `lamp link: down`.** The daemon could not connect twice in a row. `iris-lamp status` then has a third line, `not reachable: <reason>`, and `journalctl --user -u iris-lamp` has `connect failed (N in a row)` lines. Each reason reads differently (`docs/voice/lamp.md`, Troubleshooting):
  - `busctl is not installed` or `bluetoothctl is not installed`: the program is named; install it (Needs root) or point `IRIS_LAMP_BUSCTL` or `IRIS_LAMP_BLUETOOTHCTL` at it.
  - `The Bluetooth service is not answering`: `systemctl status bluetooth`, and the adapter (`IRIS_LAMP_ADAPTER` if it is not `hci0`).
  - `The lamp was not found in a Bluetooth scan`: the lamp is switched off at the wall, out of range, or connected to a phone app or another tool (it takes one connection at a time).
  - `The lamp did not accept the connection within 45 s`: the lamp is in range but busy or asleep.
  - `The lamp has no characteristic for handle 0x0006`: `IRIS_LAMP_HANDLE` is wrong for this lamp.
  - `IRIS_LAMP_MAC ... is not a Bluetooth address` or `IRIS_LAMP_ADAPTER ... is not an adapter`: the setting is malformed; fix it (step 4) and restart the daemon once.
- **`lamp link: no daemon running`.** The unit is not running; `systemctl --user status iris-lamp` and the journal say why. It restarts on failure after 10 s.
- **Do not change `/etc/bluetooth/main.conf`, and do not use `bluetoothctl connect` to test.** The lamp also advertises a classic serial service, so `bluetoothctl connect` tries BR/EDR and fails; the daemon connects over the LE bearer (`org.bluez.Bearer.LE1`) instead. Test with `iris-lamp preset warm`.
- **`iris-lamp status` shows the wrong state.** It is the last command, not a reading. Send the command again.
- **A colour is the wrong hue, or the lamp turns pink and stays pink.** Pink means a brightness above 100 was sent; any in-range brightness (`iris-lamp brightness 100`) fixes it. A wrong hue is a look to tune (see Tell the person).
- **A party mode looks wrong or does nothing.** The repo says the mode ids and the speed direction are assumptions from the protocol notes for the four modes shared by all device groups; a firmware mode needs two or more palette colours. This is a code change, not a setup step.
- **A voice command does nothing.** Look at the relay journal as in step 8. If nothing shows `local lamp_`, the phrase did not match (it needs the word lamp, light or lights, or a party name, and a wake or follow session).
