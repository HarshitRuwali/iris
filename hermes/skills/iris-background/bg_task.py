#!/usr/bin/env python3
"""Background helpers for Iris: long work runs detached and its result is sent to the owner.

    bg_task.py start --title "..." --goal -        # one Hermes run, about 10 min / 60 steps
    bg_task.py start ... --model M --provider P    # the same, on that model
    bg_task.py start ... --deliver push            # send the result to the Hermes app (or
                                                   # <platform>[:<chat_id>])
    bg_task.py start ... --deliver matrix:!room[:server][:$thread]
                                                   # send the result to that Matrix room
    bg_task.py start ... --work                    # the job is about his work: the result goes
                                                   # to the work room, never the voice notes room
    bg_task.py deliver JOB_ID                      # send an ended job's delivery, once
    bg_task.py list                                # recent jobs, with the latest step of running ones
    bg_task.py show JOB_ID [--steps N]             # recent steps and the result of one job
    bg_task.py cancel JOB_ID                       # stop a job

`--goal -` reads the goal from stdin (a quoted heredoc), so the shell never touches its
text; `--goal TEXT` is for plain words only, because the shell expands backticks, $(...)
and $VARS inside double quotes before this script runs.

`start` returns at once. The worker runs detached, in its own systemd user scope when
systemd is available, so restarting the Hermes gateway does not kill it. It is one
`hermes chat --oneshot --format stream-json` run; every step is appended to
JOB_ID.progress and the latest one is kept in the job's record (JOB_ID.json). A run that
ends early (out of steps or time) is recorded as stopped, with the reason and how far it
got. A record carries `budget_s` (the helper's time budget), `model` and `provider` (what
`start` resolved; the worker uses these, not the environment it finds later) and, when
the worker runs in a systemd scope, `unit` (the scope's name, for `systemctl --user stop`).

When a job ends nothing is spoken. The worker sends the outcome with
`iris-matrix-send -q -t TARGET --text-only -` with the text on stdin (the gateway's live
Matrix session; never `hermes send`, which shares the gateway's encryption device; text
only, so a MEDIA: line in the answer uploads nothing): first line the one-sentence outcome, led by
"Done:", "Stopped:" or, for a worker that vanished, "Lost:", then the helper's fuller answer
(capped). TARGET is the job's `--deliver` target (a `matrix:` target: a room, or a room and a
thread; or `push`, the Hermes app, or `<platform>[:<chat_id>]` of another gateway platform;
kept in the record as `deliver`), else the owner target: IRIS_OWNER_TARGET, `matrix` by
default, which is the voice notes room named in IRIS_DATA_DIR/voice-notes-room; if that file
is missing the post is skipped, the reason goes to JOB_ID.stderr and the result stays in
`show`. Any other valid owner target is used as is; an invalid one is `matrix`. A failed send is written to JOB_ID.stderr.
A work job (`start --work`, stored in the record as `work`) is posted to the "Iris · Work"
room in IRIS_DATA_DIR/work-room instead, never to the voice notes room: with no work room
file, an empty one or one that names the voice notes room, nothing is posted, the reason
goes to JOB_ID.stderr and the result stays in `show`. A `--deliver` target that is the voice
notes room, the owner target or any non-Matrix target (`push`, a platform) is ignored for a
work job: work content never goes to the owner's own channels. A job is also a work job without the flag when its
title, goal or answer holds the work mark of the voice relay (a header line whose first word
after => is "work", or a term of IRIS_DATA_DIR/context/work-terms.json or of the owner's site
file, $IRIS_SITE_WORK_TERMS (default ~/.config/iris/work-terms); the
rules live in iris_work.py, shared with the relay); a work header line is removed from the
posted answer.
The send happens once per job: the record's `delivered` flag is set when it was tried. A
worker that died leaves the send to a detached `bg_task.py deliver JOB_ID` (started by
whichever process finds the job dead, never waited for); the command does nothing for a job
that was already delivered. A record's `mentioned` flag is false when the job ends; the
relay sets it once the model has been told (its `[Background jobs ...]` note), so "how did
it go?" is answered by voice when asked.

IRIS_BG_RESULT=speak restores the old ending: the worker writes {"announce": "<one
sentence>"} into the relay's spool directory (IRIS_DATA_DIR/voice-spool), the relay speaks
it, and only a `--deliver` target also gets the sentence and the answer, without a lead
word. `start` stores the mode in the record as `result`; a record with no `result` (made
before the setting existed) counts as `speak`.

Environment (IRIS_BG_* keys are also read from $HERMES_HOME/.env, no other key is; HERMES_HOME
defaults to ~/.hermes):
    IRIS_BG_DIR          job records (default $HERMES_HOME/background)
    IRIS_BG_MAX_RUNNING  jobs running at once (default 3)
    IRIS_BG_BUDGET_S     time limit of a helper, in seconds (default 600)
    IRIS_BG_STEPS        step limit of a helper (default 60)
    IRIS_BG_MODEL, IRIS_BG_PROVIDER
                         helper model (default claude-haiku-5-5 on anthropic), taken as
                         a pair from the first of the --model/--provider flags, these
                         keys and the default that names either half; a half given pair
                         is passed on as given and Hermes resolves the other half
    IRIS_BG_TOOLSETS     the helper's `hermes chat -t` list (default
                         a2a,file,memory,skills,terminal,web,t3code); empty: no -t
    IRIS_BG_RESULT       matrix (default): post the result to Matrix, speak nothing;
                         speak: announce it by voice as before
and, from the process environment only:
    IRIS_DATA_DIR        the relay's data directory (default ~/.local/share/iris)
    IRIS_OWNER_TARGET    where a result for the owner goes when `--deliver` is not given:
                         matrix (default, the voice notes room), push, or a platform target
                         (<platform>[:<chat_id>]). Read from the
                         process environment, else from the IRIS_OWNER_TARGET line of
                         $IRIS_ENV_FILE (default ~/.config/iris/env), because the gateway that
                         runs `start` does not load that file; `start` stores the result in
                         the record (`owner_target`) and `deliver` uses the stored value

Adapted from the background-task skill of jarvis-desk-bot (MIT, see NOTICE).
"""

import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from importlib import util as importlib_util
from pathlib import Path


