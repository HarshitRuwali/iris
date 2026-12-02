#!/usr/bin/env python3
"""Post a message to Matrix through the running Hermes gateway (matrix-outbox plugin).

    iris-matrix-send [-q] [-t|--to TARGET] [--text-only] [--] [MESSAGE]
    iris-matrix-send --ping

**This file is no longer installed.** The command `iris-matrix-send` is the Rust program in
services/iris-matrix-send (the protocol is in libs/iris-matrix). This Python client stays as the
reference: test_send_parity.py runs it and the Rust command against the same fake outbox and
requires the same exit status, request bytes, stdout and stderr, and test_outbox.py runs it
against the plugin. Change the two together.

A drop-in for the part of `hermes send` Iris's scripts use. TARGET defaults to "matrix"
(the home room); it is "matrix" or "matrix:<room>[:<thread>]". MESSAGE is the argument or,
without one (or when it is `-`), stdin; pass text that may start with `-` on stdin or after
`--`. MEDIA:/abs/path lines in the message attach files, as in `hermes send`, unless
--text-only is given: then the text is posted verbatim and nothing is uploaded (use it for
any text you did not write yourself, such as model or mail text).

--ping sends nothing: it exits 0 when the gateway could send right now (runner up, loop
running, Matrix adapter connected) and otherwise exits non-zero with the reason on stderr.

It never falls back to `hermes send`: a one-shot Hermes process shares the gateway's
Matrix encryption device and corrupts it (the phone shows "Waiting for this message").

Exit status: 0 sent (or, for --ping, ready); 1 the gateway refused or the send failed (or,
for --ping, is not ready); 2 usage error; 3 the socket is missing or refuses connections
(gateway not running or plugin not loaded).

Socket: --socket, else $HERMES_MATRIX_OUTBOX, else $XDG_RUNTIME_DIR/hermes-matrix-outbox.sock,
else /run/user/<uid>/hermes-matrix-outbox.sock. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys

MAX_REQUEST_BYTES = 256 * 1024


def default_socket() -> str:
    if os.environ.get("HERMES_MATRIX_OUTBOX"):
        return os.environ["HERMES_MATRIX_OUTBOX"]
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "hermes-matrix-outbox.sock")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"iris-matrix-send: {message}", file=sys.stderr)
        sys.exit(2)


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog="iris-matrix-send",
        description="Post to Matrix through the running Hermes gateway (never `hermes send`).",
    )
    p.add_argument(
        "-q", "--quiet", action="store_true", help="print nothing on success"
    )
    p.add_argument(
        "-t",
        "--to",
        dest="target",
        default="matrix",
        help="matrix or matrix:<room>[:<thread>] (default matrix)",
    )
    p.add_argument(
        "--socket",
        default=None,
        help="outbox socket (default: see the module docstring)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="seconds to wait for the send (default 120)",
    )
    p.add_argument(
        "--text-only",
        action="store_true",
        help="post the text verbatim: MEDIA: lines upload nothing",
    )
    p.add_argument(
        "--ping",
        action="store_true",
        help="send nothing; exit 0 when the gateway could send right now",
    )
    p.add_argument("message", nargs="?", help="the text; stdin when absent or '-'")
    return p


def read_line(s: socket.socket) -> bytes:
    """Read until a newline or the close."""
    buf = b""
    while b"\n" not in buf:
        chunk = s.recv(65536)
        buf += chunk
        if not chunk:
            break
    return buf


def exchange(path: str, payload: bytes, timeout: float) -> bytes:
    """Write the request line, read the reply line."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)  # nosafe: SAFE401
        s.sendall(payload)
        return read_line(s)


def request(
    path: str,
    target: str,
    message: str,
    timeout: float,
    text_only: bool = False,
) -> dict:
    """Send one request, return the reply. Raises OSError when the socket cannot be used."""
    body: dict = {"target": target, "message": message}
    if text_only:
        body["text_only"] = True
    return _reply(exchange(path, json.dumps(body).encode() + b"\n", timeout))


def ping(path: str, timeout: float) -> dict:
    """Ask whether the gateway could send now. Raises OSError when the socket cannot be used."""
    return _reply(exchange(path, b'{"type": "ping"}\n', timeout))


def _reply(buf: bytes) -> dict:
    if not buf.strip():
        return {
            "ok": False,
            "error": "the gateway closed the connection without a reply",
        }
    try:
        reply = json.loads(buf.split(b"\n", 1)[0])
    except ValueError:
        return {"ok": False, "error": "the gateway sent a reply that is not JSON"}
    return (
        reply if isinstance(reply, dict) else {"ok": False, "error": "unexpected reply"}
    )


def usage_problem(target: str, message: str) -> str:
    """Why the request cannot be sent, or "" when it can."""
    if not message.strip():
        return "the message is empty"
    if not (target == "matrix" or target.startswith("matrix:")):
        return "the target must be 'matrix' or 'matrix:<room>[:<thread>]'"
    # measured as sent: JSON escapes non-ASCII text (6 to 12 bytes a character) and newlines
    if (
        len(json.dumps({"target": target, "message": message}).encode()) + 1
        > MAX_REQUEST_BYTES
    ):
        return "the message is too large (256 KiB once JSON-encoded)"
    return ""


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    path = args.socket or default_socket()
    if args.ping:
        message = ""
    else:
        message = args.message if args.message not in (None, "-") else sys.stdin.read()
        problem = usage_problem(args.target, message)
        if problem:
            print(f"iris-matrix-send: {problem}", file=sys.stderr)
            return 2
    try:
        if args.ping:
            reply = ping(path, args.timeout)
        else:
            reply = request(path, args.target, message, args.timeout, args.text_only)
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        print(
            f"iris-matrix-send: no gateway at {path} ({type(exc).__name__}): the Hermes gateway is "
            "not running or the matrix-outbox plugin is not loaded. Not falling back to "
            "`hermes send`: a one-shot Hermes process corrupts the gateway's Matrix encryption device.",
            file=sys.stderr,
        )
        return 3
    except OSError as exc:  # includes a timeout
        print(
            f"iris-matrix-send: send failed ({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return 1
    if reply.get("ok"):
        if not args.quiet:
            print("ready" if args.ping else "sent")
        return 0
    fallback = "not ready" if args.ping else "send failed"
    print(f"iris-matrix-send: {reply.get('error', fallback)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
