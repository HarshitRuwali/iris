# Matrix sends

Everything on this box that posts to Matrix (the relay's voice notes room, `bg_task.py
--deliver`, the `iris-mail` digest, the fleet auto-update report) goes through
`iris-matrix-send`, never `hermes send`.

Why: the running gateway (`hermes gateway run`) holds one Matrix end-to-end encrypted device
(`device_id` HERMES, store `~/.hermes/platforms/matrix/store/crypto.db`). `hermes send` is a
separate process that builds its own Matrix adapter on the same store and device. It advances
olm ratchets the gateway also holds in memory, and parallel sends race each other, so the phone
shows "Waiting for this message" and the text never decrypts. Hermes documents the same in
`_send_matrix_via_adapter` (`hermes-agent/tools/send_message_senders.py`): one-shot sends are meant for cron
only.

How: the `matrix-outbox` Hermes plugin (`hermes/plugins/matrix-outbox/`) runs in the gateway
process only (`sys.argv` holds `gateway run`) and serves a Unix socket,
`$HERMES_MATRIX_OUTBOX`, else `$XDG_RUNTIME_DIR/hermes-matrix-outbox.sock`, else
`/run/user/<uid>/hermes-matrix-outbox.sock` (mode 0600). `iris-matrix-send [-q] [-t TARGET]
[--text-only] [--] [MESSAGE]` (message from stdin when absent or `-`; `--socket PATH`,
`--timeout SECONDS`) writes one JSON line `{"target", "message"}`, with `"text_only": true`
when asked. The plugin runs the send on the gateway's event loop
with the gateway's own connected Matrix adapter, one send at a time: the text first, then each
`MEDIA:<path>` line as an upload (audio as a voice message), through Hermes's media path
filter. With `--text-only` the text is sent as it is and nothing is uploaded: a caller that
forwards model or mail text uses it, so a `MEDIA:` line in that text cannot make the gateway
upload a local file. Every sender in this repository that posts text it did not write itself
does so: the relay (his words and a reply, on stdin; only the recording of a session is an
upload, as a `MEDIA:` message of its own), the morning brief, the presence and notify services,
the weekly learning report, the mail job, the background skill, the hand-off plugin and
`hermes-autoupdate`. `matrix` is the home room, `matrix:<room>:$<event>` a thread, and `push`,
`<platform>` or `<platform>:<chat_id>` another channel the gateway is connected to (see "Other
channels" at the end). A target that is none of `matrix`, `matrix:<room>[:<thread>]` and a channel
target (a platform name is `[a-z][a-z0-9_]{0,31}` and not `matrix`), an empty message and a request over 256 KiB are
refused, and so is every request while the Matrix adapter is not connected (a restart or a
reconnect): Hermes's `send_message` tool would fall back to a one-shot connect then, and from
a thread other than the gateway loop it cannot use the live adapter at all, so the plugin does
not call it. `iris-matrix-send --ping` sends nothing: it asks the plugin whether it could send
right now (the gateway runner is up, its loop is running, the Matrix adapter is connected) and
prints the reason when it could not. Exit status: 0 sent (or ready), 0 also for a post the
gateway queued for a retry (below), 1 refused, failed or not ready, 2 usage, 3 no socket
(gateway down or plugin not loaded). The client never falls back to `hermes send`.

Replies: `{"ok": true, "result": {...}}` is a post that went out; `{"ok": true, "queued":
true, "result": {"queued": true, "id": "..."}}` is a post the gateway accepted and will send
later; `{"ok": false, "error": "reason"}` is a refusal. A client that does not know `queued`
reads the second as a success, which it is: the gateway owns the post from then on. The Rust
client returns the typed result `Delivery::Sent` or `Delivery::Queued`; the command prints
`sent` on stdout (unless `-q`) for the first and, for the second, nothing on stdout and one
stderr line, `queued: the homeserver is unreachable; the gateway will retry`, with exit 0.
A caller that reports "posted" reads stdout or that stderr line and says "queued" when it
sees the latter. A queued post must not be sent again: the gateway sends it once.

The retry queue: the homeserver is sometimes unreachable for minutes (its proxy answers HTTP
530 or 502). A send that fails for a transient reason is not lost: the plugin writes it to a
queue on disk and answers `queued`. Transient means what the adapter reports as
`Matrix <method> failed: <detail>` with an HTTP status of 5xx, 408 or 429 (also
`M_LIMIT_EXCEEDED`), a timeout (an empty detail, or a detail that is only "timeout"), a
homeserver's own 5xx text that arrives without its status (`Internal server error`, `Server is
starting up`, a bare `M_UNKNOWN`), a refused or reset connection or a DNS failure. The word
"timeout" inside an otherwise permanent error does not make it transient. A send that is still
running after 60 s is cancelled and kept as transient: it stays at the head of its room and is
retried. Everything else is refused at once as before: any other 4xx (403, 404, a bad room), a
media filter refusal, a missing media file and no home room. A request whose text already went
out and whose media upload then failed is refused too, because a retry would post the text twice.
A text over 15000 bytes is refused, not queued: the adapter sends a long text in chunks and a
retry could repeat the chunks that already went out. A send that finds its room's turn or the
adapter busy for 20 s is queued (refused only when there is no usable queue).
A send while the adapter is not connected is also still refused (the `--ping` flow).

- Location: `$HERMES_MATRIX_OUTBOX_QUEUE`, else `$XDG_STATE_HOME/iris/matrix-outbox-queue`,
  else `~/.local/state/iris/matrix-outbox-queue`. State, not runtime, so it survives a
  reboot. The directory is 0700. One file per request, `<ns since epoch>-<sequence>-<room
  tag>.json`, written to a temporary name, synced and renamed (0600): a crash leaves a whole
  file or none. Temporary files older than a minute are removed once, when the gateway starts. The file holds the target, the text and `text_only` as the client sent them,
  so it holds message text: keep it out of backups and the vault. A file that cannot be read,
  and any other `*.json` file in the directory, is renamed `*.bad` and kept for a look, never
  retried.
- Order: a thread in the gateway drains the queue, oldest first, one room at a time (a room
  is the target without its thread; the home room counts as its own). While a room has queued
  requests, every later send to it goes behind them without being tried, so order is kept: one
  lock per room is held across the check, the attempt and the enqueue. Rooms wait independently.
  On unload the thread stops after the item it is on.
- Backoff: after a failed attempt a room waits 15 s, then 30, 60, 120, 240 and 300 s, each
  with up to 20 % jitter added; it resets when a request goes out. A gateway whose adapter is
  not connected counts as a failed attempt and keeps the queue. On a gateway start the thread
  resumes what is on disk.
- Max age: a request older than `$HERMES_MATRIX_OUTBOX_MAX_AGE` seconds (default 43200, 12 h)
  is dropped with one log line that names the target and the age, never the text. A queued
  request that the homeserver then refuses for a permanent reason is dropped the same way.
- Delay note: a request that waited more than 2 minutes is sent with a paragraph appended,
  `_(queued at 15:07)_` (italic Markdown; the date is added when it was another day). The text
  is otherwise unchanged and nothing is prefixed. A message of only `MEDIA:` lines gets none.
  Set `$HERMES_MATRIX_OUTBOX_DELAY_NOTE` to `0`, `off`, `false` or `no` to switch it off.
- Limits: at most 1000 requests wait; a send over that is refused ("the retry queue is full").
  Delivery is at least once: a crash between the send and the removal of its file can post it
  twice, and so can a send that timed out (60 s) or answered 502 or 504 after the homeserver
  had taken it. These settings are read from the gateway's environment (`~/.hermes/.env`).
- Unreachable for longer than the max age: those requests are gone, and the log says so.

Messages sent to Iris while the gateway restarts (the nightly update restarts it) are skipped
at start: the log says `initial sync skipped N message(s) older than startup`. Hermes can replay
them. In `~/.hermes/config.yaml` set:

    platforms:
      matrix:
        extra:
          catch_up_window_seconds: 900

900 covers the nightly update restart. The default is 0 (off). The value is clamped to 0 to
86400, and a bad value is read as 0 with a warning. With it on, Hermes saves a sync checkpoint
(`sync_token.json` in the Matrix store) and, at start, replays the messages from others that
arrived after the checkpoint and not longer ago than the window, at most the newest 20 per
room and 100 in all. Not replayed: a room joined since the checkpoint, a room whose timeline
the homeserver cut short ("limited"), and messages older than the window or the checkpoint,
which the log counts as skipped. It does not touch outgoing posts. It takes effect on the next
gateway restart; this repository does not change the setting.

The client: `iris-matrix-send` is a Rust binary (`services/iris-matrix-send`, on the
`libs/iris-matrix` client library and `libs/iris-core`). It replaced a Python script and behaves
the same: the options are read the way argparse read them (shortened long options, `-qt`,
`--opt=value`), the request goes out byte for byte as Python's `json.dumps` wrote it, and the
256 KiB limit is measured on those bytes. The Python script is gone; `cargo test -p iris-matrix-send`
runs the command against a fake outbox on a temporary socket. It differs from that script on
purpose in a few places: the timeout is one deadline for connect, write
and read together (the script waited up to the timeout at each step), a timeout of zero, below zero,
infinite or not a number is a usage error (the script crashed or never waited), stdin that is not
valid UTF-8 is a usage error, stdin is read only as far as the size limit, and a reply over
1 MiB is refused.

Setup: `deploy/voice/install.sh hermes-plugins` copies the plugin, builds the `iris-matrix-send`
package and installs the binary as `~/.local/bin/iris-matrix-send`. It cannot enable the
plugin, because that is a Hermes config edit: run `hermes plugins enable matrix-outbox` once,
then restart `hermes-gateway`. The server waits for the gateway runner to exist; an unload
(a plugin reload) closes its socket, a dead socket left by a stopped gateway is replaced, and
a socket another live server answers on is never taken over.

Limits: a Matrix target is a room id (`!id:server` or a v12 `!id`), not a room name or `#alias`. A
send waits at most 20 s behind another one and 60 s for itself, so every caller's timeout
(90 s in `iris-mail`, 120 s elsewhere) is longer: a failure the caller reports was not sent
later. A channel target (`push`, `telegram`...) is answered within its own budget (20 s by default, see "Other channels"), never the sum
of a push wait and a Matrix send. Text is copied into the room's (or thread's) gateway session, as `send_message`
does, so a reply in that thread sees what was posted.

