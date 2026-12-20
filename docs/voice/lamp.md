# Lamp

Iris controls the desk RGB floor lamp over Bluetooth LE: a DoHome "VC-BLELIGHT" controller
(the "Raingel" app protocol), RGB5050, so red, green and blue only, no white LEDs. It is
reached through one command, `iris-lamp` (the Rust crate `services/iris-lamp`, installed as
`~/.local/bin/iris-lamp`), which the voice commands, the Hermes skill and the shell all use.

**How it talks to the lamp.** The lamp has one write characteristic (handle `0x0006`, write
without response), no framing, no checksum and no way to report state, and accepts one
Bluetooth connection at a time. Connecting takes up to about 25 s, so the user unit
`iris-lamp.service` (`deploy/voice/iris-lamp.service`) runs `iris-lamp daemon`: it keeps one
connection open through the system BlueZ daemon (see "The Bluetooth transport" below),
reconnects with a growing wait (2 s up
to 60 s) when the link drops, and serves a private Unix socket (`$XDG_RUNTIME_DIR/iris-lamp.sock`,
mode 0600). The `iris-lamp` command hands its request to that socket and returns at once.
A command that arrives while the daemon is still connecting is held (at most 16, none
older than 90 s) and sent when the link is up; after two failed connects in a row the
daemon answers "The lamp didn't answer" immediately instead. With no daemon running the
command connects by itself, writes, waits a second for the write to leave (it has no
response) and disconnects, which takes up to about 25 s. Only a socket nobody listens on counts as "no daemon": a daemon that has taken a command and does not answer within 10 s makes the command fail with `the iris-lamp daemon did not answer within 10 s`, and the command is never run a second time beside it. The packets, the opcodes and where
they come from are in the header of `services/iris-lamp/src/packet.rs`; it never sends the opcodes F0, FE or FF
(a factory reset on this chip family) and refuses any opcode it does not list.

**The Bluetooth transport.** `iris-lamp` talks to the system BlueZ daemon over D-Bus by running
`busctl` (it ships with systemd, which the units already need) and, only to find the lamp, `bluetoothctl`
(it ships with BlueZ). Nothing else is installed: no GATT command-line tool (BlueZ 5.88 on Debian and Kali no longer
ships one), no Python D-Bus package. Connecting is these steps:

1. BlueZ must know the lamp. A device seen in a scan is forgotten about 30 s after the scan ends; one
   that was connected is remembered. When the device object is missing, `bluetoothctl --timeout 20 scan le`
   (`scan on` when that exits with an error at once) runs as a child while the object is polled once a
   second, then the child is stopped. A scan lives only as long as the program that started it, so a
   one-shot `StartDiscovery` call would not work.
2. `Connect` on `org.bluez.Bearer.LE1`. The lamp also advertises a classic Bluetooth service, so BlueZ treats
   it as dual-mode and `org.bluez.Device1 Connect` fails with "No more profiles to connect to". A BlueZ
   without `Bearer.LE1` gets `Device1 Connect` instead (and `Disconnect` the same way).
   A link BlueZ already holds (it answers "Already Connected") is used as it is.
3. Wait until `ServicesResolved` is true (up to the connect timeout of 45 s).
4. The write characteristic is found in BlueZ's object tree. `IRIS_LAMP_HANDLE` is the value handle
   (`0x0006`); BlueZ names the object after the declaration handle, one lower, so `0x0006` is the object
   ending `/char0005` under the device.
5. A command is a `WriteValue` call with the option `type` set to `command` (write without response).

The daemon asks BlueZ whether the link is still up (`Connected`) every 5 s, not on every poll, and a
failed write marks the link lost at once. The device object path is
`/org/bluez/<adapter>/dev_<address with underscores>`, for example
`/org/bluez/hci0/dev_AA_BB_CC_00_00_01`.

**Commands.**

