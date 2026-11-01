"""Run: python3 -I services/iris-voice-relay/tests/test_latency.py (from the repo root).

The latency report (iris_latency.py): both forms of the relay's "latency:" line, lines from
before the path fields existed, the percentiles, the per-path rows and the all-paths row,
blank cells for a field no line has, and --since running journalctl. The fixture is made up:
no journal, no transcript. No network and no journalctl: the command runner is a fake.
"""

import importlib.util
import io
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("iris_latency", HERE / "iris_latency.py")
lat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lat)

STAMP = "Oct 14 00:08:34.090592 host python3[123]: 00:08:34 "
FIXTURE = "\n".join(
    [
        STAMP + "something else: path=hermes",
        STAMP + "latency: local first_audio=0.40 path=local listen=1.10",
        STAMP + "latency: local first_audio=0.60 path=local listen=1.30",
        STAMP
        + "latency: first_text=0.90 first_audio=1.00 synth=0.30 run=1.20 path=fast listen=1.50 fast=0.70",
        STAMP
        + "latency: first_text=1.90 first_audio=2.00 synth=0.30 run=2.20 path=fast listen=1.70 fast=0.90",
        STAMP
        + "latency: first_text=4.00 first_audio=4.50 synth=0.50 run=9.00 path=lookup listen=1.20 fast=0.60",
        STAMP
        + "latency: first_text=3.00 first_audio=3.50 synth=0.40 run=8.00 path=hermes fast=1.00",
        STAMP
        + "latency: first_text=- first_audio=- synth=- run=5.00 path=hermes listen=1.00",
        # lines from before the path fields existed
        STAMP + "latency: first_text=2.00 first_audio=2.50 synth=0.20 run=4.00",
        "00:08:35 latency: local first_audio=0.50",
    ]
)


def check(cond, msg):
    if not cond:
        sys.exit(f"FAIL {msg}")


def near(a, b):
    return a is not None and abs(a - b) < 1e-9


def check_spec_lines():
    # spec= names what became of the held Hermes run: a word, kept out of the figures
    for word in ("adopted", "stopped", "restarted"):
        spec = lat.parse_line(
            STAMP
            + "latency: first_text=2.10 first_audio=2.40 synth=0.30 run=3.00 "
            + f"path=hermes listen=1.00 fast=1.40 spec={word}"
        )
        check(
            spec
            == {
                "first_text": 2.1,
                "first_audio": 2.4,
                "synth": 0.3,
                "run": 3.0,
                "path": "hermes",
                "listen": 1.0,
                "fast": 1.4,
            },
            f"spec={word} line: {spec}",
        )


def test_parse():
    check(lat.parse_line("no latency here") is None, "a foreign line parsed")
    check(lat.parse_line(STAMP + "fast: route answer") is None, "a fast: line parsed")
    new = lat.parse_line(FIXTURE.splitlines()[3])
    check(
        new
        == {
            "first_text": 0.9,
            "first_audio": 1.0,
            "synth": 0.3,
            "run": 1.2,
            "path": "fast",
            "listen": 1.5,
            "fast": 0.7,
        },
        f"new form: {new}",
    )
    local = lat.parse_line(FIXTURE.splitlines()[1])
    check(
        local == {"first_audio": 0.4, "path": "local", "listen": 1.1}, f"local: {local}"
    )
    early = lat.parse_line(
        STAMP + "latency: local first_audio=0.35 path=local listen=0.90 early=yes"
    )
    check(
        early == {"first_audio": 0.35, "path": "local", "listen": 0.9},
        f"early=yes line: {early}",
    )
    check_spec_lines()
    dashes = lat.parse_line(FIXTURE.splitlines()[7])
    check(
        "first_audio" not in dashes and dashes["run"] == 5.0, f"dashes kept: {dashes}"
    )
    check(
        "listen" not in lat.parse_line(FIXTURE.splitlines()[6]),
        "absent listen invented",
    )
    old = lat.parse_line(FIXTURE.splitlines()[8])
    check(old["path"] == "unknown" and old["run"] == 4.0, f"old form: {old}")
    damaged = lat.parse_line(STAMP + "latency: first_text=nan first_audio=inf run=2.00")
    check(damaged == {"run": 2.0, "path": "unknown"}, f"non-finite kept: {damaged}")
    old_local = lat.parse_line(FIXTURE.splitlines()[9])
    check(old_local == {"first_audio": 0.5, "path": "local"}, f"old local: {old_local}")


