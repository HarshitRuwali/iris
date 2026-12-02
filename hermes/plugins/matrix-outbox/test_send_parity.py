"""Run: python3 -I hermes/plugins/matrix-outbox/test_send_parity.py (from the repo root).

Cross-check of the two `iris-matrix-send` clients: the Python reference in this folder and the
Rust command that is installed under that name. Each case runs both with the same argument list
and stdin against its own fake outbox on a temporary socket, and the two must agree on the exit
status, the request lines the server received (byte for byte), stdout and stderr.

The Rust command is found through $IRIS_MATRIX_SEND_RUST, else the newest `iris-matrix-send` in
`debug/` or `release/` of $CARGO_TARGET_DIR or of the repository's `target/`. When there is none
(CI's Python job builds no Rust) the test prints why and exits 0: the Rust integration tests, which
always run, are the ones that cover the command; this test only keeps the two from drifting apart.

The argument-parsing cases follow Python 3.14's argparse, the version the box runs, and are
skipped on another one. Standard library only; the sockets live in a temporary directory, the
real gateway is never touched and `hermes` is never run.
"""

import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).parent
PYTHON_CLIENT = HERE / "iris_matrix_send.py"
REPO = HERE.parents[2]
ROOM = "matrix:!room:example.org:$thread"
LIMIT = 256 * 1024
FRAME = 36  # the request for the home room with an empty message


def find_rust_client():
    """The Rust command to compare with, or None."""
    given = os.environ.get("IRIS_MATRIX_SEND_RUST")
    if given:
        return pathlib.Path(given) if os.access(given, os.X_OK) else None
    targets = [pathlib.Path(t) for t in (os.environ.get("CARGO_TARGET_DIR"),) if t]
    found = [
        t / kind / "iris-matrix-send"
        for t in (*targets, REPO / "target")
        for kind in ("debug", "release")
        if os.access(t / kind / "iris-matrix-send", os.X_OK)
    ]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


