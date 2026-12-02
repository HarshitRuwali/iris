"""Source: a heads-up before each calendar event.

Reads `iris-mail calendar upcoming --hours 2 --json --account <account>` (the personal
account; the work account is never read here) at most every CALENDAR_REFRESH_S, keeps the
events, and on each tick turns every event that starts within MEETING_MINUTES into one
notice, once: the state remembers what was announced. An account that is not signed in (or
an iris-mail without the calendar commands) is not an error: nothing is said and the journal
gets one line a day. All-day events are skipped; an event whose title iris-mail withheld as
sensitive is announced as "A meeting".
"""

import datetime
import json
import math

from iris_notify_core import Notice, log

NOT_SIGNED_IN = (
    "not authorised yet",
    "is not configured",
    "no google account is signed in",
    "invalid choice: 'calendar'",
    "calendar is not granted",
)
KEEP_S = 86400  # how long an announced event is remembered
TITLE_MAX = 80


def classify(rc, out, err):
    """("ok", events), ("not_signed_in", []) or ("error", []) for one iris-mail run.
    events are {"key", "start" (epoch), "title"} for the events that are not all-day."""
    if rc != 0:
        text = f"{out}\n{err}".lower()
        if any(mark in text for mark in NOT_SIGNED_IN):
            return "not_signed_in", []
        return "error", []
    try:
        data = json.loads(out)
        raw = data["events"]
    except (ValueError, KeyError, TypeError):
        return "error", []
    events = []
    for item in raw if isinstance(raw, list) else []:
        event = to_event(item)
        if event:
            events.append(event)
    return "ok", events


def to_event(item):
    try:
        if item.get("all_day"):
            return None
        start = datetime.datetime.fromisoformat(item["start"]).timestamp()
        return {
            "key": f"{item.get('account', '')}/{item['id']}/{item['start']}",
            "start": start,
            "title": (item.get("title") or "").strip()[:TITLE_MAX] or None,
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def log_once_a_day(st, status, deps):
    """One journal line per status and day for a calendar that cannot be read."""
    day = deps.clock.local().strftime("%Y-%m-%d")
    logged = st.setdefault("logged", {})
    if logged.get(status) != day:
        logged[status] = day
        what = (
            "the calendar account is not signed in: no meeting heads-ups"
            if status == "not_signed_in"
            else "iris-mail calendar upcoming failed: no new meeting heads-ups"
        )
        log(what)


def refresh(cfg, deps, st, now):
    """Fetch the next two hours unless the cache is fresh."""
    if now - st.get("fetched", 0) < cfg.calendar_refresh_s:
        return
    args = ["calendar", "upcoming", "--hours", "2", "--json"]
    rc, out, err = deps.mail([*args, "--account", cfg.calendar_account])
    status, events = classify(rc, out, err)
    st["fetched"] = now
    st["status"] = status
    if status == "ok":
        st["events"] = events
    elif status == "not_signed_in":
        st["events"] = []
    if status != "ok":
        log_once_a_day(st, status, deps)


def collect(cfg, deps, state):
    st = state.section("meetings")
    now = deps.clock.now()
    refresh(cfg, deps, st, now)
    announced = st.setdefault("announced", {})
    for key in [k for k, at in announced.items() if now - at > KEEP_S]:
        del announced[key]
    notices = []
    for event in st.get("events", []):
        away = event["start"] - now
        if away <= 0 or away > cfg.meeting_lead_min * 60 or event["key"] in announced:
            continue
        announced[event["key"]] = now
        minutes = math.ceil(away / 60)
        unit = "minute" if minutes == 1 else "minutes"
        title = event["title"] or "A meeting"
        notices.append(
            Notice("meeting", f"{title} starts in {minutes} {unit}.", key=event["key"])
        )
    return notices