`hermes-autoupdate` sends its report with `iris-matrix-send --text-only` after
`iris-matrix-send --ping` succeeds (retried for about 60 s, since the gateway restarts after an
update). It never uses `hermes send`. A report the gateway queues (the client exits 0 and says
`queued:`) counts as sent: the journal says "queued" instead of "sent" and no unsent file is kept. When the ping never succeeds, the report goes to the
journal and to `~/.local/state/hermes-autoupdate/unsent-report.txt`, the run exits 4 so the
unit shows as failed, and the next run that can send says that an earlier report was not
sent. A host whose gateway does not load the plugin therefore cannot report: install and
enable the plugin there first.

## Other channels: push and any gateway platform

The owner reads Iris wherever they chose at onboarding: the Matrix home room, the official Hermes
Mobile app, or another platform the Hermes gateway is connected to (telegram, discord, slack,
signal, ntfy, email...). A notification meant for the owner goes to `iris-matrix-send -t <target>`
(the same chokepoint, so every sender keeps one way to post).

Target grammar (the Rust client and the plugin accept exactly the same strings):

| Target | Goes to |
|---|---|
| `matrix`, `matrix:<room>[:<thread>]` | Matrix, as everywhere above (nothing changed) |
| `push` | the gateway's `push` platform (the Hermes Mobile app) |
| `<platform>` | that platform's home channel |
| `<platform>:<chat_id>` | that chat of that platform |