def test_percentile():
    check(lat.percentile([], 0.5) is None, "empty")
    check(near(lat.percentile([2.0], 0.95), 2.0), "one value")
    check(near(lat.percentile([1.0, 3.0], 0.5), 2.0), "interpolated median")
    check(near(lat.percentile([5, 1, 3, 2, 4], 0.5), 3.0), "unsorted median")
    check(near(lat.percentile(list(range(1, 22)), 0.95), 20.0), "p95 of 1..21")


def test_summary():
    rows = [r for r in map(lat.parse_line, FIXTURE.splitlines()) if r]
    check(len(rows) == 9, f"rows: {len(rows)}")
    summary = lat.summarize(rows)
    names = [name for name, _, _ in summary]
    check(names == ["local", "fast", "lookup", "hermes", "unknown", "all"], f"{names}")
    by = {name: (n, st) for name, n, st in summary}
    check(by["local"][0] == 3 and by["all"][0] == 9, f"counts: {by}")
    check(near(by["local"][1]["first_audio"][0], 0.5), "local p50")
    check(near(by["local"][1]["listen"][0], 1.2), "local listen p50")
    check(by["local"][1]["fast"] == (None, None), "local has no fast time")
    check(near(by["fast"][1]["fast"][0], 0.8), "fast p50 of fast")
    check(near(by["fast"][1]["first_audio"][1], 1.95), "fast p95 of first_audio")
    # hermes: one line had "-" for first_audio, so only one value counts
    check(near(by["hermes"][1]["first_audio"][0], 3.5), "dash left out")
    check(near(by["hermes"][1]["run"][0], 6.5), "hermes run p50")
    check(by["unknown"][1]["listen"] == (None, None), "unknown has no listen")


def test_render():
    rows = [r for r in map(lat.parse_line, FIXTURE.splitlines()) if r]
    text = lat.render(lat.summarize(rows))
    lines = text.splitlines()
    check(len(lines) == 7, f"header + 6 rows, got {len(lines)}:\n{text}")
    check(lines[0].split()[:3] == ["path", "n", "first_audio_p50"], lines[0])
    local = lines[1].split()
    check(local[:3] == ["local", "3", "0.50"], f"local row: {lines[1]}")
    check(lines[-1].startswith("all"), lines[-1])
    # a row with no figure for a column leaves it blank, so it has fewer cells than the header
    check(
        len(local) < len(lines[0].split()), "local row not blank where fast is absent"
    )


def test_main_stdin():
    out = io.StringIO()
    real = sys.stdout
    sys.stdout = out
    try:
        code = lat.main([], stdin=io.StringIO(FIXTURE))
    finally:
        sys.stdout = real
    check(
        code == 0 and "hermes" in out.getvalue(), f"stdin run: {code} {out.getvalue()}"
    )
    sys.stdout = io.StringIO()
    err = io.StringIO()
    real_err, sys.stderr = sys.stderr, err
    try:
        empty = lat.main([], stdin=io.StringIO("nothing here\n"))
    finally:
        sys.stdout, sys.stderr = real, real_err
    check(empty == 1 and "no latency lines" in err.getvalue(), "empty input")


def test_since():
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=FIXTURE, stderr="")

    real, sys.stdout = sys.stdout, io.StringIO()
    try:
        code = lat.main(["--since", "2 hours ago"], run=fake)
    finally:
        sys.stdout = real
    check(code == 0, f"--since exit {code}")
    check(
        calls[0][:6]
        == ["journalctl", "--user", "-u", "iris-voice-relay", "-o", "short-precise"]
        and calls[0][6:8] == ["--since", "2 hours ago"],
        f"command: {calls}",
    )

    def broken(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no journal")

    real_err, sys.stderr = sys.stderr, io.StringIO()
    try:
        code = lat.main(["--since", "today"], run=broken)
    finally:
        sys.stderr = real_err
    check(code == 1, "a failing journalctl exits 1")

    def missing(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    real_err, sys.stderr = sys.stderr, io.StringIO()
    try:
        code = lat.main(["--since", "today"], run=missing)
        said = sys.stderr.getvalue()
    finally:
        sys.stderr = real_err
    check(
        code == 1 and "journalctl could not run" in said, f"missing journalctl: {said}"
    )


def test_help():
    try:
        real, sys.stdout = sys.stdout, io.StringIO()
        try:
            lat.main(["--help"])
        finally:
            help_text, sys.stdout = sys.stdout.getvalue(), real
    except SystemExit as e:
        check(e.code == 0, "--help exits 0")
    check("--since" in help_text, "--help names --since")


test_parse()
test_percentile()
test_summary()
test_render()
test_main_stdin()
test_since()
test_help()
print("ok: the latency report (both line forms, old lines, percentiles, rows, --since)")