| Command | Effect |
|---|---|
| `iris-lamp on`, `iris-lamp off`, `iris-lamp toggle` | Power. `on` restores the last static look; the first run, `iris-lamp default` and `on` after a party give `warm`. |
| `iris-lamp preset NAME` | A look from the table below (brightness, then colour). |
| `iris-lamp brightness N` | 0 to 100 (values outside are clamped; the lamp turned pink at 255). `up` and `down` move by 20. |
| `iris-lamp color R G B`, `iris-lamp color NAME` | A raw colour (0 to 255 each) or a look by name. |
| `iris-lamp party [NAME]` | A firmware mode; `iris-lamp party off` returns to the last static look (`warm` by default). |
| `iris-lamp music [SENSITIVITY]` | The lamp's own microphone reacts to sound (0 to 100, default 90). `iris-lamp music off` is `party off`. |
| `iris-lamp status` | The last commanded state and the link (`connected`, `connecting`, `down`, or no daemon). Never read back from the lamp. While the link is `down` the state line itself says the lamp is not reachable, and a third line gives the reason. |
| `iris-lamp list` | Every look and party mode with its values. |

Exit status 0 is done, 1 is "the lamp did not answer", 2 is a bad command or a missing setting (`IRIS_LAMP_MAC is not set`).

**Looks.** One row each in `PRESETS` in `services/iris-lamp/src/tables.rs` (brightness 0 to 100, colour 0 to 255
per channel) and the aliases in `ALIASES`. `warm` was tuned by eye on the lamp and is exact:
brightness 100, then `03 ff 5a 0f 00 00 00` (`255, 126, 30` reads too white on this lamp and
`255, 80, 8` too orange). The others are first guesses: an RGB5050 mixes intermediate values
unevenly, so a look can come out a different hue from what its numbers
suggest. `tests/lamp-vocab-test.sh` checks this table against the code.

| Look | Brightness | R, G, B | Also |
|---|---|---|---|
| `warm` | 100 | 255, 90, 15 | `default` |
| `cozy` | 30 | 255, 90, 15 | `dim`, `cosy` |
| `night` | 8 | 255, 70, 0 |  |
| `candle` | 60 | 255, 90, 8 |  |
| `white` | 100 | 255, 200, 140 | `neutral` |
| `daylight` | 100 | 200, 220, 255 | `cool` |
| `reading` | 100 | 255, 235, 200 | `focus` |
| `sunset` | 70 | 255, 60, 20 |  |
| `ocean` | 80 | 0, 120, 255 |  |
| `forest` | 70 | 20, 200, 40 |  |
| `rose` | 80 | 255, 40, 90 |  |
| `lavender` | 80 | 150, 90, 255 |  |
| `red` | 100 | 255, 0, 0 |  |
| `green` | 100 | 0, 255, 0 |  |
| `blue` | 100 | 0, 0, 255 |  |
| `purple` | 100 | 160, 0, 255 |  |
| `pink` | 100 | 255, 60, 140 |  |
| `orange` | 100 | 255, 120, 0 |  |
| `yellow` | 100 | 255, 255, 0 |  |
| `cyan` | 100 | 0, 255, 255 |  |

**Party modes.** `iris-lamp party NAME` starts one of the lamp's firmware modes at full
brightness; a colour command (any look) cancels it. The lamp is not read for its device
group, so only the four modes every group shares are used (1 fade, 2 jump, 3 breathe, 4
flash); the speed byte runs slow to fast. A mode needs two or more palette colours, because
the lamp ignores a palette of one. Checked on the real lamp: `party` jumps, `chill` fades
slowly, `disco` flashes fast, `breathe` pulses, `party off` returns to `warm` at full
brightness, and `music` reacts to sound (sensitivity 50 was too low, 90 is right). The
`white` and `daylight` mixes were also checked by eye.

| Mode | Firmware mode | Speed | What it does |
|---|---|---|---|
| `party` | 2 (jump) | 80 | hard cut between colours, fast |
| `disco` | 4 (flash) | 95 | flash, very fast |
| `chill` | 1 (fade) | 15 | slow cross-fade between blue, cyan and violet |
| `rainbow` | 1 (fade) | 40 | the spectrum, cross-fading |
| `breathe` | 3 (breathe) | 30 | a slow orange pulse |

`music` is the lamp's microphone mode (effect 0, classic) and does not use the speaker.