def _load_work_rules():
    """iris_work.py, the work mark's rules shared with the voice relay: install.sh puts a copy
    of the relay's file beside this script, and it is loaded from there by path."""
    path = Path(__file__).resolve().with_name("iris_work.py")
    if not path.is_file():
        raise SystemExit(
            f"{path} is missing: the Iris voice install puts it beside bg_task.py"
        )
    spec = importlib_util.spec_from_file_location("iris_work", path)
    module = importlib_util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


iris_work = _load_work_rules()

HOME = Path.home()
ENV_PREFIX = "IRIS_BG_"
SPOKEN_LIMIT = 280
DELIVER_LIMIT = 3500  # characters of one message sent to a Matrix target
DELIVER_TIMEOUT_S = 120
RESULT_MODES = ("matrix", "speak")
DEFAULT_RESULT = "matrix"
ROOM_FILE = (
    "voice-notes-room"  # in the data directory: the Matrix id of "Iris voice notes"
)
WORK_ROOM_FILE = "work-room"  # ... and of "Iris · Work", where work results go
WORK_TERMS_FILE = "context/work-terms.json"  # ... and the relay's work terms
_work_terms = {"mtime": False, "regex": None}  # iris_work.work_terms_regex's cache
# The `error` of a job whose worker vanished: bg_task.py writes the first, the relay's check
# the second.
LOST_ERRORS = ("worker exited unexpectedly", "worker died")
# matrix:!room[:server], optionally followed by :$thread (an event id). Room versions 12 and
# later have no :server part. Plain ASCII, no spaces or shell characters: the target goes
# onto a command line and into a record.
DELIVER_TARGET = re.compile(r"matrix:![\w.=+/-]+(:[\w.-]+(:\d+)?)?(:\$[\w.=+/-]+)?")
PUSH_TARGET = "push"  # the Hermes app
# The outbox's target grammar: matrix, matrix:<room>[:<thread>], push, <platform> or
# <platform>:<chat_id>, the platform being [a-z][a-z0-9_]{0,31}.
OWNER_GRAMMAR = re.compile(r"[a-z][a-z0-9_]{0,31}(:[^\s\x00-\x1f\x7f]+)?")
OWNER_TARGET_ENV = "IRIS_OWNER_TARGET"
ACTIVE = ("running",)
RECENT_JOBS = 15  # how many jobs `list` prints
NAME_TRIES = 1000  # how many spool names are tried before the last one is used
KILL_GRACE_S = 120  # hard stop this long after the budget, so a late answer lands
# A run that ended this close to its time budget counts as having hit it.
BUDGET_SLACK_S = 5
JOB_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
UNIT_NAME = re.compile(r"iris-bg-[0-9a-f-]+-\d+\.scope")
SYSTEMD_READY = ("running", "degraded", "starting", "initializing")
# Haiku does the waiting, looking up and reporting; `start --model` asks for more.
DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_PROVIDER = "anthropic"
# Built-in toolsets, and the MCP servers (by their mcp_servers key) a helper may use.
DEFAULT_TOOLSETS = "a2a,file,memory,skills,terminal,web,t3code"

# Ways of working that stay inside Hermes's command safety checks. Helpers cannot ask for
# approval, so a blocked command only burns steps.
WORK_RULES = (
    "Work rules:\n"
    "- Write files with the write_file tool, never with shell redirects, heredocs or `cat >`; "
    "the shell blocks writes into dot-directories such as ~/.hermes.\n"
    "- Keep each terminal command short and simple. For loops, several chained commands or "
    "nested $( ), write a script with write_file and run it.\n"
    "- Never use nohup, setsid or disown. For a process you only need while you work, use the "
    "terminal tool with background=true. For a service that must keep running after you finish "
    "(for example a model server), start it with `systemd-run --user --unit=NAME --collect "
    "COMMAND`, then check it with `systemctl --user status NAME` and `journalctl --user -u NAME`.\n"
    "- Never sleep more than 60 seconds in one command; poll instead.\n"
    "- If a command is blocked by the security scan, do not retry variations of it; use the "
    "approaches above.\n"
)

# The approval gate of Hermes does not cover every write (file overwrites, pushes, messages
# to people, calls to other agents), so the helper is told where to stop.
CRITICAL_RULE = (
    "Before any critical action stop and do not do it: deleting or overwriting data, anything "
    "hard to undo, restarting or stopping services or hosts, infrastructure, network, firewall, "
    "DNS or security changes, pushing, merging or deploying code, sending messages or mail to "
    "other people, asking another agent to do any of these, spending money. End your reply "
    "with what you found and the exact action you would take, and let the SPOKEN line say you "
    "need a yes or no, so Iris can ask. Reading, checking and reversible local edits inside a "
    "scratch or the job's own files are fine.\n"
)

HELPER_INSTRUCTIONS = (
    "You are a quick background helper with about {minutes} minutes and {steps} steps. Complete "
    "the job below with your tools and verify the result. Do not ask questions: if something is "
    "ambiguous, make a sensible choice and say so. If the job is too big for that budget, do the "
    "most useful part and say clearly what remains.\n\n"
    + CRITICAL_RULE
    + "\n"
    + WORK_RULES
    + "\n"
    "End your reply with a final line that starts with 'SPOKEN:' followed by one plain sentence "
    "under 30 words summarizing the outcome for a voice assistant (no markdown, links or IDs)."
)


# --- settings ----------------------------------------------------------------------------


def _hermes_home() -> Path:
    """Hermes's home: $HERMES_HOME, else ~/.hermes (the one place this file names it)."""
    return Path(os.environ.get("HERMES_HOME") or HOME / ".hermes").expanduser()


