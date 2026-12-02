"""Source: "Iris this week", once a week at WEEKLY_AT (default Sunday 20:00), Matrix only.

The last seven days, today included, from the journals: wakes per day, false wakes (sessions
dropped as background audio), the local, fast, lookup and Hermes split of the answers, the
first-audio P50 and P95 per path (from the relay's `latency:` lines, computed by
iris_latency.py), ASR retries and failed Hermes runs. Counts only. Never spoken, and it
carries no work content.
"""

import datetime
from collections import Counter

import iris_notify_journal as journal
from iris_notify_core import Notice
from iris_notify_wrap import due_at

PATH_ORDER = ("local", "fast", "lookup", "hermes")


def week_start(local):
    """Midnight six days before `local`: the first of the seven days reported."""
    first = local - datetime.timedelta(days=6)
    return first.replace(hour=0, minute=0, second=0, microsecond=0)


def per_day(wakes, first):
    """[(label, count)] for the seven days from `first`."""
    days = Counter(w.date() for w in wakes)
    out = []
    for i in range(7):
        day = (first + datetime.timedelta(days=i)).date()
        out.append((day.strftime("%a"), days[day]))
    return out


def seconds(value):
    return f"{value:.1f}"


def compose(counts, latency, first, last):
    """The summary text. `latency` is {path: (count, p50, p95)} from latency_by_path."""
    head = f"Iris this week ({first:%a %d %b} to {last:%a %d %b})"
    if counts is None:
        return head + "\nThe journals could not be read, so no counts."
    days = ", ".join(f"{label} {n}" for label, n in per_day(counts["wakes"], first))
    answers = counts["answers"]
    order = [p for p in PATH_ORDER if answers[p]] + sorted(
        set(answers) - set(PATH_ORDER)
    )
    split = ", ".join(f"{p} {answers[p]}" for p in order) or "none"
    lines = [
        head,
        f"Wakes: {len(counts['wakes'])} ({days})",
        f"False wakes (dropped as background audio): {counts['background_drops']}",
        f"Answers: {sum(answers.values())} ({split})",
    ]
    if latency:
        shown = [p for p in (*PATH_ORDER, *sorted(latency)) if p in latency]
        parts = [
            f"{p} {seconds(latency[p][1])}/{seconds(latency[p][2])} s"
            for p in dict.fromkeys(shown)
        ]
        lines.append("First audio P50/P95: " + ", ".join(parts))
    lines.append(f"ASR retries: {counts['asr_retries']}")
    lines.append(f"Failures: {counts['run_failed']} Hermes runs failed")
    return "\n".join(lines)


def build(cfg, deps):
    """The weekly summary as it reads now, due or not."""
    local = deps.clock.local()
    first = week_start(local)
    counts = journal.collect(deps, first.strftime("%Y-%m-%d %H:%M:%S"))
    latency = {}
    if counts is not None:
        module = journal.load_latency(cfg.latency_dir)
        latency = journal.latency_by_path(counts["latency_lines"], module)
    return compose(counts, latency, first, local)


def collect(cfg, deps, state):
    st = state.section("weekly")
    local = deps.clock.local()
    weekday, hour, minute = cfg.weekly_at
    week = local.strftime("%G-W%V")
    if st.get("last_week") == week or local.weekday() != weekday:
        return []
    if not due_at(local, (hour, minute)):
        return []
    st["last_week"] = week
    return [Notice("weekly", build(cfg, deps), key=week)]


def next_due(cfg, local):
    """When the next weekly summary is due, a datetime."""
    weekday, hour, minute = cfg.weekly_at
    ahead = (weekday - local.weekday()) % 7
    when = (local + datetime.timedelta(days=ahead)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    return when if when > local else when + datetime.timedelta(days=7)
