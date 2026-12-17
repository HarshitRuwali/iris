# iris-matrix

A client for the matrix-outbox socket, the way Iris programs post to Matrix. The gateway's
`matrix-outbox` plugin serves a Unix socket and takes one JSON line per request; `Client` speaks
that protocol and nothing else, and never falls back to `hermes send`.

- `Target`: the home room, a room or a thread, built from parts (`Target::room`, `Target::thread`)
  or from a string with the check the client applies (`Target::parse`: `matrix` or `matrix:...`).
- `Client::send(target, text, text_only, timeout)` and `Client::ping(timeout)`: the timeout covers
  the whole exchange, connect included, so nothing blocks for good. `send` returns a `Delivery`:
  `Sent`, or `Queued` when the homeserver was unreachable and the gateway will retry the post
  (an `ok` reply with `"queued": true`). `Queued` is not an error and not yet delivered.
- `Error`: typed failures that map one to one onto the exit status of `iris-matrix-send`
  (1 refused or failed, 2 never sent, 3 nothing answers on the socket).
- `work_target(data_dir)`: the room work content goes to (`<data dir>/work-room`), or `None` when
  it must be posted nowhere. It is the posting rule only; whether a session is work is the relay's call.
- `socket_path(env)`: `HERMES_MATRIX_OUTBOX`, else `$XDG_RUNTIME_DIR/hermes-matrix-outbox.sock`,
  else `/run/user/<uid>/hermes-matrix-outbox.sock`.

The bytes are written as Python's `json.dumps` writes them, so the plugin reads the same request
from either client. `cargo test -p iris-matrix` needs no gateway: its sockets are in a scratch directory.

- The protocol and the limits: [docs/voice/matrix-sends.md](../../docs/voice/matrix-sends.md)
