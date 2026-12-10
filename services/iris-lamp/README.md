# iris-lamp

`iris-lamp`: the command and daemon that control the desk RGB floor lamp over Bluetooth LE
(a DoHome "VC-BLELIGHT" controller, RGB5050, so red, green and blue only). It is one stdlib-only
Python file, `iris_lamp.py`, installed as `~/.local/bin/iris-lamp`. The voice commands, the
Hermes skill (`hermes/skills/iris-lamp/`) and the shell all use it.

The user unit `iris-lamp.service` runs `iris-lamp daemon`, which keeps one connection to the
lamp, since the lamp accepts one Bluetooth connection at a time and takes up to about 25 s to
connect. It reaches the system BlueZ daemon by running `busctl` (systemd) and, to find the lamp,
`bluetoothctl` (BlueZ); both must be installed.

Run the tests (a fake `busctl` and `bluetoothctl`, no Bluetooth) with
`python3 -I services/iris-lamp/tests/test_lamp.py` from the repository root.

- Looks, party modes, voice commands and the protocol: [docs/voice/lamp.md](../../docs/voice/lamp.md)
