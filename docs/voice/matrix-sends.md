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
[--] [MESSAGE]` (message from stdin when absent; `--socket PATH`, `--timeout SECONDS`) writes
one JSON line `{"target", "message"}`. The plugin runs the send on the gateway's event loop
with the gateway's own connected Matrix adapter, one send at a time: the text first, then each
`MEDIA:<path>` line as an upload (audio as a voice message), through Hermes's media path
filter. `matrix` is the home room, `matrix:<room>:$<event>` a thread. A target other than
`matrix` or `matrix:<room>[:<thread>]`, an empty message and a request over 256 KiB are
refused, and so is every request while the Matrix adapter is not connected (a restart or a
reconnect): Hermes's `send_message` tool would fall back to a one-shot connect then, and from
a thread other than the gateway loop it cannot use the live adapter at all, so the plugin does
not call it. Exit status: 0 sent, 1 refused or failed, 2 usage, 3 no socket (gateway down or
plugin not loaded). The client never falls back to `hermes send`.

Setup: `deploy/voice/install.sh hermes-plugins` copies the plugin and the client. It cannot enable the
plugin, because that is a Hermes config edit: run `hermes plugins enable matrix-outbox` once,
then restart `hermes-gateway`. The server waits for the gateway runner to exist; an unload
(a plugin reload) closes its socket, a dead socket left by a stopped gateway is replaced, and
a socket another live server answers on is never taken over.

Limits: a target is a room id (`!id:server` or a v12 `!id`), not a room name or `#alias`. A
send waits at most 20 s behind another one and 60 s for itself, so every caller's timeout
(90 s in `iris-mail`, 120 s elsewhere) is longer: a failure the caller reports was not sent
later. Text is copied into the room's (or thread's) gateway session, as `send_message`
does, so a reply in that thread sees what was posted.

`hermes-autoupdate` uses the client on a host where the socket exists, and `hermes send -t
matrix` on a host without the plugin (with the risk it always had there while that gateway
runs Matrix). When the client finds nothing answering on the socket (exit 3: the gateway is
down or the plugin did not start), the report goes out with `hermes send` instead, because
that report matters most then and a dead gateway holds no device to race.
