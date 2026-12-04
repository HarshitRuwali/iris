"""Python's side of the text invariants (invariants.rs beside it): one answer per input line.

`space` prints the code points for which `str.isspace()` is true, `ends` the ones that end a
line for `str.splitlines()`, both as comma-separated hex. Any other line is a hex-encoded UTF-8
string, answered with `<splitlines pieces, hex, comma-separated>|<strip(), hex>`. Standard
library only; run with `python3 -I`.
"""

import sys

SCALARS = [c for c in range(0x110000) if not 0xD800 <= c <= 0xDFFF]


def code_points(keep):
    return ",".join(f"{c:x}" for c in SCALARS if keep(chr(c)))


def answer(line):
    if line == "space":
        return code_points(str.isspace)
    if line == "ends":
        return code_points(lambda c: len(("a" + c + "b").splitlines()) == 2)
    text = bytes.fromhex(line).decode("utf-8")
    pieces = ",".join(p.encode("utf-8").hex() for p in text.splitlines())
    return f"{pieces}|{text.strip().encode('utf-8').hex()}"


for raw in sys.stdin:
    print("=" + answer(raw.strip()))
