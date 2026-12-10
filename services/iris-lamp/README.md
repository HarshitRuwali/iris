# iris-lamp

`iris-lamp`: the command and daemon that control the desk RGB floor lamp over Bluetooth LE
(a DoHome "VC-BLELIGHT" controller, RGB5050, so red, green and blue only). It is one Rust
binary, built by `deploy/voice/install.sh lamp` and installed as `~/.local/bin/iris-lamp`. The
voice commands, the Hermes skill (`hermes/skills/iris-lamp/`) and the shell all use it.

The user unit `iris-lamp.service` runs `iris-lamp daemon`, which keeps one connection to the
lamp, since the lamp accepts one Bluetooth connection at a time and takes up to about 25 s to
connect. It reaches the system BlueZ daemon by running `busctl` (systemd) and, to find the lamp,
`bluetoothctl` (BlueZ); both must be installed. There is no D-Bus library.

| Module | What it holds |
|---|---|
| `tables.rs` | The looks, aliases, party modes, command names and every wait and limit. |
| `packet.rs` | The bytes written to the lamp, and the opcode guard. |
| `plan.rs` | What each command sends, the state it leaves and the line it prints. Pure. |
| `state.rs` | The last commanded state file. |
| `config.rs` | The `IRIS_LAMP_*` settings. |
| `tools.rs` | Running `busctl` and `bluetoothctl` (the `Tools` trait the tests fake). |
| `bluez.rs` | The link: find, connect, wait for the services, write, check, disconnect. |
| `daemon.rs` | The held connection, the command queue and the unix socket. |
| `app.rs` | The command line: through the daemon, direct, or the daemon itself. |

Run the tests (a fake `busctl` and `bluetoothctl`, no Bluetooth) with
`cargo test -p iris-lamp` from the repository root; `services/iris-lamp/tests/cli.rs` runs the
built binary against a stub `busctl`.

- Looks, party modes, voice commands and the protocol: [docs/voice/lamp.md](../../docs/voice/lamp.md)
