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
`hermes-autoupdate`. `matrix` is the home room, `matrix:<room>:$<event>` a thread. A target other than
`matrix` or `matrix:<room>[:<thread>]`, an empty message and a request over 256 KiB are
refused, and so is every request while the Matrix adapter is not connected (a restart or a
reconnect): Hermes's `send_message` tool would fall back to a one-shot connect then, and from
a thread other than the gateway loop it cannot use the live adapter at all, so the plugin does
not call it. `iris-matrix-send --ping` sends nothing: it asks the plugin whether it could send
right now (the gateway runner is up, its loop is running, the Matrix adapter is connected) and
prints the reason when it could not. Exit status: 0 sent (or ready), 1 refused, failed or not
ready, 2 usage, 3 no socket (gateway down or plugin not loaded). The client never falls back
to `hermes send`.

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

Limits: a target is a room id (`!id:server` or a v12 `!id`), not a room name or `#alias`. A
send waits at most 20 s behind another one and 60 s for itself, so every caller's timeout
(90 s in `iris-mail`, 120 s elsewhere) is longer: a failure the caller reports was not sent
later. Text is copied into the room's (or thread's) gateway session, as `send_message`
does, so a reply in that thread sees what was posted.

`hermes-autoupdate` sends its report with `iris-matrix-send --text-only` after
`iris-matrix-send --ping` succeeds (retried for about 60 s, since the gateway restarts after an
update). It never uses `hermes send`. When the ping never succeeds, the report goes to the
journal and to `~/.local/state/hermes-autoupdate/unsent-report.txt`, the run exits 4 so the
unit shows as failed, and the next run that can send says that an earlier report was not
sent. A host whose gateway does not load the plugin therefore cannot report: install and
enable the plugin there first.
