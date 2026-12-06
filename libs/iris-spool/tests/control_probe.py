"""Python's side of the spool invariants (invariants.rs beside it): one answer per input line.

Each line is `<kind>:<hex of UTF-8 text>`:

- `f`: `float(text.strip())` as the 16 hex digits of its IEEE bits, `nan` for any NaN, `-`
  when Python raises;
- `c`: the relay's own `call_until(text, 1000.0)` (its source, executed), the same way;
- `d`: the relay's reading of a `.duck` file holding `text`: its own `DUCK_PERCENT` pattern
  (taken from the relay's source, the first argument) and the `> 100` check, `-` when ignored;
- `j`: `bool(json.loads(text))` as `T` or `F`, `-` when Python cannot parse it.

Standard library only; run with `python3 -I`.
"""

import ast
import json
import math
import pathlib
import re
import struct
import sys


def relay_pattern(path, name):
    """The `re.compile` literal assigned to `name` at the top level of the relay's source."""
    tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return re.compile(ast.literal_eval(node.value.args[0]))
    raise SystemExit(f"{name} not found in {path}")


def relay_function(path, name):
    """The top-level function `name` of the relay's source, compiled on its own."""
    source = pathlib.Path(path).read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            scope = {"math": math}
            exec(ast.get_source_segment(source, node), scope)  # noqa: S102  # the relay's own code
            return scope[name]
    raise SystemExit(f"{name} not found in {path}")


DUCK_PERCENT = relay_pattern(sys.argv[1], "DUCK_PERCENT")
CALL_UNTIL = relay_function(sys.argv[1], "call_until")


def bits(value):
    if value is None:
        return "-"
    return "nan" if math.isnan(value) else struct.pack(">d", value).hex()


def as_float(text):
    try:
        return bits(float(text.strip()))
    except ValueError:
        return "-"


def as_duck(text):
    found = DUCK_PERCENT.fullmatch(text)
    if found is None or int(found.group(1)) > 100:
        return "-"
    return str(int(found.group(1)))


def as_truth(text):
    try:
        value = json.loads(text)
    except ValueError:
        return "-"
    return "T" if value else "F"


KINDS = {
    "f": as_float,
    "c": lambda text: bits(CALL_UNTIL(text, 1000.0)),
    "d": as_duck,
    "j": as_truth,
}

for raw in sys.stdin:
    kind, _, data = raw.strip().partition(":")
    print("=" + KINDS[kind](bytes.fromhex(data).decode("utf-8")))
