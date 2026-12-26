#!/usr/bin/env python3
"""One page of numbers for the voice loop, with a target beside each, to compare before and after a change.

  python3 -I tools/scorecard/scorecard.py [--since "7 days ago"] [--bench score.json --model NAME] [--json]

Live numbers come from the journals of the listener and the relay (no transcript is read or printed):

  wakes a day           captures the listener opened on the name
  wakes refused         share of the voice-checked wakes the voice check dropped as not the owner
  refused, tried again  refused wakes followed by another wake within REPEAT_S: a person who is
                        ignored repeats, a television does not, so this is the sign of a wrong refusal
  not caught            sessions Iris answered with "I did not catch that"
  first sound           p50 and p95 seconds from the end of the request to the first sound, per path
  fast tier errors      share of the hours with a relay line in which the local model failed

Bench numbers come from the `score.json` of tools/asr-bench for one candidate: word errors, lost speech,
false wakes and wake recall on the saved clips. A figure with nothing behind it prints as "-", never as 0.
"""

import argparse
import json
import pathlib
import re
import subprocess
import sys

_REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO / "services/iris-voice-relay"))
import iris_latency

REPEAT_S = 20
# metric -> (limit, True when lower is better). Goals to steer by, not promises.
TARGETS = {
    "wakes refused %": (20, True),
    "refused, tried again %": (2, True),
    "not caught a day": (1, True),
    "first sound local p50 s": (0.4, True),
    "first sound local p95 s": (1.0, True),
    "first sound hermes p50 s": (2.5, True),
    "first sound hermes p95 s": (5.0, True),
    "fast tier error hours %": (2, True),
    "bench word errors %": (25, True),
    "bench lost speech %": (5, True),
    "bench false wakes %": (1, True),
    "bench wake recall %": (97, False),
}
STAMPED = re.compile(r"(\d+(?:\.\d+)?) (.*)")
VOICE = re.compile(r"voiceprint: (\w+) score -?[\d.]+ .*?(dropped|his voice)")


def percent(part, whole):
    return round(100 * part / whole, 1) if whole else None


def stamped(text):
    """(unix seconds, message) of each line of journalctl -o short-unix; other lines are skipped."""
    for line in text.splitlines():
        found = STAMPED.match(line)
        if found:
            yield float(found[1]), found[2]


def live(listen, relay, days):
    """The live metrics from the two journals, `days` long."""
    wakes = sum(
        bool(re.search(r"\bWAKE\b", m) and "SHADOW" not in m)
        for _, m in stamped(listen)
    )
    checked, uncaught, hours, broken, rows = [], 0, set(), set(), []
    for t, m in stamped(relay):
        hours.add(int(t // 3600))
        if re.search(r"fast: (keepalive failed|off for|timed out)", m):
            broken.add(int(t // 3600))
        uncaught += "said not caught" in m
        found = VOICE.search(m)
        if found and found[1] == "wake":
            checked.append((t, found[2] == "dropped"))
        row = iris_latency.parse_line(m)
        if row:
            rows.append(row)
    refused = [t for t, dropped in checked if dropped]
    again = sum(any(0 < u - t <= REPEAT_S for u, _ in checked) for t in refused)
    out = {
        "wakes a day": round(wakes / days, 1),
        "wakes refused %": percent(len(refused), len(checked)),
        "refused, tried again %": percent(again, len(refused)),
        "not caught a day": round(uncaught / days, 1) if hours else None,
        "answers a day": round(len(rows) / days, 1),
        "fast tier error hours %": percent(len(broken), len(hours)),
    }
    for path, count, by_field in iris_latency.summarize(rows) if rows else []:
        if path != "all":
            for q, value in zip(("p50", "p95"), by_field["first_audio"]):
                out[f"first sound {path} {q} s"] = (
                    None if value is None else round(value, 2)
                )
            out[f"answers {path}"] = count
    return out


def bench(report):
    """The bench metrics of one candidate of a tools/asr-bench score.json."""
    a = report["all"]
    return {
        "bench word errors %": round(100 * a["wer"], 1),
        "bench lost speech %": percent(a["lost"], a["clips"] - a["silent_refs"]),
        "bench false wakes %": percent(a["false_wakes"], a["nowake_ref"]),
        "bench wake recall %": round(100 * a["wake_recall"], 1),
    }


def verdict(name, value):
    if value is None or name not in TARGETS:
        return ""
    limit, lower = TARGETS[name]
    return "ok" if (value <= limit if lower else value >= limit) else "MISS"


def render(metrics):
    lines = [f"{'metric':<28}{'now':>8}{'target':>9}"]
    for name, value in metrics.items():
        limit, lower = TARGETS.get(name, (None, True))
        goal = "" if limit is None else f"{'<=' if lower else '>='}{limit}"
        lines.append(
            f"{name:<28}{'-' if value is None else value:>8}{goal:>9}  {verdict(name, value)}".rstrip()
        )
    return "\n".join(lines)


def journal(unit, since):
    cmd = [
        "journalctl",
        "--user",
        "-u",
        unit,
        "--since",
        since,
        "-o",
        "short-unix",
        "--no-pager",
    ]
    done = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if done.returncode:
        raise SystemExit(f"scorecard: journalctl failed: {done.stderr.strip()}")
    return done.stdout


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--since",
        default="7 days ago",
        help="journalctl expression (default: 7 days ago)",
    )
    ap.add_argument("--bench", help="a score.json written by tools/asr-bench")
    ap.add_argument("--model", help="the candidate in --bench to report")
    ap.add_argument(
        "--json", action="store_true", help="print one JSON object, to keep and compare"
    )
    a = ap.parse_args(argv)
    if bool(a.bench) != bool(a.model):
        ap.error("--bench and --model go together")
    relay, listen = (
        journal("iris-voice-relay", a.since),
        journal("iris-listen", a.since),
    )
    times = [t for t, _ in stamped(listen + "\n" + relay)]
    if not times:
        raise SystemExit("scorecard: no journal lines in that period")
    metrics = live(listen, relay, max((max(times) - min(times)) / 86400, 1 / 24))
    if a.bench:
        report = json.loads(pathlib.Path(a.bench).read_text())["report"]
        if a.model not in report:
            raise SystemExit(
                f"scorecard: {a.model} is not in {a.bench}: {', '.join(report)}"
            )
        metrics.update(bench(report[a.model]))
    print(json.dumps(metrics) if a.json else render(metrics))
    return 0


if __name__ == "__main__":
    sys.exit(main())