A platform is `^[a-z][a-z0-9_]{0,31}$` and not `matrix`. A chat id is one non-empty run without
white space or control characters: a plain chat id as the platform names it (`telegram:-100123`). A
thread or topic suffix is not split out; it is passed to the adapter as part of the id, which
the platform then refuses, so the send falls back. Anything else
(`Push`, `telegram:`, `tele gram`) is refused before it is sent.

The plugin sends the text through `runner.adapters[Platform(<platform>)]` on the gateway event
loop, like the Matrix adapter. Text only: such a request is always handled as `text_only`, so a
`MEDIA:` line is sent as plain text and nothing is uploaded, whatever the client asked. The chat
is the explicit `:<chat_id>`, else the platform's home channel from the gateway config
(`get_home_channel`), else, for `push` only, `$HERMES_MOBILE_PUSH_HOME_CHANNEL`, else `device`. A
platform other than `push` with neither a chat id nor a home channel is a definite failure
(below). `push` comes from the `hermes-mobile-app-connector` plugin, which keeps the full text in
a `push_delivery_*` session, so the app shows the whole message while the notification carries a
preview. A platform name Hermes does not know is a failure like any other, never an error: the
lookup of `Platform(<name>)` is guarded.

- Success: `{"ok": true, "result": {"success": true, "platform": "<platform>"}}`. The command
  prints `sent` (unless `-q`) and exits 0.
