> Historical: not maintained. Kept for the record.

# Gochi changes Iris needs (A0-S11; implemented in B1 as a PR on HarshitRuwali/gochi)

The Gochi repo has issues disabled, so the list lives here. Protocol facts
from `firmware/src/command.h` and `firmware/src/imu/motion.h`, HTTP facts from
`cli/src/server.ts`, read 2026-10-09.

| Change | Why | Where |
|---|---|---|
| `PLAY jingle <name>` command (and `LIST jingles`) | the line protocol has `SHOW`, `SET mood`, `GET`, `LIST faces`, `PING`, `SCAN i2c`; no way to trigger the buzzer from the host. Iris needs chirp on wake, attention, success, error | `firmware/src/command.{h,cpp}`, `firmware/src/buzzer/`, `firmware/src/assets/jingles.*` |
| `EVENT shake` and `EVENT pickup` lines emitted to the host | `motion::Event` has `Pickup` and `Shake` but they stay inside the firmware. Shake cancels Iris's current turn; pickup is push-to-talk | `firmware/src/imu/motion.*`, the transport write path |
| Faces: `listening`, `speaking`, `alert` | Iris's state machine needs them; check `LIST faces` on the box first, reuse if close | `firmware/src/assets/expressions.*` |
| Jingles `alarm` and `timer`, and a countdown line | Everyday skills (plan section 10, added 2026-10-10): a ringing alert plays its jingle on the buzzer in parallel with the speaker, in pulses with gaps (about 300 ms on, 700 ms off) because the speakerphone's echo canceller cannot cancel the buzzer and a continuous one would mask "stop", so a dead audio device still alerts, and running timers show the nearest countdown. Shake, once it is an event, also silences a ringing alert. Check first whether `SHOW` can render live text and whether `LIST faces` already has a suitable alert face | `firmware/src/buzzer/`, `firmware/src/assets/jingles.*`, `firmware/src/command.{h,cpp}` |
| HTTP frontend binds every interface, no auth | `proxy.listen(SERVER_PORT)` with no host; on the box it is disabled (`gochi server disable`) and the host program talks to the daemon's socket, or the server gets `--host 127.0.0.1` and a token | `cli/src/server.ts` |

`gochi list faces` output from the box goes here once it is on (A0-S11).
