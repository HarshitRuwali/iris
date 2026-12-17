"""Python's side of the wire invariants (invariants.rs beside it): one answer per input line.

`all` prints `json.dumps({"target": "matrix", "message": <every scalar value>})`, the
request the Python client builds for a message holding every character once (ASCII, one
line, without its newline). Any
other line is a hex-encoded UTF-8 target, answered with `<room>|<thread>` as the gateway
plugin's own `parse_target` reads it (`-` for none); a line `v:<hex target>` is answered `1` or `0`
as the plugin's own `valid_target` judges it; the plugin's file is the first argument.
Standard library only; run with `python3 -I`.
"""

import importlib.util
import json
import sys


def load_plugin(path):
    spec = importlib.util.spec_from_file_location("matrix_outbox", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PLUGIN = load_plugin(sys.argv[1])


def every_char():
    return "".join(chr(c) for c in range(0x110000) if not 0xD800 <= c <= 0xDFFF)


def answer(line):
    if line == "all":
        return json.dumps({"target": "matrix", "message": every_char()})
    if line.startswith("v:"):
        return (
            "1" if PLUGIN.valid_target(bytes.fromhex(line[2:]).decode("utf-8")) else "0"
        )
    room, thread = PLUGIN.parse_target(bytes.fromhex(line).decode("utf-8"))
    return f"{room or '-'}|{thread or '-'}"


for raw in sys.stdin:
    print("=" + answer(raw.strip()))
