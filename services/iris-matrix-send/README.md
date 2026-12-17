# iris-matrix-send

`iris-matrix-send [-q] [-t TARGET] [--text-only] [--] [MESSAGE]` and `iris-matrix-send --ping`:
the command every Iris program uses to post to Matrix, through the running Hermes gateway and
never `hermes send`. The message is the argument or, with none or `-`, stdin. `--socket PATH` and
`--timeout SECONDS` (default 120) are the other options; `iris-matrix-send --help` prints them all.

It is a Rust command, a drop-in for the Python client it replaced: the same options (parsed the
way argparse parsed them), the same text on stdout and stderr, the same exit status (0 sent or
ready, 1 refused or failed or not ready, 2 usage, 3 no gateway on the socket). One addition: a post
the gateway queued for a retry (the homeserver is unreachable) exits 0 with nothing on stdout and
the stderr line `queued: the homeserver is unreachable; the gateway will retry`. Another: `-t push`,
`-t <platform>` and `-t <platform>:<chat_id>` (telegram, discord, ntfy...) send the text (text
only) to the Hermes Mobile app or another platform the gateway is connected to; when the gateway
could not deliver it, it went to the Matrix home room, and the command still exits 0 and writes
the stderr line `fell back to Matrix: <reason>` (after `queued:` when the Matrix post is waiting
for a retry, and otherwise with `sent` on stdout). The protocol, the
typed errors and the timeouts are in the `iris-matrix` library; this crate is the command line
around it.

`cargo test -p iris-matrix-send` runs the command against a fake outbox on a temporary socket.
`deploy/voice/install.sh hermes-plugins` builds and installs it as `~/.local/bin/iris-matrix-send`.

- Behaviour, socket protocol and limits: [docs/voice/matrix-sends.md](../../docs/voice/matrix-sends.md)
