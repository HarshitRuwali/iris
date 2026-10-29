#!/usr/bin/env python3
"""Latency report: P50 and P95 per answer path from the relay's "latency:" journal lines.

The relay logs one line per answered request (no transcript):
"latency: first_text= first_audio= synth= run= path= listen= fast=" and, for a local
command, "latency: local first_audio= path=local listen=", with " early=yes" after them when
the listener closed the capture early on the command, and " spec=adopted", "spec=stopped"
or "spec=restarted" when a Hermes run was held beside the fast tier (words, not times: they
are not reported). This reads those lines from stdin (journalctl output in the short-precise
format, or the plain log), or runs journalctl itself when --since is given, and prints one row per path (local, fast, lookup,
hermes; "unknown" for lines written before path existed) with the count and the P50 and
P95 of first_audio, listen, fast, synth and run, then a row for all paths. A field a line
does not carry (a "-", or one an older relay did not log) is left out of that row's
figures and shows blank when no line has it. Seconds throughout.

Usage: iris-latency [--since EXPR]
       journalctl --user -u iris-voice-relay -o short-precise | iris-latency
  --since   journalctl --since expression ("today", "2 hours ago", "2026-10-27 08:00");
            read the journal of the iris-voice-relay user unit instead of stdin
"""

import argparse
import math
import re
import subprocess
import sys

PATHS = ("local", "fast", "lookup", "hermes", "unknown")  # report order
FIELDS = ("first_audio", "listen", "fast", "synth", "run")  # report columns
JOURNAL_CMD = ["journalctl", "--user", "-u", "iris-voice-relay", "-o", "short-precise"]
LINE = re.compile(r"\blatency: (.*)$")
PAIR = re.compile(r"(\w+)=(\S+)")


def parse_line(line):
    """{"path": ..., field: seconds, ...} for a journal or log line holding a latency line,
    else None. Only fields with a number are kept; the path is the line's own, "local" for
    a local line that predates path, else "unknown"."""
    found = LINE.search(line)
    if found is None:
        return None
    body = found.group(1)
    row = {}
    for key, value in PAIR.findall(body):
        if key == "path":
            row["path"] = value
            continue
        try:
            number = float(value)
        except ValueError:
            continue  # "-": the stage did not happen
        if math.isfinite(number):  # "nan" or "inf" is a damaged line, not a time
            row[key] = number
    row.setdefault("path", "local" if body.startswith("local") else "unknown")
    return row


def percentile(values, p):
    """The `p` (0 to 1) percentile of `values`, by linear interpolation; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    at = (len(ordered) - 1) * p
    low = int(at)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


def summarize(rows):
    """[(path, count, {field: (p50, p95)})] for each path that has rows, in PATHS order
    (any other path word after them), then ("all", ...) over every row."""
    seen = {r["path"] for r in rows}
    order = [p for p in PATHS if p in seen] + sorted(seen - set(PATHS))
    groups = [(p, [r for r in rows if r["path"] == p]) for p in order]
    groups.append(("all", rows))
    return [(name, len(group), stats(group)) for name, group in groups if group]


def stats(rows):
    """{field: (p50, p95)} over `rows`, (None, None) for a field no row has."""
    out = {}
    for field in FIELDS:
        values = [r[field] for r in rows if field in r]
        out[field] = (percentile(values, 0.5), percentile(values, 0.95))
    return out


def cell(value):
    """A report figure: two decimals, blank when there is none."""
    return "" if value is None else f"{value:.2f}"


def render(summary):
    """The report as text: a header, then one row per summary entry."""
    cols = [f"{field}_{q}" for field in FIELDS for q in ("p50", "p95")]
    width = [len(c) + 2 for c in cols]
    lines = [f"{'path':<8}{'n':>5}" + "".join(f"{c:>{w}}" for c, w in zip(cols, width))]
    for name, count, by_field in summary:
        cells = [cell(v) for field in FIELDS for v in by_field[field]]
        lines.append(
            f"{name:<8}{count:>5}" + "".join(f"{c:>{w}}" for c, w in zip(cells, width))
        )
    return "\n".join(lines)


def journal_text(since, run=subprocess.run):
    """The relay unit's journal since `since` (a journalctl expression); `run` is replaced
    in tests. Raises RuntimeError with journalctl's complaint when it fails or cannot be
    started (not installed)."""
    try:
        done = run(
            [*JOURNAL_CMD, "--since", since, "--no-pager"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as e:
        raise RuntimeError(f"journalctl could not run: {e}") from e
    if done.returncode != 0:
        raise RuntimeError(f"journalctl failed: {done.stderr.strip()}")
    return done.stdout


def main(argv=None, stdin=None, run=subprocess.run):
    parser = argparse.ArgumentParser(
        prog="iris-latency", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument(
        "--since",
        help="read the relay's journal since this journalctl expression (default: stdin)",
    )
    args = parser.parse_args(argv)
    try:
        text = (
            journal_text(args.since, run) if args.since else (stdin or sys.stdin).read()
        )
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    rows = [r for r in map(parse_line, text.splitlines()) if r]
    if not rows:
        print("no latency lines found", file=sys.stderr)
        return 1
    print(render(summarize(rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