def _load_settings() -> None:
    """IRIS_BG_* settings from $HERMES_HOME/.env, unless already set: the script may run from
    a tool that does not pass the gateway's environment through. Other keys are never read."""
    try:
        lines = (_hermes_home() / ".env").read_text(errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if sep and key.startswith(ENV_PREFIX) and key not in os.environ:
            os.environ[key] = value.strip().strip("\"'")


_load_settings()


def _int_setting(name: str, default: int) -> int:
    """A positive whole number from the environment; the default for a missing or bad value."""
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _jobs_dir() -> Path:
    return Path(
        os.environ.get("IRIS_BG_DIR") or _hermes_home() / "background"
    ).expanduser()


def _data_dir() -> Path:
    return Path(
        os.environ.get("IRIS_DATA_DIR") or HOME / ".local/share/iris"
    ).expanduser()


def _spool_dir() -> Path:
    return _data_dir() / "voice-spool"


def _result_mode() -> str:
    """IRIS_BG_RESULT: "matrix" (the default, also for a value that is neither) or "speak"."""
    value = os.environ.get("IRIS_BG_RESULT", "").strip().lower()
    return value if value in RESULT_MODES else DEFAULT_RESULT


def _mode(job: dict) -> str:
    """How a job's ending is reported: the mode `start` stored in its record. A record with
    none predates the setting and keeps the old, spoken ending."""
    return job["result"] if job.get("result") in RESULT_MODES else "speak"


def _max_running() -> int:
    return _int_setting("IRIS_BG_MAX_RUNNING", 3)


def _budget_s() -> int:
    return _int_setting("IRIS_BG_BUDGET_S", 600)


def _steps_limit() -> int:
    return _int_setting("IRIS_BG_STEPS", 60)


def _minutes(seconds: int) -> int:
    return max(1, round(seconds / 60))


# --- records -----------------------------------------------------------------------------


def _record(job_id: str) -> Path:
    return _jobs_dir() / f"{job_id}.json"


def _load(job_id: str) -> dict:
    if not JOB_ID.fullmatch(job_id):  # the id becomes part of a path
        raise FileNotFoundError(job_id)
    return json.loads(_record(job_id).read_text())


def _find(job_id: str) -> dict:
    """The record of a job named on the command line, or a plain message and exit 1."""
    try:
        return _load(job_id)
    except (OSError, ValueError):
        print(f"no such job: {job_id}")
        sys.exit(1)


def _save(job: dict) -> None:
    """Write the record atomically: the relay and other workers read it at any moment."""
    _jobs_dir().mkdir(parents=True, exist_ok=True)
    final = _record(job["id"])
    tmp = final.with_name(f"{job['id']}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(job, indent=1))
    tmp.replace(final)


@contextlib.contextmanager
def _record_lock(job_id: str):
    """An exclusive lock on one job's record, for a read-modify-write. It is an flock on the
    sidecar JOB_ID.lock (the record itself is replaced on every save, so it cannot carry the
    lock), released when the block ends or the process dies."""
    if not JOB_ID.fullmatch(job_id):  # the id becomes part of a path
        raise FileNotFoundError(job_id)
    _jobs_dir().mkdir(parents=True, exist_ok=True)
    with (_jobs_dir() / f"{job_id}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _update_if(job_id: str, allow, **fields) -> dict | None:
    """Merge fields into the stored record (the worker, `cancel` and the relay all write it),
    under the record's lock and only when `allow(record)` is true. Returns the new record, or
    None when `allow` refused and nothing was written."""
    with _record_lock(job_id):
        job = _load(job_id)
        if not allow(job):
            return None
        job.update(fields)
        _save(job)
        return job


def _update(job_id: str, **fields) -> dict:
    """Merge fields into the stored record, under its lock."""
    return _update_if(job_id, lambda _job: True, **fields)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_record(path: Path) -> dict | None:
    """A record file as a dict, or None when it is not valid JSON."""
    try:
        job = json.loads(path.read_text())
    except ValueError:
        return None
    return job if isinstance(job, dict) else None


def _claim(job_id: str, name: str) -> bool:
    """True for the one process that creates the `<job>.<name>` marker file, false for the rest."""
    try:
        with (_jobs_dir() / f"{job_id}.{name}").open("x"):  # "x" fails if it exists
            return True
    except FileExistsError:
        return False


def _bury(job: dict) -> None:
    """Record a worker that is gone without a result. The report is made once, by whichever
    process first claims it (spoken, or posted by a detached `deliver`, see _mode); the
    relay's note picks the record up (mentioned false)."""
    spoken = (
        f"Your background job {job.get('title', 'the job')} stopped without a result."
    )
    job.update(
        status="failed",
        error="worker exited unexpectedly",
        spoken=spoken,
        mentioned=False,
        seconds=round(time.time() - job.get("started_ts", time.time())),
    )
    _save(job)
    if _claim(job["id"], "dead"):
        if _mode(job) == "speak":
            _announce(spoken)
        _deliver_detached(job)


def _jobs() -> list[dict]:
    """Every record, oldest first. A running job whose worker is gone is marked failed
    and reported."""
    directory = _jobs_dir()
    if not directory.exists():
        return []
    jobs = []
    for path in sorted(directory.glob("*.json")):
        job = _read_record(path)
        if job is None:
            continue
        if job.get("status") in ACTIVE and job.get("pid") and not _alive(job["pid"]):
            _bury(job)
        jobs.append(job)
    return jobs


def _elapsed(job: dict) -> str:
    seconds = job.get("seconds")
    if seconds is None and job.get("started_ts"):
        seconds = time.time() - job["started_ts"]
    if seconds is None:
        return ""
    return f"{round(seconds)} s" if seconds < 90 else f"{round(seconds / 60)} min"


# --- speech ------------------------------------------------------------------------------


def _now_ms() -> int:
    return int(time.time() * 1000)


def _free_stamp(spool: Path, stamp: int) -> int:
    """The first millisecond stamp at or after `stamp` that has no <stamp>.json in the spool."""
    for _ in range(NAME_TRIES):
        if not (spool / f"{stamp}.json").exists():
            break
        stamp += 1
    return stamp


def _announce(text: str) -> None:
    """Hand a sentence to the relay, which speaks it: {"announce": text} in the voice spool.

    Written to .<ms>.json.tmp and renamed to <ms>.json, as the listener does, so the relay
    never reads half a file. The spool is the relay's: if it is missing, say so and move on."""
    spool = _spool_dir()
    if not spool.is_dir():
        print(f"announce skipped: {spool} does not exist", file=sys.stderr)
        return
    stamp = _free_stamp(spool, _now_ms())
    tmp = spool / f".{stamp}.json.tmp"
    try:
        tmp.write_text(
            json.dumps({"announce": text[:SPOKEN_LIMIT]}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(spool / f"{stamp}.json")
    except OSError as exc:
        print(f"announce failed: {exc}", file=sys.stderr)


def _deliver_target(value: str) -> str:
    """argparse type of --deliver: a matrix: room target, or a non-Matrix target (`push`,
    `<platform>` or `<platform>:<chat_id>`), or an error that names the forms."""
    if value.startswith("matrix"):
        ok = DELIVER_TARGET.fullmatch(value) is not None
    else:
        ok = OWNER_GRAMMAR.fullmatch(value) is not None
    if not ok:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a matrix: target (matrix:!room[:server][:$thread]), push or "
            "a platform target (<platform>[:<chat_id>])"
        )
    return value


def _deliver_text(spoken: str, answer: str) -> str:
    """The message sent to a target: the spoken sentence, then the helper's answer without
    its SPOKEN line and any work header line, cut to DELIVER_LIMIT."""
    body = re.sub(r"^\s*SPOKEN:.*$", "", answer or "", flags=re.MULTILINE)
    body = iris_work.without_work_headers(body)
    text = f"{spoken}\n\n{body}" if body else spoken
    if len(text) <= DELIVER_LIMIT:
        return text
    return text[: DELIVER_LIMIT - 3].rstrip() + "..."


def _lead(job: dict) -> str:
    """The word that opens a posted result: Done, Stopped, or Lost for a vanished worker."""
    if job.get("status") == "done":
        return "Done:"
    return "Lost:" if job.get("error") in LOST_ERRORS else "Stopped:"


def _room_target(name: str = ROOM_FILE) -> str | None:
    """matrix:<room> for the room whose id is in IRIS_DATA_DIR/<name> ("voice-notes-room" by
    default, the relay's own file); None when it is missing, empty or not a room id."""
    try:
        room = (_data_dir() / name).read_text().strip()
    except OSError:
        return None
    target = f"matrix:{room}"
    return target if DELIVER_TARGET.fullmatch(target) else None


def _env_file_value(key: str) -> str:
    """The value of `key` in the iris env file ($IRIS_ENV_FILE, else ~/.config/iris/env), or
    "". Simple KEY=VALUE lines; comments, blank lines and an `export ` prefix are ignored and
    one pair of quotes is removed. Only this one key is read, and nothing enters os.environ."""
    path = Path(os.environ.get("IRIS_ENV_FILE") or HOME / ".config/iris/env")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return ""
    value = ""
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, sep, rest = line.partition("=")
        if not sep or name.strip() != key:
            continue
        rest = rest.strip()
        if rest[:1] in ("'", '"') and rest.find(rest[0], 1) > 0:
            rest = rest[1 : rest.find(rest[0], 1)]
        # An unquoted value is taken whole, a trailing "# ..." included, as systemd's
        # EnvironmentFile= reads it, so every sender sees the same value.
        value = rest  # the last assignment wins, as in a shell
    return value


def _owner_setting() -> str:
    """IRIS_OWNER_TARGET as `start` resolves it: the process environment when set, else the
    iris env file (the gateway that runs `start` never loads it, the relay that runs `deliver`
    does), else `matrix`. A value that fits the outbox's target grammar is used as is; any
    other value is `matrix` (said on stderr)."""
    value = os.environ.get(OWNER_TARGET_ENV, "").strip() or _env_file_value(
        OWNER_TARGET_ENV
    )
    if not value:
        return "matrix"
    if OWNER_GRAMMAR.fullmatch(value) and (
        not value.startswith("matrix:") or DELIVER_TARGET.fullmatch(value)
    ):
        return value
    print(f"{OWNER_TARGET_ENV} is not a valid target, using matrix", file=sys.stderr)
    return "matrix"


def _owner_target(job: dict | None = None) -> str | None:
    """Where a result for the owner goes with no --deliver: the job's stored `owner_target`
    (set once by `start`; an older record has none and gets today's lookup), else
    IRIS_OWNER_TARGET (see _owner_setting), else `matrix`. `matrix` means the voice notes room
    (None when it has none); any other value is used as is."""
    stored = (job or {}).get("owner_target")
    valid = isinstance(stored, str) and (
        stored == "matrix"
        or (
            OWNER_GRAMMAR.fullmatch(stored)
            and (not stored.startswith("matrix:") or DELIVER_TARGET.fullmatch(stored))
        )
    )
    value = stored if valid else _owner_setting()
    if value == "matrix":
        return _room_target()
    return value


def _work_target() -> str | None:
    """matrix:<room> for "Iris · Work", from IRIS_DATA_DIR/work-room; None when the file is
    missing, empty, not a room id, or names the voice notes room (work never lands there)."""
    target = _room_target(WORK_ROOM_FILE)
    return None if target == _room_target() else target


def _is_personal_room(target: str, job: dict | None = None) -> bool:
    """True when `target` is the owner's own channel and so no place for work content: the
    voice notes room (or a thread in it), the owner target, or any non-Matrix target (`push`,
    another gateway platform): work content goes to the work room only."""
    if not target.startswith("matrix") or target == _owner_target(job):
        return True
    personal = _room_target()
    return bool(personal) and (target == personal or target.startswith(personal + ":"))


def _work_pattern():
    """The compiled work terms (iris_work.work_terms_regex), reloaded when the file changes.
    A missing or bad file is not logged here: the site file's terms alone apply."""
    return iris_work.work_terms_regex(
        _data_dir() / WORK_TERMS_FILE, _work_terms, lambda _text: None
    )


def _is_work(job: dict) -> bool:
    """True when a job is about the owner's work: `start` was given --work, or its title, goal or
    answer holds the work mark the relay reads (a work header line, a work term). Judged
    when the result is posted, so an answer that names work counts too."""
    if job.get("work"):
        return True
    texts = [job.get("title"), job.get("goal"), job.get("answer")]
    pattern = _work_pattern()
    return any(
        iris_work.is_work_reply(t) or iris_work.work_words(pattern, t)
        for t in texts
        if isinstance(t, str)
    )


def _session_used_work(session_id: str | None) -> bool:
    """True when the helper's Hermes session called a work tool: the work-mark plugin left
    a marker named after the session (iris_work.marker_name). The marker is removed, so it
    cannot mark a later run that reuses the id."""
    name = iris_work.marker_name(session_id)
    if not name:
        return False
    marker = _data_dir() / "work-runs" / name
    try:
        marker.unlink()
    except OSError:
        return False
    return True


def _work_fields(session_id: str | None) -> dict:
    """{"work": True} for a helper whose session used a work tool, else {}."""
    return {"work": True} if _session_used_work(session_id) else {}


def _destination(job: dict) -> str | None:
    """Where a job's result is sent: its --deliver target; else, unless the job is spoken,
    the owner target (`matrix`, the voice notes room, by default). A work job (see _is_work) never goes to the owner's
    own channels: its --deliver target counts only when it is not one of them, else it goes to
    the work room (None when there is none, or when the job is spoken)."""
    deliver = job.get("deliver")
    if not _is_work(job):
        if deliver:
            return deliver
        return _owner_target(job) if _mode(job) == "matrix" else None
    if deliver and not _is_personal_room(deliver, job):
        return deliver
    return _work_target() if _mode(job) == "matrix" else None


def _deliver(job: dict) -> None:
    """Post a job's result to Matrix, once: the first process to claim the job sends and then
    records `delivered`; any later call returns at once. A spoken job (see _mode) is posted only
    when it has a --deliver target, as its sentence and answer; any other job goes to the
    target, else the voice notes room (a work job: the work room, see _destination), led by
    Done:, Stopped: or Lost:. A failure, or a missing
    room file, is written to the job's stderr file and nothing else: the result stays in `show`."""
    if job.get("delivered"):
        return
    target = _destination(job)
    if not target:
        if _mode(job) == "matrix":
            room = WORK_ROOM_FILE if _is_work(job) else ROOM_FILE
            kind = "work room" if room == WORK_ROOM_FILE else "voice notes room"
            _log_stderr(
                job["id"],
                f"result not posted: no {kind} in {_data_dir() / room}",
            )
        return
    if not _claim(job["id"], "deliver"):
        return
    spoken = job.get("spoken", "")
    if _mode(job) == "matrix":
        spoken = f"{_lead(job)} {spoken}".strip()
    text = _deliver_text(spoken, job.get("answer", ""))
    # The answer is model output: --text-only keeps a MEDIA:<path> in it from uploading a local
    # file. The text goes on stdin ("-"), not argv: it is not visible in `ps`, has no length
    # limit, and a leading dash cannot be read as a flag.
    command = [_matrix_send(), "-q", "-t", target, "--text-only", "-"]
    try:
        done = subprocess.run(
            command,
            input=text,
            capture_output=True,
            text=True,
            timeout=DELIVER_TIMEOUT_S,
            check=False,
        )
        failure = f"exit {done.returncode}: {done.stderr.strip()[-200:]}"
        failed = done.returncode != 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        failure, failed = f"{type(exc).__name__}: {exc}", True
    if failed:
        _log_stderr(job["id"], f"deliver to {target} failed ({failure})")
    elif done.stderr.startswith("queued:"):
        # exit 0: the gateway took the post and retries it itself, so it is not repeated here
        _log_stderr(job["id"], f"deliver to {target} queued by the gateway for a retry")
    _update(job["id"], delivered=True)  # the send was tried; it is never repeated


def _deliver_detached(job: dict) -> None:
    """Send the delivery from a detached `bg_task.py deliver JOB_ID`, never from the caller:
    a Matrix send can take minutes, and the caller may be a voice turn."""
    if job.get("delivered") or not (job.get("deliver") or _mode(job) == "matrix"):
        return
    command = [sys.executable, os.path.abspath(__file__), "deliver", job["id"]]
    try:
        with (_jobs_dir() / f"{job['id']}.log").open("ab") as log:
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
    except OSError as exc:
        _log_stderr(job["id"], f"deliver could not start ({exc})")


def _log_stderr(job_id: str, line: str) -> None:
    """Append a line to JOB_ID.stderr; if even that fails, there is nowhere left to say so."""
    try:
        with (_jobs_dir() / f"{job_id}.stderr").open("a") as f:
            f.write(line + "\n")
    except OSError as exc:
        print(f"{line} (and the log failed: {exc})", file=sys.stderr)


def _sentence(answer: str) -> str:
    """The SPOKEN line of an answer, or a clean short last line; "" if neither is speakable."""
    # Tool calls written out as text are not speech.
    text = re.sub(
        r"<tool_call>.*?(?:</tool_call>|$)", " ", answer or "", flags=re.DOTALL
    )
    # The SPOKEN marker is not always at a line start.
    found = re.findall(r"SPOKEN:\s*(.+)$", text, re.MULTILINE)
    if found:
        sentence = found[-1]
    else:
        lines = [line for line in text.strip().splitlines() if line.strip()]
        sentence = lines[-1] if lines else ""
        if len(sentence) > 240 or re.search(r"[<>{}]|arg_key|tool_call", sentence):
            return ""  # not a sentence anyone should hear
    sentence = re.sub(r"<[^>]*>|[*_`#|]+|https?://\S+", "", sentence)
    return re.sub(r"^[^\w\"']+", "", sentence).strip()  # leading emoji


# --- running hermes ----------------------------------------------------------------------


def _hermes() -> str:
    return shutil.which("hermes") or str(HOME / ".local/bin/hermes")


def _matrix_send() -> str:
    """The client that posts through the gateway's live Matrix session (iris-matrix-send)."""
    return shutil.which("iris-matrix-send") or str(HOME / ".local/bin/iris-matrix-send")


def _model_choice(
    model: str | None = None, provider: str | None = None
) -> tuple[str | None, str | None]:
    """The helper's model and provider, as one pair. The first source that names either
    half wins: the `--model` / `--provider` flags (the arguments), then IRIS_BG_MODEL /
    IRIS_BG_PROVIDER, then Haiku on Anthropic. A half given pair is passed on as given;
    Hermes resolves the other half."""
    env = (os.environ.get("IRIS_BG_MODEL"), os.environ.get("IRIS_BG_PROVIDER"))
    for pair in ((model, provider), env):
        if pair[0] or pair[1]:
            return pair[0] or None, pair[1] or None
    return DEFAULT_MODEL, DEFAULT_PROVIDER


def _toolsets() -> str:
    """The helper's `-t` list: IRIS_BG_TOOLSETS, else the default. "" means no `-t`."""
    return os.environ.get("IRIS_BG_TOOLSETS", DEFAULT_TOOLSETS).strip()


def _first_text(value: dict) -> str:
    """The command, query or other first string argument of a tool input."""
    for key in ("command", "query", "goal", "url", "path", "name"):
        if isinstance(value.get(key), str):
            return value[key]
    return next((v for v in value.values() if isinstance(v, str)), json.dumps(value))


def _preview(value, limit: int = 140) -> str:
    """One line from a tool input: the command, query or first string argument."""
    if isinstance(value, dict):
        value = _first_text(value)
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


class Progress:
    """Append steps to JOB_ID.progress and keep the latest one in the job record."""

    def __init__(self, job_id: str):
        self.job_id = job_id
        self.path = _jobs_dir() / f"{job_id}.progress"
        self.note = ""
        self.error = ""
        self.saved_at = 0.0
        self.session_id = None
        self.fields = {"steps": _load(job_id).get("steps", 0)}

    def add(self, line: str) -> None:
        with self.path.open("a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {line}\n")
        self.fields.update(
            steps=self.fields["steps"] + 1, last_step=line, last_step_ts=time.time()
        )
        # The record is read by other processes: keep writes light.
        if time.time() - self.saved_at > 5:
            self.save()

    def save(self) -> None:
        if _load(self.job_id).get("status") == "cancelled":
            return
        _update(self.job_id, **self.fields)
        self.saved_at = time.time()

    def event(self, event: dict) -> str | None:
        """Log one stream-json event; return the final answer on the result event."""
        kind = event.get("type")
        if kind == "system" and event.get("session_id"):
            self.session_id = event["session_id"]
        elif kind == "text":
            self.note += event.get("text", "")
        elif kind == "tool_use":
            self._tool_use(event)
        elif kind == "tool_result" and event.get("is_error"):
            self.add(f"{event.get('name')} failed: {_preview(event.get('output'))}")
        elif kind == "result":
            return self._result(event)
        return None

    def _tool_use(self, event: dict) -> None:
        """A tool call: the model's note since the last call, then the call itself."""
        note = " ".join(self.note.split())
        if note:
            self.add(f"note: {_preview(note, 200)}")
        self.note = ""
        self.add(f"{event.get('name')}: {_preview(event.get('input'))}")

    def _result(self, event: dict) -> str:
        """The final event: the answer, plus the session and error it reports."""
        # The init event can come before the session exists; the result always names it.
        self.session_id = event.get("session_id") or self.session_id
        self.error = " ".join(str(event.get("error") or "").split())
        return event.get("text") or ""


def _turn_end_reason(session_id: str | None) -> str | None:
    """Why Hermes ended the run, from its agent log ("max_iterations_reached", "text_response", ...)."""
    log = _hermes_home() / "logs" / "agent.log"
    if not session_id or not log.exists():
        return None
    with log.open("rb") as f:
        f.seek(max(0, log.stat().st_size - 4_000_000))
        tail = f.read().decode(errors="replace")
    found = re.findall(
        rf"\[{re.escape(session_id)}\][^\n]*Turn ended: reason=([a-z_]+)", tail
    )
    return found[-1] if found else None


def _stop_reason(
    progress: Progress, text: str, steps: int, budget_s: int, seconds: float
) -> str:
    """Why a run ended early, in words a person can hear; "" for a normal end."""
    ended = _turn_end_reason(progress.session_id) or ""
    # Hermes writes "budget_exhausted" when its iteration budget (--max-turns) runs out.
    if ended.startswith(("max_iterations", "budget_exhausted")) or re.search(
        r"maximum iterations|max_iterations", text, re.IGNORECASE
    ):
        return f"used all {steps} step{'s' if steps != 1 else ''}"
    if seconds >= budget_s - BUDGET_SLACK_S:
        return f"hit the {_minutes(budget_s)}-minute limit"
    return ""


def _hermes_command(prompt: str, model, provider, steps: int) -> list[str]:
    """The hermes command line of one helper run. It carries no time budget: a one-shot chat
    runs through the gateway, which refuses --run-budget, so _run_hermes enforces it and the
    prompt states it. The source is "tool": the gateway accepts only its own surfaces (cli,
    tui, gui, acp, tool, oneshot), and "tool" keeps helper runs out of the session lists."""
    command = [_hermes(), "chat", "--oneshot", "--format", "stream-json"]
    command += ["--source", "tool", "--max-turns", str(steps), "-q", prompt]
    if model:
        command += ["-m", model]
    if provider:
        command += ["--provider", provider]
    toolsets = _toolsets()
    if toolsets:
        command += ["-t", toolsets]
    return command


def _parse_event(line: str) -> dict | None:
    """One stream-json line as an event, or None for anything else Hermes prints."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _read_events(proc: subprocess.Popen, progress: Progress) -> str | None:
    """Log the run's events as they arrive; the final answer, if one came."""
    answer = None
    for line in proc.stdout:
        event = _parse_event(line)
        result = progress.event(event) if event else None
        if result is not None:
            answer = result.strip()
    return answer


def _stderr_lines(path: Path) -> list[str]:
    """What Hermes wrote to stderr, without blank lines and its session_id line."""
    lines = path.read_text(errors="replace").splitlines()
    return [x for x in lines if x.strip() and not x.startswith("session_id:")]


def _run_hermes(
    job_id: str,
    prompt: str,
    model,
    provider,
    steps: int,
    budget_s: int,
    progress: Progress,
) -> dict:
    """One Hermes run. Returns answer, returncode, seconds and a plain stop reason."""
    command = _hermes_command(prompt, model, provider, steps)
    err_path = _jobs_dir() / f"{job_id}.stderr"
    started = time.monotonic()
    with err_path.open("w") as err:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=err,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        # The time budget: Hermes is not told it (see _hermes_command), so stop it here.
        killer = threading.Timer(budget_s + KILL_GRACE_S, proc.kill)
        killer.start()
        try:
            answer = _read_events(proc, progress)
            proc.wait()
        finally:
            killer.cancel()
    seconds = time.monotonic() - started
    progress.save()
    stderr = _stderr_lines(err_path)
    text = "\n".join([answer or "", progress.error, *stderr[-20:]])
    reason = _stop_reason(progress, text, steps, budget_s, seconds)
    if not reason and proc.returncode != 0:
        last = progress.error or (stderr[-1] if stderr else "")
        reason = (last or f"exited with code {proc.returncode}")[:200]
    return {
        "answer": answer or "",
        "rc": proc.returncode,
        "seconds": seconds,
        "reason": reason,
    }


# --- launching ---------------------------------------------------------------------------


def _new_job(
    title: str,
    goal: str,
    model: str | None = None,
    provider: str | None = None,
    deliver: str | None = None,
    work: bool = False,
) -> dict:
    running = [j for j in _jobs() if j.get("status") == "running"]
    if len(running) >= _max_running():
        print(
            f"busy: {len(running)} background jobs already running; try again when one finishes"
        )
        sys.exit(1)
    model, provider = _model_choice(model, provider)
    now = datetime.now().astimezone()
    job = {
        "id": now.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4],
        "kind": "helper",
        "title": " ".join(title.split()) or "the job",
        "goal": goal,
        "status": "running",
        "started": now.isoformat(timespec="seconds"),
        "started_ts": now.timestamp(),
        "pid": None,
        "steps": 0,
        "last_step": "",
        "last_step_ts": now.timestamp(),
        "answer": "",
        "spoken": "",
        "error": "",
        "seconds": None,
        "budget_s": _budget_s(),
        "model": model,
        "provider": provider,
        "result": _result_mode(),
    }
    if deliver:
        job["deliver"] = deliver
    job["owner_target"] = (
        _owner_setting()
    )  # resolved once: `deliver` may run in another env
    if work:
        job["work"] = True
    _save(job)
    return job


def _systemd_user_ready() -> bool:
    """True when `systemd-run --user` can place the worker in its own scope."""
    if not (shutil.which("systemd-run") and shutil.which("systemctl")):
        return False
    try:
        state = subprocess.run(
            ["systemctl", "--user", "is-system-running"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return state in SYSTEMD_READY


def _worker_command(job_id: str) -> tuple[list[str], str | None]:
    """The worker's command line and, when it runs in a systemd scope, the scope's unit name."""
    command = [sys.executable, os.path.abspath(__file__), "_run", job_id]
    if not _systemd_user_ready():
        return command, None
    # A job started from a service (the Hermes gateway) would otherwise die with it.
    name = f"iris-bg-{job_id}-{int(time.time())}"
    scope = [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--unit={name}",
    ]
    return scope + command, f"{name}.scope"  # systemctl needs the .scope suffix


def _launch(job_id: str) -> None:
    """Start the worker detached, in its own systemd scope when available."""
    command, unit = _worker_command(job_id)
    with (_jobs_dir() / f"{job_id}.log").open("ab") as log:
        worker = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,  # also survive the terminal tool that started it
        )
    _update(job_id, pid=worker.pid, **({"unit": unit} if unit else {}))


def _read_goal(goal: str) -> str | None:
    """The goal text: the argument itself, or all of stdin (less one trailing newline) for
    "-". None when there is nothing but whitespace."""
    if goal == "-":
        goal = re.sub(r"\r?\n\Z", "", sys.stdin.read())
    return goal if goal.strip() else None


def cmd_start(args) -> None:
    goal = _read_goal(args.goal)
    if goal is None:
        print("empty goal: give --goal TEXT, or --goal - with the goal on stdin")
        sys.exit(1)
    job = _new_job(args.title, goal, args.model, args.provider, args.deliver, args.work)
    _launch(job["id"])
    print(
        f"started helper {job['id']}: {job['title']} (about {_minutes(job['budget_s'])} min)"
    )


# --- the worker --------------------------------------------------------------------------


def _cancelled(job_id: str) -> bool:
    return _load(job_id).get("status") == "cancelled"


def _finish(job_id: str, status: str, spoken: str, **fields) -> None:
    """Record how a job ended and report it: posted to Matrix, or in a spoken job announced
    (and sent to its --deliver target). `mentioned` stays false until the relay sets it.
    The cancelled check and the write are one step under the record's lock: a cancel that
    lands first stands, and nothing is reported."""
    job = _update_if(
        job_id,
        lambda current: current.get("status") != "cancelled",
        status=status,
        spoken=spoken,
        mentioned=False,
        **fields,
    )
    if job is None:
        return
    if _mode(job) == "speak":
        _announce(spoken)
    _deliver(job)


def _run_helper(job: dict) -> None:
    job_id, title = job["id"], job["title"]
    progress = Progress(job_id)
    progress.add("started")
    model, provider = job.get("model"), job.get("provider")
    steps, budget_s = _steps_limit(), job.get("budget_s") or _budget_s()
    prompt = HELPER_INSTRUCTIONS.format(minutes=_minutes(budget_s), steps=steps)
    out = _run_hermes(
        job_id,
        f"{prompt}\n\nJob: {job['goal']}",
        model,
        provider,
        steps,
        budget_s,
        progress,
    )
    if _cancelled(job_id):
        return
    sentence = _sentence(out["answer"])
    reason = out["reason"]
    if out["answer"] and not reason:
        status, step, error = "done", "finished", ""
        spoken = (
            f"Your helper finished {title}: {sentence}"
            if sentence
            else f"Your helper finished {title}."
        )
    elif out["answer"]:
        status, step, error = "stopped", f"stopped: {reason}", reason
        spoken = f"Your helper stopped before finishing {title} ({reason})" + (
            f": {sentence}" if sentence else "."
        )
    else:
        reason = reason or "no answer"
        status, step, error = "failed", f"failed: {reason}", reason
        spoken = (
            f"Your helper could not finish {title}: it {reason}."
            if reason.startswith(("used", "hit"))
            else f"Your helper could not finish {title}."
        )
    progress.add(step)
    _finish(
        job_id,
        status,
        spoken,
        answer=out["answer"],
        error=error,
        seconds=round(out["seconds"]),
        **progress.fields,
        **_work_fields(progress.session_id),
    )


def cmd_deliver(args) -> None:
    """Post the result of an ended job (a worker that died never sent it)."""
    job = _find(args.job_id)
    if job.get("status") in ACTIVE:
        print(f"{job['id']} is still running")
        sys.exit(1)
    _deliver(job)


def cmd_run(args) -> None:
    job = _update(args.job_id, pid=os.getpid())
    try:
        _run_helper(job)
    except (
        Exception
    ) as exc:  # report instead of dying silently, then let the traceback reach the log
        if not _cancelled(job["id"]):
            _finish(
                job["id"],
                "failed",
                f"Your background job {job['title']} failed.",
                error=f"worker error: {exc}"[:300],
                seconds=round(time.time() - job.get("started_ts", time.time())),
            )
        raise


# --- reporting ---------------------------------------------------------------------------


def cmd_list(_args) -> None:
    jobs = _jobs()
    if not jobs:
        print("no background jobs")
    for job in jobs[-RECENT_JOBS:]:
        running = job["status"] in ACTIVE
        took = _elapsed(job)
        took = f" ({'for ' if running else ''}{took})" if took else ""
        extra = ""
        if running and job.get("last_step"):
            ago = round(time.time() - (job.get("last_step_ts") or time.time()))
            extra += f" | {job.get('steps', 0)} steps, latest {ago} s ago: {job['last_step']}"
        if job["status"] in ("stopped", "failed") and job.get("error"):
            extra += f" | {job['error']}"
        print(f"{job['id']} | helper | {job['status']}{took} | {job['title']}{extra}")


def _is_worker(pid: int, job_id: str) -> bool:
    """True when `pid` is this job's worker, judged by its command line. A pid the system
    has since given to another program must never be signalled."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    args = [a.decode(errors="replace") for a in raw.split(b"\0") if a]
    return job_id in args and any(os.path.basename(a) == "bg_task.py" for a in args)


def _terminate(pid: int) -> bool:
    """SIGTERM to a worker; False when there was no such process. A worker leads its own
    session, so signal its whole group and Hermes stops too; a process that does not lead
    a group gets the signal alone, so this never reaches the caller's own group."""
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True


def _stop_unit(unit) -> bool:
    """Stop a worker's systemd scope. That also reaches the processes Hermes started for
    the helper in their own sessions. False when there is no usable unit or the stop fails."""
    if not isinstance(unit, str) or not UNIT_NAME.fullmatch(unit):
        return False
    try:
        done = subprocess.run(
            ["systemctl", "--user", "stop", unit],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def _stop_worker(job: dict) -> bool:
    """Stop a job's worker: its scope when it has one, else a signal, and only to a
    process that really is this job's worker."""
    if _stop_unit(job.get("unit")):
        return True
    pid = job.get("pid")
    if isinstance(pid, int) and pid > 0 and _is_worker(pid, job["id"]):
        return _terminate(pid)
    return False


def cmd_cancel(args) -> None:
    job = _find(args.job_id)
    if job.get("status") not in ACTIVE:
        print(f"{job['id']} is already {job.get('status')}")
        return
    # The model cancelled it, so it needs no note about this job: mentioned is true. Only a
    # job that is still running is marked: one that ended since the check above keeps its end.
    marked = _update_if(
        job["id"],
        lambda current: current.get("status") in ACTIVE,
        status="cancelled",
        mentioned=True,
        seconds=round(time.time() - job.get("started_ts", time.time())),
    )
    if marked is None:
        print(f"{job['id']} already ended")
        return
    print(f"cancelled {job['id']}: {job['title']}")
    if not _stop_worker(job):
        print("no running worker was found for it")


def _model_label(job: dict) -> str:
    """A record's model as text: "MODEL (PROVIDER)"; a lone half is named as such."""
    model, provider = job.get("model"), job.get("provider")
    if model and provider:
        return f"{model} ({provider})"
    return model or f"Hermes's default model ({provider})"


def cmd_show(args) -> None:
    job = _find(args.job_id)
    log = _jobs_dir() / f"{job['id']}.progress"
    steps = log.read_text(errors="replace").splitlines() if log.exists() else []
    print(f"{job['id']} | helper | {job['status']} | {job['title']}")
    print(f"started {job['started']}, {len(steps)} steps logged")
    if job.get("model") or job.get("provider"):
        print(f"model: {_model_label(job)}")
    print(f"goal: {job['goal']}")
    if steps and args.steps > 0:
        print("recent steps:")
        for step in steps[-args.steps :]:
            print(f"  {step}")
    if job.get("answer"):
        print("result:\n" + job["answer"])
    if job.get("error"):
        print(f"stopped because: {job['error']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(
        dest="cmd", required=True, metavar="{start,list,show,cancel,deliver}"
    )
    start = sub.add_parser("start", help="start a helper and return at once")
    start.add_argument(
        "--title", required=True, help="a few words, named in the result"
    )
    start.add_argument(
        "--goal",
        required=True,
        help="complete, self-contained instructions; - reads them from stdin",
    )
    start.add_argument(
        "--model",
        help=f"the helper's model (default {DEFAULT_MODEL}, or IRIS_BG_MODEL)",
    )
    start.add_argument(
        "--provider",
        help=f"the helper's provider (default {DEFAULT_PROVIDER}, or IRIS_BG_PROVIDER)",
    )
    start.add_argument(
        "--deliver",
        type=_deliver_target,
        metavar="TARGET",
        help="send the result to this target instead of the owner target (IRIS_OWNER_TARGET, "
        "matrix by default): matrix:!room[:server][:$thread], push, or <platform>[:<chat_id>]",
    )
    start.add_argument(
        "--work",
        action="store_true",
        help="the job is about his work: post the result to the work room, never to the "
        "voice notes room",
    )
    sub.add_parser("list", help="recent jobs")
    show = sub.add_parser("show", help="recent steps and the result of one job")
    show.add_argument("job_id")
    show.add_argument(
        "--steps", type=int, default=12, help="how many recent steps to print"
    )
    cancel = sub.add_parser("cancel", help="stop a job")
    cancel.add_argument("job_id")
    deliver = sub.add_parser(
        "deliver", help="send an ended job's result to its target, once"
    )
    deliver.add_argument("job_id")
    run = sub.add_parser("_run")  # internal: the detached worker
    run.add_argument("job_id")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    {
        "start": cmd_start,
        "_run": cmd_run,
        "list": cmd_list,
        "show": cmd_show,
        "cancel": cmd_cancel,
        "deliver": cmd_deliver,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
