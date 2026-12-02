# iris-matrix-send

`iris-matrix-send [-q] [-t TARGET] [--text-only] [--] [MESSAGE]` and `iris-matrix-send --ping`:
the command every Iris program uses to post to Matrix, through the running Hermes gateway and
never `hermes send`. The message is the argument or, with none or `-`, stdin. `--socket PATH` and
`--timeout SECONDS` (default 120) are the other options; `iris-matrix-send --help` prints them all.

It is a Rust command, a drop-in for the Python client it replaced: the same options (parsed the
way argparse parsed them), the same text on stdout and stderr, the same exit status (0 sent or
ready, 1 refused or failed or not ready, 2 usage, 3 no gateway on the socket). The protocol, the
typed errors and the timeouts are in the `iris-matrix` library; this crate is the command line
around it. The Python client stays in `hermes/plugins/matrix-outbox/iris_matrix_send.py` as the
reference that `test_send_parity.py` runs next to this command; it is no longer installed.

`cargo test -p iris-matrix-send` runs the command against a fake outbox on a temporary socket.
`deploy/voice/install.sh hermes-plugins` builds and installs it as `~/.local/bin/iris-matrix-send`.

- Behaviour, socket protocol and limits: [docs/voice/matrix-sends.md](../../docs/voice/matrix-sends.md)
