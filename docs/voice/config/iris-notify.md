# iris-notify

The settings of `iris-notify`, which [Notifications](../notifications.md#notifications) describes.

Environment variables, read from the environment and then from `~/.config/iris/env` (the template
is `deploy/voice/iris.env.example`). A bad value falls back to the default.

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_NOTIFY` | `1` | Master switch. `0`: a pass does nothing. |
| `IRIS_NOTIFY_SPEAK` | `1` | `0`: nothing is spoken, every notice is posted to the owner target. |
| `IRIS_NOTIFY_MEETINGS`, `IRIS_NOTIFY_T3`, `IRIS_NOTIFY_WRAP`, `IRIS_NOTIFY_WEEKLY`, `IRIS_NOTIFY_ALERTS` | `1` | One switch per source. |
| `IRIS_NOTIFY_MEETING_MINUTES` | `15` | Lead time of the meeting heads-up. |
| `IRIS_NOTIFY_CALENDAR_ACCOUNT` | `personal` | The iris-mail account whose calendar is read. |
| `IRIS_NOTIFY_CALENDAR_REFRESH_S` | `300` | Seconds between calendar reads. |
| `IRIS_NOTIFY_WRAP_AT` | `21:30` | Local time of the wrap. |
| `IRIS_NOTIFY_WEEKLY_AT` | `Sun 20:00` | Day (`Mon` to `Sun`) and local time of the weekly summary. |
| `IRIS_NOTIFY_QUIET_FROM`, `IRIS_NOTIFY_QUIET_TO` | `23:30`, `08:00` | Nothing is spoken between them. |
| `IRIS_NOTIFY_SPEAK_GAP_S` | `120` | Minimum seconds between two spoken announcements. |
| `IRIS_NOTIFY_HOLD_S` | `600` | A spoken notice held this long is posted to the owner target instead. |
| `IRIS_NOTIFY_UNKNOWN_VOICE_S` | `7200` | With presence `unknown`, speak only if his voice was seen this recently. |
| `IRIS_ALERTS_ROOM_NAME`, `IRIS_ALERTS_ROOMS` | `Homelab Alerts`, empty | Which room the alerts-log plugin records (the plugin reads these from the gateway's environment). |
| `IRIS_OWNER_TARGET` | `matrix` | The owner channel, where a notice for the owner is posted (set during setup in `iris-setup-site`): `matrix` (the voice notes room, else the home room), `push` (the Hermes Mobile app) or another gateway platform, `<platform>` or `<platform>:<chat_id>`. A channel that cannot send falls back to the Matrix home room by itself (see [Matrix sends](../matrix-sends.md#other-channels-push-and-any-gateway-platform)). Work notices always go to the work room. |
| `IRIS_NOTIFY_MAIL`, `IRIS_MATRIX_SEND`, `IRIS_NOTIFY_JOURNALCTL` | `~/.local/bin/iris-mail`, `~/.local/bin/iris-matrix-send`, `journalctl` | The commands it runs. |
| `IRIS_NOTIFY_LATENCY_DIR` | empty | A folder holding `iris_latency.py`, for a checkout; otherwise it is imported from beside the program. |
| `IRIS_DATA_DIR` | `~/.local/share/iris` | The data directory. |