**Tuning a look.** Edit its row in `PRESETS` (or a mode's row in `PARTY_MODES`) in
`services/iris-lamp/src/tables.rs`, update the table above to match
(`tests/lamp-vocab-test.sh` fails when they differ), run `cargo test -p iris-lamp`, then
`deploy/voice/install.sh lamp` (it builds the crate) and `systemctl --user restart iris-lamp`.
Look at the lamp, not at the numbers.

**Voice.** The commands are in [The local fast path](fast-path.md#the-local-fast-path), with the
origin rule: the lamp answers a `wake` or `follow` session, never a `heard` or `armed` one.
The relay's list of look names (`LOOKS` in `iris_intents.py`) is checked against the lamp's table
by `tests/lamp-vocab-test.sh`, and the Rust grammar's lists (`libs/iris-intents`) against the relay's
by the parity run.
"Lamp dim" means dimmer, not the `dim` alias. The Hermes skill `iris-lamp` handles the
free-form requests. After a lamp command, whoever sent it, a bare "chill", "disco", "brighter",
"red", "make it warm", "50 percent", "off", "back to normal" or "stop" acts on the lamp for
`IRIS_CONTEXT_S` seconds (default 120) without the word lamp, and the common mishearings
("lamb", "party more", "chilly") are repaired; see
[Follow-ups and focus](fast-path.md#follow-ups-and-focus). The lamp's state file mtime is what tells the
relay the lamp was commanded.

**Setup (once).** `deploy/voice/install.sh lamp`, then `systemctl --user enable --now iris-lamp`.
`IRIS_LAMP_MAC` is required and has no default: set it to the lamp's Bluetooth address (for
example `AA:BB:CC:00:00:01`, address type public) in `~/.config/iris/env`, which the unit
loads (`deploy/voice/iris.env.example` has the line). Without it the daemon and every command
that has to reach the lamp stop at once with `IRIS_LAMP_MAC is not set`, and no Bluetooth tool
is started. The handle is the default of `IRIS_LAMP_HANDLE` (`0x0006`); the other overrides are
`IRIS_LAMP_ADAPTER` (the Bluetooth adapter, default `hci0`), `IRIS_LAMP_BUSCTL` and
`IRIS_LAMP_BLUETOOTHCTL` (the two programs, default `busctl` and `bluetoothctl`),
`IRIS_LAMP_SOCKET` and `IRIS_LAMP_STATE`; they are listed in the unit and in
the header of `services/iris-lamp/src/config.rs`. Requirements: `busctl` and `bluetoothctl` on the PATH and a running
`bluetooth.service`. The state file is `~/.local/share/iris/lamp-state.json`
(mode 0600). Do not change `/etc/bluetooth/main.conf` for this: the lamp also advertises a
classic serial service, which is why the transport connects over `org.bluez.Bearer.LE1` and not
`bluetoothctl connect`.

**Troubleshooting.**

- Nothing happens for about 25 s after a command with no daemon, or after a restart: that is
  the Bluetooth connect. Enable the unit so the link is already up.
- The daemon could not connect twice in a row: the command then answers with the last reason. Check
  `systemctl --user status iris-lamp` and `journalctl --user -u iris-lamp` (`connect failed`
  lines). Each reason reads differently:
  - "busctl is not installed" or "bluetoothctl is not installed": the program is named; install systemd or
    BlueZ's tools, or point `IRIS_LAMP_BUSCTL` or `IRIS_LAMP_BLUETOOTHCTL` at it.
  - "The Bluetooth service is not answering": `systemctl status bluetooth`, and check the adapter
    (`IRIS_LAMP_ADAPTER` if it is not `hci0`).
  - "The lamp was not found in a Bluetooth scan": it is switched off at the wall, out of range, or
    connected to a phone app (the lamp takes one connection at a time).
  - "The lamp did not accept the connection within 45 s": the lamp is in range but busy or asleep.
  - "The lamp has no characteristic for handle 0x0006": `IRIS_LAMP_HANDLE` is wrong for this lamp.
  The lamp must be powered at the wall, not just switched off with `iris-lamp off`.
- `iris-lamp status` shows the last command, not the lamp: if someone used the remote or the
  wall switch it can be wrong, and `on` after a power cut sets the whole look again.
- A colour is the wrong hue: tune its row (above). A lamp that turns pink and stays pink was
  sent a brightness above 100; any in-range brightness fixes it.
- A party mode looks wrong or does nothing: the mode ids and the speed direction are
  assumptions from the protocol notes, not measured on this lamp; change the row.
- A voice command that does nothing: the relay journal says `local lamp_<name>` when it
  matched and `local lamp_<name> failed` with the reason (never the transcript) when the
  command failed.
