"""Source: the end-of-day wrap, once a day at WRAP_AT (default 21:30), Matrix only.

Today's counts from the journals (wakes, commands, Hermes runs, failures) and the T3
threads this notifier saw finish today. Counts only, no words of his. It is never spoken
and never carries work content: finished work threads are not counted. If the journals
cannot be read the wrap says so instead of guessing.
"""

import datetime

import iris_notify_journal as journal
from iris_notify_core import Notice

WINDOW_S = (
    3 * 3600
)  # a wrap that is more than this late is skipped, not sent at midnight


def due_at(local, hm, window_s=WINDOW_S):
    """True from the minute (hour, minute) `hm` for `window_s` seconds, on this local day."""
    start = local.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    return 0 <= (local - start).total_seconds() < window_s


def plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def compose(counts, finished):
    """The wrap text from journal counts (None when unreadable) and the day's T3 counts."""
    t3 = ""
    if finished and (finished["done"] or finished["error"]):
        t3 = f" T3: {finished['done']} finished, {finished['error']} failed."
    if counts is None:
        return "Iris today: the journals could not be read, so no counts." + t3
    answers = counts["answers"]
    split = ", ".join(f"{answers[p]} {p}" for p in sorted(answers) if answers[p])
    commands = plural(sum(answers.values()), "command")
    commands += f" ({split})" if split else ""
    return (
        f"Iris today: {plural(len(counts['wakes']), 'wake')}, {commands}, "
        f"{plural(counts['runs'], 'Hermes run')}, "
        f"{plural(counts['run_failed'], 'failure')}." + t3
    )


def build(deps, state):
    """The wrap as it reads now, due or not."""
    local = deps.clock.local()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    counts = journal.collect(deps, midnight.strftime("%Y-%m-%d %H:%M:%S"))
    finished = state.section("t3").get("finished", {}).get(local.strftime("%Y-%m-%d"))
    return compose(counts, finished)


def collect(cfg, deps, state):
    st = state.section("wrap")
    local = deps.clock.local()
    day = local.strftime("%Y-%m-%d")
    if st.get("last_day") == day or not due_at(local, cfg.wrap_at):
        return []
    st["last_day"] = day
    return [Notice("wrap", build(deps, state), key=day)]


def next_due(cfg, local):
    """When the next wrap is due, a datetime."""
    today = local.replace(
        hour=cfg.wrap_at[0], minute=cfg.wrap_at[1], second=0, microsecond=0
    )
    return today if today > local else today + datetime.timedelta(days=1)
