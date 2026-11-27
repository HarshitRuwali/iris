"""Source: a T3 thread that was running has finished, failed or needs an answer.

Reads the t3-digest file (context/t3-digest.json). The notifier remembers every thread it
has seen running; when one of them is later `done`, `error` or `waiting` it makes a notice
("<project>: <thread title> finished", "failed" or "needs an answer"), once. A thread that
was never seen running here (the first start, a thread that finished between two digests)
is never announced, so a first start cannot flood. A thread that leaves the digest window
is forgotten silently.

T3 results are Matrix-only: they are the result of long background work, so they are never
spoken out of the blue. A thread of a work environment (the digest's `work` flag, or a work
term from work-terms.json in the project or thread title) is a work notice: the work room,
or nowhere.
"""

import re

from iris_notify_core import Notice

WORDS = {"done": "finished", "error": "failed", "waiting": "needs an answer"}
KEEP_DAYS = 8
NO_PROJECT = "no project"


def norm(text):
    return re.sub(r"\s+", " ", re.sub(r"[-_]+", " ", str(text or "").lower())).strip()


def is_work(env, project, thread, terms):
    """True for a work environment, or when a work term names the project or the thread."""
    if env.get("work"):
        return True
    haystack = f"{norm(project)} {norm(thread)}"
    squashed = haystack.replace(" ", "")
    return any(
        t in haystack or t.replace(" ", "") in squashed for t in map(norm, terms) if t
    )


def project_threads(env, project, terms):
    """{key: info} for the threads of one project. The key is the environment and the
    thread id; info holds the state, the words that name it and the work flag."""
    label = env.get("label") or "environment"
    ptitle = project.get("title") or ""
    shown = label if not ptitle or norm(ptitle) == NO_PROJECT else ptitle
    return {
        f"{label}/{thread['id']}": {
            "state": thread.get("state"),
            "title": (thread.get("title") or "a thread").strip(),
            "project": shown,
            "updated": thread.get("updated_at") or "",
            "work": is_work(env, ptitle, thread.get("title"), terms),
        }
        for thread in project.get("threads", [])
        if thread.get("id")
    }


def snapshot(digest, terms):
    """{key: info} for every thread in the digest."""
    found = {}
    for env in digest.get("environments", []):
        for project in env.get("projects", []):
            found.update(project_threads(env, project, terms))
    return found


def count_finished(st, day, info):
    """Today's count of finished and failed threads, kept for the end-of-day wrap. Work
    threads are not counted: the wrap goes to the personal room."""
    if info["work"] or info["state"] not in ("done", "error"):
        return
    days = st.setdefault("finished", {})
    entry = days.setdefault(day, {"done": 0, "error": 0})
    entry[info["state"]] += 1
    for old in sorted(days)[:-KEEP_DAYS]:
        del days[old]


def settle(st, key, info, day):
    """A thread that was seen running and is still in the digest: forget it unless it is
    still running. Returns the notice when it finished, failed or needs an answer."""
    del_running = info["state"] != "running"
    notice = None
    notified = st["notified"]
    if info["state"] in WORDS and notified.get(key) != info["updated"]:
        notified[key] = info["updated"]
        count_finished(st, day, info)
        text = f"{info['project']}: {info['title']} {WORDS[info['state']]}"
        notice = Notice("t3", text, key=key, work=info["work"])
    if del_running:
        del st["running"][key]
    return notice


def collect(cfg, deps, state):
    digest = deps.digest()
    if digest is None:
        return []
    st = state.section("t3")
    running = st.setdefault("running", {})
    notified = st.setdefault("notified", {})
    day = deps.clock.local().strftime("%Y-%m-%d")
    now = snapshot(digest, deps.work_terms())
    running.update({k: i for k, i in now.items() if i["state"] == "running"})
    notices = []
    for key in list(running):
        if key not in now:
            del running[key]  # left the digest window: not news
            continue
        notices.append(settle(st, key, now[key], day))
    for key in [k for k in notified if k not in now]:
        del notified[key]
    return [n for n in notices if n]