- Budget: a send waits at most `$HERMES_MATRIX_OUTBOX_CHANNEL_TIMEOUT` seconds (default 20; the
  older name `$HERMES_MATRIX_OUTBOX_PUSH_TIMEOUT` still works; the push adapter's own relay
  request times out at 15 s), so the caller always has an answer well inside its own timeout (the
  shortest is 30 s, `iris-presence`). The Matrix send's 60 s and 20 s waits never add to it,
  because a failed channel send is not sent to Matrix synchronously.
- Failed for certain (no such platform, adapter missing or not connected, no chat id, the adapter
  reports a failure, or it raises): the same text goes into the Matrix retry queue for the home
  room (text only; the delay note, backoff and max age above apply), and the reply is the queued
  shape with two keys added: `{"ok": true, "queued": true, "result": {"queued": true, "id":
  "...", "fallback": "matrix", "reason": "..."}}`. The reason names the platform (for example
  `the gateway's telegram adapter is missing or not connected`). The plugin logs one line naming
  the reason, never the text. The Rust client returns `Delivery::Fallback { reason, queued: true
  }`; the command exits 0, prints no `sent`, and writes the `queued:` line and then `fell back to
  Matrix: <reason>` to stderr. Only when there is no usable queue (none configured, full, or a
  text over 15000 bytes) is the text sent to Matrix synchronously, and the reply is the Matrix
  reply with `fallback` and `reason` added to its `result` (`{"ok": true, "result": {"success":
  true, "message_id": "...", "fallback": "matrix", "reason": "..."}}`; the command prints `sent`
  and the same stderr line). If that also fails, the reply is the normal refusal (exit 1).
- Still running at the budget: the text may yet arrive, so the gateway does not fall back (that
  could deliver it twice). The reply is `{"ok": true, "result": {"success": true, "platform":
  "<platform>", "uncertain": true, "reason": "<platform> send still running after 20s"}}`. The
  client returns `Delivery::Unconfirmed { reason }`; the command exits 0, prints `sent` (unless
  `-q`) and writes `push unconfirmed: <reason>` to stderr (the word `push` is fixed, whatever the
  platform). It is not retried: the text is delivered at most once.
- A channel request is never put in the retry queue itself; only the Matrix post made for a
  failed one is.
- Ping: `iris-matrix-send --ping -t <target>` for a channel target sends `{"type": "ping",
  "target": "<target>"}` and sends nothing. `{"ok": true}` means the send could go out now
  (`ready`). `{"ok": true, "fallback": "matrix", "reason": "..."}` means it could not but Matrix
  could: the command prints `ready` and the `fell back to Matrix:` line, exit 0. When neither
  could, exit 1 with the Matrix reason. A ping without a channel target (or with an invalid one)
  is the plain Matrix ping.