class Outbox:
    """A fake outbox: records each request line and answers as `reply` says.

    reply: ("line", text), ("raw", bytes), ("close",), ("hold", seconds), ("absent",) for no
    socket at all and ("dead",) for a socket file nobody listens on.
    """

    def __init__(self, directory, reply):
        self.path = str(pathlib.Path(directory) / "s.sock")
        self.reply = reply
        self.requests = []
        self.server = None
        self.stopping = False

    def __enter__(self):
        kind = self.reply[0]
        if kind == "absent":
            return self
        self.server = socket.socket(socket.AF_UNIX)  # nosafe: SAFE401
        self.server.bind(self.path)
        if kind == "dead":
            self.server.close()
            self.server = None
            return self
        self.server.listen(8)
        self.server.settimeout(0.05)
        threading.Thread(target=self.accept_loop, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.stopping = True
        if self.server is not None:
            self.server.close()
        pathlib.Path(self.path).unlink(missing_ok=True)

    def accept_loop(self):
        while not self.stopping:
            conn = self.accept_one()
            if conn is not None:
                threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def accept_one(self):
        """The next connection, or None: nothing came within the poll time, or the socket was
        closed (the loop then ends because `stopping` is set)."""
        try:
            return self.server.accept()[0]
        except OSError:
            return None

    def handle(self, conn):
        with conn:
            conn.settimeout(10)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            self.requests.append(buf)
            kind = self.reply[0]
            if kind == "line":
                conn.sendall(self.reply[1].encode() + b"\n")
            elif kind == "raw":
                conn.sendall(self.reply[1])
            elif kind == "hold":
                time.sleep(self.reply[1])


OK = ("line", '{"ok": true, "result": {"success": true, "message_id": "$e"}}')
READY = ("line", '{"ok": true}')


def refuse(reason):
    return ("line", json.dumps({"ok": False, "error": reason}))


def run(command, argv, stdin, outbox):
    """Run one client; returns (exit status, requests, stdout, stderr)."""
    env = {
        "PATH": "/usr/bin:/bin",
        "COLUMNS": "80",
        "HERMES_MATRIX_OUTBOX": outbox.path,
    }
    done = subprocess.run(
        [*command, *argv],
        input=stdin,
        capture_output=True,
        env=env,
        check=False,
        timeout=60,
    )
    return (
        done.returncode,
        list(outbox.requests),
        done.stdout.decode(errors="replace"),
        done.stderr.decode(errors="replace"),
    )


def both(command_py, command_rs, argv, stdin, reply):
    """The two clients' results for one case, each against a fresh outbox on the same path (so
    the socket path in an error message is the same for both)."""
    results = []
    with tempfile.TemporaryDirectory(prefix="imx-parity-") as directory:
        for command in (command_py, command_rs):
            with Outbox(directory, reply) as outbox:
                results.append(run(command, argv, stdin, outbox))
    return results


def filler(char, count):
    return (char * count).encode()


def main_cases():
    """(argument list, stdin, reply): the scenarios of test_outbox.py and a few more."""
    at_limit = filler("x", LIMIT - FRAME)
    return [
        (["-t", ROOM, "--", "-dash first"], b"", OK),
        (["-q"], b"from stdin\n", OK),
        (["hi"], b"", OK),
        (["-q", "hi"], b"", refuse("boom")),
        (["hi"], b"", refuse("no such room")),
        (["hi"], b"", ("line", '{"ok": false}')),
        (["-t", "telegram:1", "hi"], b"", OK),
        (["-t", "telegram:1"], b"  ", OK),
        ([], b"  ", OK),
        ([""], b"", OK),
        (["  \t"], b"", OK),
        (["--bogus"], b"", OK),
        (["--timeout", "abc", "hi"], b"", OK),
        (["--ping"], b"", READY),
        (["-q", "--ping"], b"", READY),
        (["--ping", "-t", "telegram:1", ""], b"", READY),
        (["--ping", "hi"], b"", READY),
        (["--ping"], b"", refuse("the gateway's Matrix adapter is not connected")),
        (["--ping"], b"", ("line", '{"ok": false}')),
        (["--ping"], b"", ("absent",)),
        (["--ping"], b"", ("dead",)),
        (["hi"], b"", ("absent",)),
        (["hi"], b"", ("dead",)),
        (["--text-only", "MEDIA:/etc/hostname"], b"", OK),
        (["MEDIA:/etc/hostname"], b"", OK),
        (["-q", "--text-only", "-"], b"--not-a-flag\n", OK),
        (["-q", "-"], b"  ", OK),
        (["-q"], 'café \U0001f600\r\nq"b\\t\t\x7f\x01'.encode(), OK),
        (["-q"], b"a\r\nb\rc\n", OK),
        (["-q"], at_limit, OK),
        (["-q"], at_limit + b"x", OK),
        (["-q"], filler("é", 43_684), OK),
        (["-q"], filler("é", 43_685), OK),
        (["-q"], filler("न", 50_000), OK),
        (["-q"], filler("a", 200_000), OK),
        (["-q"], filler("\U0001f600", 21_000), OK),
        (["-q", "-t", "matrix:!r:x"], filler("a", LIMIT), OK),
        (["--timeout", "0.3", "hi"], b"", ("hold", 3)),
        (["--timeout", "0.3", "--ping"], b"", ("hold", 3)),
        (["-q", "hi"], b"", ("close",)),
        (["-q", "hi"], b"", ("raw", b"garbage\n")),
        (["-q", "hi"], b"", ("raw", b"[1]\n")),
        (["-q", "hi"], b"", ("raw", b"7\n")),
        (["-q", "hi"], b"", ("raw", b"\n")),
        (["-q", "hi"], b"", ("line", '{"ok": 1}')),
        (["-q", "hi"], b"", ("line", '{"ok": 0, "error": "zero"}')),
        (["-q", "hi"], b"", ("line", '{"ok": "", "error": ""}')),
        (["-q", "hi"], b"", ("line", '{"error": "no ok field"}')),
        (["-q", "hi"], b"", ("raw", b'{"ok": true}')),
        (["-q", "hi"], b"", ("raw", b'{"ok": true}\nsecond line\n')),
        (["-q", "hi"], b"", ("raw", b'  \n{"ok": true}\n')),
        (["-q", "hi"], b"", ("line", '{"ok": false, "error": "' + "é" + '"}')),
    ]


# Argument lists whose meaning is argparse's. Stdin holds a message for those that need it.
ARGPARSE_WORDS = [
    ["hi"],
    ["-q", "hi"],
    ["hi", "-q"],
    ["hi", "there"],
    ["--", "-x"],
    ["--", "a", "b"],
    ["a", "--", "b"],
    ["--", "--"],
    ["-"],
    ["-5"],
    ["-5x"],
    ["-.5"],
    ["-1e3"],
    ["-5 a"],
    ["-dash first"],
    ["-dash"],
    ["--tex", "hi"],
    ["--t", "hi"],
    ["--to", "matrix", "hi"],
    ["--to=matrix:!r", "hi"],
    ["-t=matrix", "hi"],
    ["-tmatrix", "hi"],
    ["-qt", "matrix", "hi"],
    ["-qtmatrix", "hi"],
    ["-qx", "hi"],
    ["-q=1", "hi"],
    ["--ping=1"],
    ["--quiet=1", "hi"],
    ["--ti", "5", "hi"],
    ["--timeout", "abc", "hi"],
    ["--timeout", "1_0", "hi"],
    ["--timeout", " 5 ", "hi"],
    ["--timeout", "5", "--timeout", "6", "hi"],
    ["-t"],
    ["-t", "--ping"],
    ["--socket"],
    ["--socket", "--ping"],
    ["--socket", "-x", "hi"],
    ["--bogus"],
    ["-x"],
    ["-t", "a", "-t", "b", "hi"],
    [""],
    ["--ping", "hi"],
    ["--ping", "-"],
    ["-p"],
    ["--s", "x", "hi"],
    ["--p"],
    ["--q", "hi"],
    ["-q", "-q", "hi"],
    ["--text-only=x"],
    ["--text", "hi"],
    ["-t", "matrix", "--", "-q"],
    ["-tq", "hi"],
    ["-t-q", "hi"],
    ["-t", "-q", "hi"],
    ["-t", "--", "x", "hi"],
    ["--socket", "--", "hi"],
    ["hi", "--"],
    ["--", "hi", "--"],
    ["-q", "--", "hi"],
    ["--", "--", "hi"],
    ["hi", "--", "-q"],
    ["--ping", "--", "x"],
    ["--", "-t", "x"],
    ["-q", "--"],
    ["--"],
    ["-.a"],
    ["-a5"],
    ["-5", "-6"],
    ["-", "-"],
    ["-", "x"],
    ["x", "-"],
    ["--=x"],
    ["--ti=5", "hi"],
    ["-t", "x", "y"],
    ["-qq"],
    ["-ht"],
    ["-tq=x", "hi"],
    ["-q-t", "hi"],
    ["--quiet", "--quiet", "hi"],
    ["--Quiet", "hi"],
    ["-Q"],
    ["--text_only", "hi"],
    ["--t", "-h"],
    ["hi", "--t=x"],
    ["--socket="],
    ["-q", "--text-only", "--ping", "hi"],
    ["hi", "--ping", "--text-only", "-q"],
]

HELP_WORDS = [
    ["-h"],
    ["--help"],
    ["--he"],
    ["--bogus", "-h"],
    ["-qh"],
    ["-hq"],
    ["hi", "-h"],
    ["-h", "--t"],
]


def argparse_cases():
    """(argument list, stdin, reply) for the argparse cases and, apart, for the help cases."""
    words = [(argv, b"from stdin\n", OK) for argv in ARGPARSE_WORDS]
    helps = [(argv, b"", OK) for argv in HELP_WORDS]
    return words, helps


def differences():
    """Cases where Python fails with a traceback and Rust refuses cleanly: (argv, stdin, what).

    Not listed: stdin that is not UTF-8. Python's reading of it depends on the locale (strict
    decoding crashes, the C locale's surrogateescape sends it on), so there is nothing fixed to
    compare; the Rust command refuses it with status 2."""
    return [
        (["--timeout", "-1", "hi"], b"", "a negative timeout"),
        (["--timeout", "nan", "hi"], b"", "a timeout that is not a number"),
        (["--timeout", "inf", "hi"], b"", "an infinite timeout"),
    ]


def describe(result):
    code, requests, stdout, stderr = result
    return f"exit {code}, requests {requests!r}, stdout {stdout!r}, stderr {stderr!r}"


def check_pairs(label, cases, command_py, command_rs, failures, compare_stdout=True):
    for argv, stdin, reply in cases:
        py, rs = both(command_py, command_rs, argv, stdin, reply)
        if not compare_stdout:
            py, rs = (py[0], py[1], py[2][:20], ""), (rs[0], rs[1], rs[2][:20], "")
        if py != rs:
            shown = (
                argv if len(stdin) < 40 else [*argv, f"<{len(stdin)} bytes on stdin>"]
            )
            failures.append(
                f"{label} {shown!r} reply {reply[0]}:\n  python: {describe(py)[:400]}\n  rust:   {describe(rs)[:400]}"
            )


def check_differences(command_py, command_rs, failures):
    for argv, stdin, what in differences():
        py, rs = both(command_py, command_rs, argv, stdin, OK)
        if not (py[0] == 1 and "Traceback" in py[3]) or rs[0] != 2 or rs[1]:
            failures.append(
                f"difference ({what}) is no longer: python {py[0]}, rust {rs[0]}, rust requests {rs[1]!r}"
            )


def main():
    rust = find_rust_client()
    if rust is None:
        print(
            "skipped: no Rust iris-matrix-send found (build it with `cargo build -p iris-matrix-send`, "
            "or set IRIS_MATRIX_SEND_RUST); the Rust integration tests cover the command on their own"
        )
        return 0
    command_py = [sys.executable, "-I", str(PYTHON_CLIENT)]
    command_rs = [str(rust)]
    failures = []
    main_set = main_cases()
    check_pairs("main", main_set, command_py, command_rs, failures)
    checked = len(main_set)
    note = ""
    if sys.version_info[:2] == (3, 14):
        words, helps = argparse_cases()
        check_pairs("argparse", words, command_py, command_rs, failures)
        check_pairs(
            "help", helps, command_py, command_rs, failures, compare_stdout=False
        )
        check_differences(command_py, command_rs, failures)
        checked += len(words) + len(helps) + len(differences())
    else:
        note = f" (argparse cases skipped on Python {sys.version_info[0]}.{sys.version_info[1]}, they follow 3.14)"
    for failure in failures:
        print("FAIL:", failure)
    status = "all agree" if not failures else f"{len(failures)} differ"
    print(f"ok: send parity against {rust}: {checked} cases, {status}{note}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
