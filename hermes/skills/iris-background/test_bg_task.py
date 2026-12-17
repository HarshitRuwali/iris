"""Run: python3 -I hermes/skills/iris-background/test_bg_task.py (from the repo root, or give the path).

Standard library only. Everything runs under a temporary HOME, with a fake `hermes`
executable that prints stream-json lines and a spool directory in a temp dir. No real
Hermes run is started and nothing outside the temp dir is read or written.
"""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
from datetime import datetime
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="bg-task-test-"))
# The skill as install.sh lays it out: bg_task.py with the relay's iris_work.py beside it.
SKILL_DIR = TMP / "skill"
SKILL_DIR.mkdir()
shutil.copy(HERE / "bg_task.py", SKILL_DIR / "bg_task.py")
shutil.copy(
    HERE.parents[2] / "services/iris-voice-relay/iris_work.py",
    SKILL_DIR / "iris_work.py",
)
MODULE = SKILL_DIR / "bg_task.py"
HOME = TMP / "home"
BIN = TMP / "bin"  # the only PATH entry: a fake hermes, and no systemd-run
SYSBIN = (
    TMP / "sysbin"
)  # fake systemd-run and systemctl, put in front of BIN for one test
(HOME / ".hermes/logs").mkdir(parents=True)
BIN.mkdir()
SYSBIN.mkdir()

os.environ["HOME"] = str(HOME)
os.environ["PATH"] = str(BIN)
# The owner's always-work terms, a made-up organisation in a file of their own.
SITE_TERMS = TMP / "site-work-terms"
SITE_TERMS.write_text("# made up\nacmecorp\nacme corp\n")
os.environ["IRIS_SITE_WORK_TERMS"] = str(SITE_TERMS)
for _key in [
    k
    for k in os.environ
    if k.startswith(("IRIS_BG_", "FAKE_")) or k in ("IRIS_DATA_DIR", "HERMES_HOME")
]:
    del os.environ[_key]

spec = importlib.util.spec_from_file_location("bg_task", MODULE)
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)

FAKE_SEND = r"""#!__PYTHON__
import json, os, sys, time

# `iris-matrix-send`: log the call (argv and the message on stdin), then answer as told
stdin_text = sys.stdin.read()
if os.environ.get("FAKE_SEND_LOG"):
    with open(os.environ["FAKE_SEND_LOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin_text}) + "\n")
time.sleep(float(os.environ.get("FAKE_SEND_SLEEP", "0")))
if os.environ.get("FAKE_SEND_RC", "0") != "0":
    print("send refused: no such room", file=sys.stderr)
elif os.environ.get("FAKE_SEND_QUEUED"):
    print("queued: the homeserver is unreachable; the gateway will retry", file=sys.stderr)
sys.exit(int(os.environ.get("FAKE_SEND_RC", "0")))
"""

FAKE_HERMES = r"""#!__PYTHON__
import json, os, sys, time

mode = os.environ.get("FAKE_HERMES_MODE", "ok")
note = os.environ.get("FAKE_HERMES_LOG")
if note:
    with open(note, "w") as f:
        json.dump({"argv": sys.argv[1:], "pid": os.getpid()}, f)


def emit(**event):
    print(json.dumps(event), flush=True)


ANSWER = "Checked it.\nSPOKEN: The deployment is up."


def init(session):
    emit(type="system", subtype="init", model="fake", session_id=session)


def work(session, wait=None):
    init(session)
    print("this line is not json", flush=True)
    print("[1, 2]", flush=True)
    emit(type="text", text="check")
    emit(type="text", text="ing")
    emit(type="tool_use", name="terminal", input={"command": "ls /srv"})
    emit(type="tool_result", name="terminal", output="permission denied", is_error=True)
    emit(type="tool_result", name="terminal", output="fine", is_error=False)
    emit(type="text", text="all done")
    if wait:
        wait()
    emit(type="result", session_id=session, exit_code=0, text=ANSWER)


def wait_for_gate():
    for _ in range(600):
        if os.path.exists(os.environ["FAKE_HERMES_GATE"]):
            return
        time.sleep(0.05)


if mode == "ok":
    work("sess-ok")
elif mode == "gate":
    work("sess-gate", wait_for_gate)
elif mode == "late":  # the init event comes before the session exists
    init("")
    emit(type="result", session_id="sess-late", exit_code=0, text="Did part of it.\nSPOKEN: The deployment is up.")
elif mode == "slow":  # answers, but after the time budget
    init("sess-slow")
    time.sleep(float(os.environ["FAKE_HERMES_SLEEP"]))
    emit(type="result", session_id="sess-slow", exit_code=0, text=ANSWER)
elif mode == "slow-silent":
    init("sess-slow")
    time.sleep(float(os.environ["FAKE_HERMES_SLEEP"]))
elif mode == "fail":
    init("sess-fail")
    print("session_id: sess-fail", file=sys.stderr)
    print("Error: provider unreachable", file=sys.stderr)
    sys.exit(1)
elif mode == "maxiter-stderr":
    init("sess-fail")
    print("Reached maximum iterations (7).", file=sys.stderr)
    sys.exit(1)
elif mode == "errresult":
    init("sess-err")
    emit(type="result", session_id="sess-err", exit_code=1, text="", error="provider says\nno")
    sys.exit(1)
elif mode == "silent":
    init("sess-silent")
else:
    sys.exit(3)
"""

FAKE_SYSTEMCTL = r"""#!__PYTHON__
import os, sys
if "stop" in sys.argv[1:]:
    if os.environ.get("FAKE_SYSTEMCTL_LOG"):
        with open(os.environ["FAKE_SYSTEMCTL_LOG"], "a") as f:
            f.write(" ".join(sys.argv[1:]) + "\n")
    sys.exit(int(os.environ.get("FAKE_SYSTEMCTL_STOP_RC", "0")))
state = os.environ.get("FAKE_SYSTEMD_STATE", "running")
print(state)
sys.exit(0 if state == "running" else 1)
"""

FAKE_WORKER = r"""import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(child.pid, flush=True)
time.sleep(60)
"""

FAKE_SYSTEMD_RUN = r"""#!__PYTHON__
import os, sys
with open(os.environ["FAKE_SYSTEMD_RUN_LOG"], "w") as f:
    f.write("\n".join(sys.argv[1:]))
rest = [a for a in sys.argv[1:] if not a.startswith("--")]
os.execv(rest[0], rest)
"""

RECORD_SCHEMA = {
    "id", "kind", "title", "goal", "status", "started", "started_ts", "pid", "steps",
    "last_step", "last_step_ts", "answer", "spoken", "error", "seconds", "budget_s",
    "model", "provider", "result", "owner_target",
}  # fmt: skip
TITLE = "the TTS deployment"
SPOKEN_OK = "The deployment is up."


def write_executable(path, text):
    path.write_text(text.replace("__PYTHON__", sys.executable))
    path.chmod(0o755)


write_executable(BIN / "hermes", FAKE_HERMES)
write_executable(BIN / "iris-matrix-send", FAKE_SEND)
write_executable(SYSBIN / "systemctl", FAKE_SYSTEMCTL)
write_executable(SYSBIN / "systemd-run", FAKE_SYSTEMD_RUN)
FAKE_WORKER_PATH = (
    TMP / "fakeworker" / "bg_task.py"
)  # a stand-in whose command line names bg_task.py
FAKE_WORKER_PATH.parent.mkdir()
FAKE_WORKER_PATH.write_text(FAKE_WORKER)


class Tally:
    """Counts the checks and prints each failed one."""

    def __init__(self):
        self.checks = 0
        self.failures = 0

    def record(self, ok, label, detail=""):
        self.checks += 1
        if not ok:
            self.failures += 1
            print(f"FAIL {label}" + (f": {detail}" if detail else ""))


TALLY = Tally()
check = TALLY.record
PROCS = []  # processes started by the tests, killed at the end
CHILD_PIDS = []  # their children


def ns(**kw):
    return types.SimpleNamespace(**kw)


def start_args(
    title=TITLE, goal="deploy it", model=None, provider=None, deliver=None, work=False
):
    """What argparse hands to cmd_start."""
    return ns(
        title=title,
        goal=goal,
        model=model,
        provider=provider,
        deliver=deliver,
        work=work,
    )


def capture(fn, *args):
    """(stdout, stderr, exit code or None) of one call."""
    out, err, code = io.StringIO(), io.StringIO(), None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            fn(*args)
        except SystemExit as exit_:
            code = exit_.code
    return out.getvalue(), err.getvalue(), code


def wait_for(predicate, timeout=30.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    return None


def gone(pid):
    """True when the process no longer exists or is only a zombie."""
    try:
        state = (
            pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        )
    except OSError:
        return True
    return state == "Z"


def reap(pid):
    """Collect a finished child; False when it is not ours or already collected."""
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        return False
    return True


def fresh(name, **env):
    """A new jobs dir and data dir (with a voice-spool) for one test; returns (jobs, spool).
    Jobs speak their result (IRIS_BG_RESULT=speak, the rollback mode) unless the test says
    otherwise; IRIS_BG_RESULT=None leaves the setting unset, which is the default, matrix."""
    base = TMP / name
    spool = base / "data" / "voice-spool"
    spool.mkdir(parents=True)
    for key in [k for k in os.environ if k.startswith(("IRIS_BG_", "FAKE_"))]:
        del os.environ[key]
    os.environ["IRIS_BG_DIR"] = str(base / "jobs")
    os.environ["IRIS_DATA_DIR"] = str(base / "data")
    os.environ["FAKE_HERMES_LOG"] = str(base / "hermes.json")
    os.environ["IRIS_BG_RESULT"] = "speak"
    # Most tests drive the voice notes room; the owner-target tests unset this (None) or set it.
    os.environ["IRIS_OWNER_TARGET"] = "matrix"
    os.environ["IRIS_ENV_FILE"] = str(
        base / "iris-env"
    )  # absent unless a test writes it
    os.environ.update({k: v for k, v in env.items() if v is not None})
    if "IRIS_OWNER_TARGET" in env and env["IRIS_OWNER_TARGET"] is None:
        del os.environ["IRIS_OWNER_TARGET"]
    if "IRIS_BG_RESULT" in env and env["IRIS_BG_RESULT"] is None:
        del os.environ["IRIS_BG_RESULT"]
    (HOME / ".hermes/logs/agent.log").write_text("")
    return base / "jobs", spool


def announcements(spool):
    return [json.loads(p.read_text()) for p in sorted(spool.glob("[0-9]*.json"))]


def read_record(jobs, job_id):
    return json.loads((jobs / f"{job_id}.json").read_text())


def make_job(jobs, job_id, **fields):
    """A full record on disk, as the script writes one."""
    job = {
        "id": job_id, "kind": "helper", "title": "a title", "goal": "a goal",
        "status": "running", "started": "2026-10-19T10:00:00+00:00",
        "started_ts": time.time() - 30, "pid": os.getpid(), "steps": 0,
        "last_step": "", "last_step_ts": time.time(), "answer": "", "spoken": "",
        "error": "", "seconds": None, "model": "claude-haiku-5-5", "provider": "anthropic",
    }  # fmt: skip
    job.update(fields)
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / f"{job_id}.json").write_text(json.dumps(job))
    return job


@contextlib.contextmanager
def systemctl_on_path():
    """The fake systemctl and systemd-run in front of PATH."""
    os.environ["PATH"] = f"{SYSBIN}{os.pathsep}{BIN}"
    try:
        yield
    finally:
        os.environ["PATH"] = str(BIN)


def start_fake_worker(job_id, new_session=True):
    """A stand-in worker with a child: its command line names bg_task.py and the job."""
    command = [sys.executable, str(FAKE_WORKER_PATH), "_run", job_id]
    proc = subprocess.Popen(
        command, stdout=subprocess.PIPE, text=True, start_new_session=new_session
    )
    PROCS.append(proc)
    child = int(proc.stdout.readline())
    CHILD_PIDS.append(child)
    return proc, child


def kill_quietly(pid):
    """SIGKILL, for cleanup; False when the process is already gone."""
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        return False
    return True


def new_job_or_none(title):
    """A new record, or None when the limit refuses it."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return bg._new_job(title, "g")
    except SystemExit:
        return None


def run_worker(title=TITLE, goal="deploy it"):
    """Create a job and run its worker in this process (no detaching); returns its record."""
    job = bg._new_job(title, goal)
    bg.cmd_run(ns(job_id=job["id"]))
    return read_record(pathlib.Path(os.environ["IRIS_BG_DIR"]), job["id"])


def write_agent_log(*pairs):
    lines = [
        f"2026-10-19 10:00:00,000 INFO [{sid}] agent.conversation_loop: Turn ended: reason={reason} model=fake"
        for sid, reason in pairs
    ]
    (HOME / ".hermes/logs/agent.log").write_text("\n".join(lines) + "\n")


def start_detached():
    """cmd_start with the real detach; returns (job id, record)."""
    out, _, code = capture(bg.cmd_start, start_args())
    found = re.match(r"started helper (\S+): ", out)
    check(code is None and found, "start prints the job id", out)
    job_id = found.group(1)
    return job_id, read_record(pathlib.Path(os.environ["IRIS_BG_DIR"]), job_id)


def finished(jobs, job_id):
    def ended():
        record = read_record(jobs, job_id)
        return record if record["status"] != "running" else None

    return wait_for(ended)


def hermes_log():
    return json.loads(pathlib.Path(os.environ["FAKE_HERMES_LOG"]).read_text())


# --- tests -------------------------------------------------------------------------------


def t_sentence():
    cases = [
        ("Did it.\nSPOKEN: The service is up.", "The service is up."),
        ("Work done. SPOKEN: It is done.", "It is done."),  # not at a line start
        ("SPOKEN: first\nmore text\nSPOKEN: second one", "second one"),  # the last one wins
        ("Notes.\nAll set, the files are in place.", "All set, the files are in place."),
        ("SPOKEN: **Done** with `x`, details at https://example.com/a", "Done with x, details at"),
        ("SPOKEN: \U0001f642 All good", "All good"),  # leading emoji
        ('<tool_call>{"name": "terminal"}</tool_call>', ""),
        ('<tool_call>{"name": "terminal", "arguments": {"command": "ls"}}', ""),  # never closed
        ('<tool_call>{"note": "SPOKEN: do not say this"}</tool_call>', ""),
        ('Plan.\n{"name": "terminal", "arguments": {"command": "ls"}}', ""),  # last line is JSON
        ("Reading <arg_key>command</arg_key> now", ""),
        ("x" * 241, ""),  # too long to be a sentence
        ("", ""),
        (None, ""),
    ]  # fmt: skip
    for answer, want in cases:
        got = bg._sentence(answer)
        check(got == want, "_sentence", f"{answer!r}: want {want!r}, got {got!r}")


def t_progress_steps():
    jobs, _ = fresh("progress")
    job = bg._new_job("t", "g")
    progress = bg.Progress(job["id"])
    progress.event({"type": "system", "session_id": "sess-a"})
    check(progress.session_id == "sess-a", "system event gives the session id")
    progress.event({"type": "text", "text": "Looking "})
    progress.event({"type": "text", "text": "around"})
    progress.event(
        {"type": "tool_use", "name": "terminal", "input": {"command": "ls    /srv"}}
    )
    progress.event(
        {"type": "tool_result", "name": "terminal", "output": "fine", "is_error": False}
    )
    progress.event(
        {
            "type": "tool_result",
            "name": "terminal",
            "output": "boom\nbad",
            "is_error": True,
        }
    )
    lines = (jobs / f"{job['id']}.progress").read_text().splitlines()
    check(len(lines) == 3, "three steps logged (note, tool call, failed tool)", lines)
    check(
        lines[0].endswith(" note: Looking around"),
        "text before a tool call is a note",
        lines,
    )
    check(
        lines[1].endswith(" terminal: ls /srv"),
        "tool call shows its command, one line",
        lines,
    )
    check(
        lines[2].endswith(" terminal failed: boom bad"),
        "only a failed tool is logged",
        lines,
    )
    progress.save()  # the record is rewritten at most every 5 seconds while events arrive
    record = read_record(jobs, job["id"])
    check(record["steps"] == 3, "record keeps the step count", record)
    check(
        record["last_step"] == "terminal failed: boom bad",
        "record keeps the latest step",
        record,
    )


def t_progress_result():
    fresh("progress-result")
    progress = bg.Progress(bg._new_job("t", "g")["id"])
    event = {
        "type": "result",
        "session_id": "sess-b",
        "text": " the answer ",
        "error": "bad\nthing",
    }
    answer = progress.event(event)
    check(answer == " the answer ", "result event returns the text", answer)
    check(
        progress.session_id == "sess-b",
        "result event names the session",
        progress.session_id,
    )
    check(
        progress.error == "bad thing",
        "result error is kept on one line",
        progress.error,
    )
    check(progress.event({"type": "weird"}) is None, "unknown event is ignored")
    long = bg._preview({"command": "x " * 200}, 50)
    check(len(long) == 50 and long.endswith("..."), "_preview cuts long text", long)
    check(
        bg._preview({"a": 1, "b": "second"}) == "second",
        "_preview takes the first string value",
    )


def gated_run():
    """Start a job whose hermes waits at a gate, look at it running, open the gate, wait for the end."""
    gate = TMP / "life-gate"
    jobs, spool = fresh("life", FAKE_HERMES_MODE="gate", FAKE_HERMES_GATE=str(gate))
    check(
        shutil.which("systemd-run") is None, "precondition: systemd-run is not on PATH"
    )
    out, _, _ = capture(bg.cmd_start, start_args(title="  the   TTS\ndeployment "))

    job_id = out.split(":")[0].split()[-1]
    run = ns(
        jobs=jobs, spool=spool, out=out, job_id=job_id, new=read_record(jobs, job_id)
    )
    pid = run.new["pid"]
    run.alive, run.pgid = bg._alive(pid), os.getpgid(pid)
    run.hermes_up = wait_for(
        lambda: pathlib.Path(os.environ["FAKE_HERMES_LOG"]).exists()
    )
    run.steps_seen = wait_for(lambda: read_record(jobs, job_id)["steps"] >= 1)
    run.listing = capture(bg.cmd_list, None)[0]
    run.early = announcements(spool)
    gate.write_text("")
    run.done = finished(jobs, job_id) or {}
    reap(pid)
    run.argv = hermes_log()["argv"]
    return run


def life_new_record(run):
    new = run.new
    check(
        run.out == f"started helper {run.job_id}: {TITLE} (about 10 min)\n",
        "start output",
        run.out,
    )
    check(
        set(new) == RECORD_SCHEMA,
        "new record has the schema, without mentioned",
        sorted(set(new) ^ RECORD_SCHEMA),
    )
    check(
        re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", run.job_id) is not None,
        "id format",
        run.job_id,
    )
    check(
        new["kind"] == "helper" and new["status"] == "running",
        "starts as a running helper",
    )
    check(
        new["title"] == TITLE and new["goal"] == "deploy it",
        "title and goal are tidied",
        new,
    )
    check(
        new["budget_s"] == 600 and "unit" not in new,
        "budget_s is recorded, no unit without a scope",
        new,
    )
    started = datetime.fromisoformat(new["started"])
    check(
        started.utcoffset() is not None,
        "started is ISO 8601 with an offset",
        new["started"],
    )
    check(
        abs(started.timestamp() - new["started_ts"]) < 2, "started_ts matches started"
    )


def life_worker(run):
    pid = run.new["pid"]
    check(isinstance(pid, int) and run.alive, "record names a live worker pid", pid)
    check(
        run.pgid == pid, "worker runs in its own session (start_new_session)", run.pgid
    )
    check(run.hermes_up, "worker started hermes")
    check(run.steps_seen, "running record shows steps")
    line = next((x for x in run.listing.splitlines() if x.startswith(run.job_id)), "")
    check(
        " | running (for " in line and TITLE in line and "latest" in line,
        "list shows it running",
        run.listing,
    )
    check(run.early == [], "nothing is announced while it runs")


def life_done(run):
    done = run.done
    spoken = f"Your helper finished {TITLE}: {SPOKEN_OK}"
    check(done.get("status") == "done", "job ends done", done)
    check(done.get("spoken") == spoken, "spoken wording", done.get("spoken"))
    check(
        done.get("answer") == f"Checked it.\nSPOKEN: {SPOKEN_OK}",
        "answer is the result text",
    )
    check(
        done.get("steps") == 5 and done.get("last_step") == "finished",
        "steps include the final one",
        done,
    )
    check(
        isinstance(done.get("seconds"), int) and done["seconds"] >= 0,
        "seconds is whole",
        done.get("seconds"),
    )
    check(
        done.get("mentioned") is False and done.get("error") == "",
        "mentioned is false at the end",
        done,
    )
    check(
        done.get("last_step_ts", 0) >= done.get("started_ts", 1),
        "last_step_ts is an epoch time",
    )
    check(
        not list(run.jobs.glob("*.tmp")),
        "no temporary record file is left",
        list(run.jobs.iterdir()),
    )


def life_log(run):
    lines = (run.jobs / f"{run.job_id}.progress").read_text().splitlines()
    steps = [line.split(" ", 1)[1] for line in lines]
    want = [
        "started",
        "note: checking",
        "terminal: ls /srv",
        "terminal failed: permission denied",
        "finished",
    ]
    check(steps == want, "progress file", steps)
    spoken = f"Your helper finished {TITLE}: {SPOKEN_OK}"
    check(
        announcements(run.spool) == [{"announce": spoken}],
        "one announcement, exact shape",
        announcements(run.spool),
    )


def life_hermes(run):
    argv = run.argv
    prompt = argv[argv.index("-q") + 1]
    want = ["chat", "--oneshot", "--format", "stream-json", "--source", "tool"]
    want += ["--max-turns", "60", "-q"]
    check(argv[:9] == want, "hermes flags", argv[:9])
    check("--run-budget" not in argv, "no --run-budget: the gateway refuses it", argv)
    check(
        flag_values(argv, "-m") == ["claude-haiku-5-5"]
        and flag_values(argv, "--provider") == ["anthropic"],
        "the default model flags are passed",
        argv,
    )
    check(
        "about 10 minutes and 60 steps" in prompt,
        "prompt states the limits",
        prompt[:80],
    )
    check(
        prompt.endswith("Job: deploy it") and "SPOKEN:" in prompt,
        "prompt ends with the goal",
        prompt[-60:],
    )
    check("Work rules:" in prompt, "prompt carries the work rules")


def t_lifecycle():
    """Detached start, the running record, then the finished one."""
    run = gated_run()
    life_new_record(run)
    life_worker(run)
    life_done(run)
    life_log(run)
    life_hermes(run)


def t_hermes_flags():
    fresh("flags", FAKE_HERMES_MODE="ok", IRIS_BG_MODEL="m-1", IRIS_BG_PROVIDER="p-1")
    os.environ.update(IRIS_BG_STEPS="7", IRIS_BG_BUDGET_S="900")
    run_worker()
    seen = hermes_log()["argv"]
    check(
        seen[6:8] == ["--max-turns", "7"] and "--run-budget" not in seen,
        "limits come from the env",
        seen,
    )
    check(
        flag_values(seen, "-m") == ["m-1"]
        and flag_values(seen, "--provider") == ["p-1"],
        "the environment's model and provider win over the default",
        seen,
    )
    check(
        "about 15 minutes and 7 steps" in seen[seen.index("-q") + 1],
        "prompt states the limits",
    )


def t_hermes_path():
    saved = os.environ["PATH"]
    os.environ["PATH"] = str(TMP / "nowhere")
    try:
        fallback = bg._hermes()
    finally:
        os.environ["PATH"] = saved
    check(
        fallback == str(HOME / ".local/bin/hermes"),
        "falls back to ~/.local/bin/hermes",
        fallback,
    )
    check(bg._hermes() == str(BIN / "hermes"), "hermes is found on PATH", bg._hermes())


def t_announce_text():
    _jobs, spool = fresh("announce")
    bg._announce("x" * 400)
    (file,) = spool.glob("*.json")
    check(
        json.loads(file.read_text()) == {"announce": "x" * 280},
        "text is cut to 280 characters",
    )
    check(
        abs(int(file.stem) - int(time.time() * 1000)) < 10_000,
        "name is epoch milliseconds",
        file.name,
    )
    check(
        list(spool.glob(".*")) == [], "no temporary file is left", list(spool.iterdir())
    )
    file.unlink()
    for text in ("y" * 280, "café is open"):
        bg._announce(text)
        (file,) = spool.glob("*.json")
        check(
            json.loads(file.read_text()) == {"announce": text},
            "short text is kept whole",
            text,
        )
        file.unlink()


def t_announce_names():
    _jobs, spool = fresh("announce-names")
    real = bg._now_ms
    bg._now_ms = lambda: 5000
    try:
        for n in range(3):
            bg._announce(f"line {n}")
    finally:
        bg._now_ms = real
    names = sorted(p.name for p in spool.iterdir())
    check(
        names == ["5000.json", "5001.json", "5002.json"],
        "an existing name is bumped by one",
        names,
    )
    texts = [json.loads((spool / n).read_text())["announce"] for n in names]
    check(
        texts == ["line 0", "line 1", "line 2"],
        "bumped files keep their own text",
        texts,
    )


def t_announce_missing_spool():
    fresh("announce-missing")
    other = TMP / "announce-no-spool"
    other.mkdir()
    os.environ["IRIS_DATA_DIR"] = str(other)
    _, err, code = capture(bg._announce, "hello")
    check(
        code is None and "does not exist" in err and "voice-spool" in err,
        "reported on stderr",
        err,
    )
    check(list(other.iterdir()) == [], "the missing spool is not created")


def t_stop_max_iterations():
    _jobs, spool = fresh("stop-log", FAKE_HERMES_MODE="late", IRIS_BG_STEPS="7")
    # The last line for the run's own session wins; other sessions are ignored.
    write_agent_log(
        ("sess-other", "text_response"),
        ("sess-late", "text_response"),
        ("sess-late", "max_iterations_reached"),
    )
    record = run_worker()
    want = (
        f"Your helper stopped before finishing {TITLE} (used all 7 steps): {SPOKEN_OK}"
    )
    check(
        record["status"] == "stopped" and record["error"] == "used all 7 steps",
        "reason from the log",
        record,
    )
    check(record["spoken"] == want, "stopped wording", record["spoken"])
    check(announcements(spool) == [{"announce": want}], "stopped is announced")
    check(
        record["mentioned"] is False and record["answer"].endswith(SPOKEN_OK),
        "stopped keeps the answer",
    )


def t_stop_log_edges():
    fresh("stop-other", FAKE_HERMES_MODE="late", IRIS_BG_STEPS="7")
    write_agent_log(
        ("sess-other", "max_iterations_reached"), ("sess-late", "text_response")
    )
    check(run_worker()["status"] == "done", "another session's stop reason is ignored")
    fresh("stop-iter-budget", FAKE_HERMES_MODE="late", IRIS_BG_STEPS="1")
    write_agent_log(("sess-late", "budget_exhausted"))
    record = run_worker()
    check(record["status"] == "stopped", "budget_exhausted is a step stop", record)
    check(record["error"] == "used all 1 step", "one step is singular", record["error"])


def t_stop_stderr_text():
    _jobs, spool = fresh(
        "stop-stderr", FAKE_HERMES_MODE="maxiter-stderr", IRIS_BG_STEPS="7"
    )
    record = run_worker()
    want = f"Your helper could not finish {TITLE}: it used all 7 steps."
    check(
        record["status"] == "failed" and record["spoken"] == want,
        "maximum iterations on stderr",
        record,
    )
    check(announcements(spool) == [{"announce": want}], "failure announced")


def t_stop_time_limit():
    fresh(
        "stop-time",
        FAKE_HERMES_MODE="slow",
        FAKE_HERMES_SLEEP="1.5",
        IRIS_BG_BUDGET_S="1",
    )
    record = run_worker()
    want = f"Your helper stopped before finishing {TITLE} (hit the 1-minute limit): {SPOKEN_OK}"
    check(
        record["status"] == "stopped" and record["spoken"] == want,
        "time limit with an answer",
        record,
    )
    check(record["seconds"] >= 1, "seconds covers the run", record["seconds"])
    fresh(
        "stop-time-silent",
        FAKE_HERMES_MODE="slow-silent",
        FAKE_HERMES_SLEEP="1.5",
        IRIS_BG_BUDGET_S="1",
    )
    record = run_worker()
    want = f"Your helper could not finish {TITLE}: it hit the 1-minute limit."
    check(
        record["status"] == "failed" and record["spoken"] == want,
        "time limit without an answer",
        record,
    )
    fresh("stop-fast", FAKE_HERMES_MODE="ok", IRIS_BG_BUDGET_S="600")
    check(run_worker()["status"] == "done", "a quick run is not a time-limit stop")


def t_fail_nonzero_exit():
    _jobs, spool = fresh("stop-exit", FAKE_HERMES_MODE="fail")
    record = run_worker()
    want = f"Your helper could not finish {TITLE}."
    check(record["status"] == "failed", "non-zero exit fails the job", record)
    check(
        record["error"] == "Error: provider unreachable",
        "last stderr line is the reason",
        record,
    )
    check(record["spoken"] == want, "the error text is not spoken", record["spoken"])
    check(announcements(spool) == [{"announce": want}], "failure announced")
    check(
        record["answer"] == "" and record["mentioned"] is False,
        "no answer, mentioned false",
    )


def t_fail_reasons():
    fresh("stop-errresult", FAKE_HERMES_MODE="errresult")
    record = run_worker()
    check(
        record["status"] == "failed" and record["error"] == "provider says no",
        "error from the result event",
        record,
    )
    fresh("stop-silent", FAKE_HERMES_MODE="silent")
    record = run_worker()
    check(
        record["status"] == "failed" and record["error"] == "no answer",
        "exit 0 without an answer",
        record,
    )
    fresh("stop-code", FAKE_HERMES_MODE="exit-code")
    check(
        run_worker()["error"] == "exited with code 3",
        "exit code is the last resort reason",
    )


def t_kill_timer():
    """A run still going after its time budget is killed once the grace period is over."""
    fresh(
        "kill",
        FAKE_HERMES_MODE="slow-silent",
        FAKE_HERMES_SLEEP="30",
        IRIS_BG_BUDGET_S="1",
    )
    real = bg.KILL_GRACE_S
    bg.KILL_GRACE_S = 0
    started = time.monotonic()
    try:
        record = run_worker()
    finally:
        bg.KILL_GRACE_S = real
    elapsed = time.monotonic() - started
    check(elapsed < 15, "the run was killed instead of waited for", elapsed)
    check(record["status"] == "failed", "a killed run fails", record)
    check(
        record["error"] == "hit the 1-minute limit",
        "a killed run hit the limit",
        record,
    )


def t_worker_crash():
    _jobs, spool = fresh("crash")
    real = bg._run_hermes

    def boom(*args):
        raise RuntimeError("kaput")

    bg._run_hermes = boom
    try:
        job = bg._new_job("the backup", "g")
        try:
            bg.cmd_run(ns(job_id=job["id"]))
            raised = False
        except RuntimeError:
            raised = True
    finally:
        bg._run_hermes = real
    record = read_record(pathlib.Path(os.environ["IRIS_BG_DIR"]), job["id"])
    want = "Your background job the backup failed."
    check(raised, "a crash in the worker is re-raised")
    check(
        record["status"] == "failed" and record["error"] == "worker error: kaput",
        "crash recorded",
        record,
    )
    check(
        record["spoken"] == want and record["mentioned"] is False,
        "crash wording",
        record,
    )
    check(announcements(spool) == [{"announce": want}], "crash announced")


def t_cancelled_worker_stays_quiet():
    jobs, spool = fresh("quiet")
    real = bg._run_hermes

    def cancelled_meanwhile(job_id, *args):
        bg._update(job_id, status="cancelled", mentioned=True)
        return {
            "answer": "x\nSPOKEN: it finished anyway",
            "rc": 0,
            "seconds": 1.0,
            "reason": "",
        }

    bg._run_hermes = cancelled_meanwhile
    try:
        job = bg._new_job("t", "g")
        bg.cmd_run(ns(job_id=job["id"]))
    finally:
        bg._run_hermes = real
    record = read_record(jobs, job["id"])
    check(
        record["status"] == "cancelled" and record["spoken"] == "",
        "a cancelled job is not overwritten",
        record,
    )
    check(announcements(spool) == [], "a cancelled job announces nothing")


def t_limit_refuses_fourth():
    jobs, _spool = fresh("limit", FAKE_HERMES_MODE="ok")
    for n in range(3):
        make_job(jobs, f"20261019-10000{n}-aaa{n}", title=f"job {n}")
    before = sorted(p.name for p in jobs.iterdir())
    out, _, code = capture(bg.cmd_start, start_args(title="fourth", goal="g"))
    check(code == 1, "fourth start exits 1", (code, out))
    check(
        out.startswith("busy: 3 background jobs already running"), "busy message", out
    )
    check(
        sorted(p.name for p in jobs.iterdir()) == before,
        "a refused start leaves no record",
    )
    check(
        not pathlib.Path(os.environ["FAKE_HERMES_LOG"]).exists(),
        "a refused start runs nothing",
    )


def t_limit_settings():
    fresh("limit-settings")
    os.environ["IRIS_BG_MAX_RUNNING"] = "4"
    check(bg._max_running() == 4, "limit comes from IRIS_BG_MAX_RUNNING")
    jobs = pathlib.Path(os.environ["IRIS_BG_DIR"])
    for n in range(3):
        make_job(jobs, f"20261019-10000{n}-aaa{n}")
    check(
        new_job_or_none("fourth") is not None, "a fourth job fits under a limit of four"
    )
    os.environ["IRIS_BG_MAX_RUNNING"] = "0"
    check(bg._max_running() == 3, "a limit of zero is replaced by the default")
    os.environ["IRIS_BG_MAX_RUNNING"] = "many"
    check(
        bg._max_running() == 3,
        "a limit that is not a number is replaced by the default",
    )


def t_limit_ended_jobs():
    jobs, _spool = fresh("limit-ended", IRIS_BG_MAX_RUNNING="1")
    for n, status in enumerate(("done", "failed", "stopped", "cancelled")):
        make_job(jobs, f"20261019-10000{n}-bbb{n}", status=status)
    check(
        new_job_or_none("fits") is not None,
        "finished jobs do not count against the limit",
    )


def t_limit_dead_worker():
    jobs, spool = fresh("limit-dead", IRIS_BG_MAX_RUNNING="1")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    make_job(jobs, "20261019-100000-dead", pid=dead.pid)
    job = new_job_or_none("fits")
    record = read_record(jobs, "20261019-100000-dead")
    spoken = "Your background job a title stopped without a result."
    check(
        job is not None and record["status"] == "failed",
        "a dead worker is not counted",
        record,
    )
    check(record["error"] == "worker exited unexpectedly", "dead worker error", record)
    check(
        record.get("mentioned") is False,
        "dead worker record has mentioned false",
        record,
    )
    check(record["spoken"] == spoken, "dead worker record has the spoken text", record)
    check(
        announcements(spool) == [{"announce": spoken}],
        "a dead worker is announced",
        announcements(spool),
    )
    bg._jobs()
    check(
        len(announcements(spool)) == 1,
        "a dead worker is announced once",
        announcements(spool),
    )


def t_dead_worker_claimed_elsewhere():
    """Two processes can find the same dead worker; only the one that claims it announces."""
    jobs, spool = fresh("dead-claimed")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    make_job(jobs, "20261019-100000-dead", pid=dead.pid)
    (jobs / "20261019-100000-dead.dead").write_text("")
    bg._jobs()
    record = read_record(jobs, "20261019-100000-dead")
    check(
        record["status"] == "failed" and record.get("mentioned") is False,
        "the record is still failed",
        record,
    )
    check(announcements(spool) == [], "the second finder does not announce again")


SLEEPER = "import time; time.sleep(60)"
JOB = "20261019-100000-cccc"
UNIT = f"iris-bg-{JOB}-1792390684.scope"


def t_cancel_group():
    """A worker leads its own session: the whole group gets SIGTERM, children included."""
    jobs, _spool = fresh("cancel")
    parent, child_pid = start_fake_worker(JOB)
    make_job(jobs, JOB, title="the move", pid=parent.pid)
    out, _, code = capture(bg.cmd_cancel, ns(job_id=JOB))
    check(out == f"cancelled {JOB}: the move\n" and code is None, "cancel output", out)
    record = read_record(jobs, JOB)
    check(
        record["status"] == "cancelled" and record["mentioned"] is True,
        "cancel marks the record",
        record,
    )
    check(
        isinstance(record["seconds"], int) and record["seconds"] >= 29,
        "cancel records seconds",
        record["seconds"],
    )
    check(parent.wait(timeout=10) == -signal.SIGTERM, "the worker got SIGTERM")
    check(
        wait_for(lambda: gone(child_pid), 10),
        "the worker's child in the same group is stopped too",
    )


def t_cancel_non_leader():
    """A worker that is not a group leader is signalled alone; the caller's own group is never hit."""
    jobs, _spool = fresh("cancel-plain")
    plain, child_pid = start_fake_worker(JOB, new_session=False)
    check(
        os.getpgid(plain.pid) == os.getpgrp(),
        "precondition: the worker shares this group",
    )
    make_job(jobs, JOB, pid=plain.pid)
    capture(bg.cmd_cancel, ns(job_id=JOB))
    check(plain.wait(timeout=10) == -signal.SIGTERM, "a non-leader gets SIGTERM alone")
    check(not gone(child_pid), "the group was not signalled")


def t_cancel_leaves_other_programs_alone():
    """A pid that is not this job's worker (it may be reused) is never signalled."""
    jobs, _spool = fresh("cancel-foreign")
    other = subprocess.Popen([sys.executable, "-c", SLEEPER], start_new_session=True)
    PROCS.append(other)
    other_job, _child = start_fake_worker(
        "20261019-999999-ffff"
    )  # bg_task.py, but another job
    make_job(jobs, JOB, pid=other.pid)
    make_job(jobs, "20261019-100001-cccc", pid=other_job.pid)
    sent = []  # every signal bg_task.py sends while cancelling: kill is synchronous, so
    real_kill, real_killpg = (
        os.kill,
        os.killpg,
    )  # no wait is needed to know none went out
    with (
        mock.patch.object(
            os, "kill", lambda pid, sig: sent.append((pid, sig)) or real_kill(pid, sig)
        ),
        mock.patch.object(
            os,
            "killpg",
            lambda pgid, sig: sent.append((pgid, sig)) or real_killpg(pgid, sig),
        ),
    ):
        for job_id in (JOB, "20261019-100001-cccc"):
            out, _, _ = capture(bg.cmd_cancel, ns(job_id=job_id))
            check(
                "no running worker was found" in out,
                "cancel says nothing was stopped",
                out,
            )
    terms = [(pid, sig) for pid, sig in sent if sig != 0]
    check(terms == [], "no signal was sent to either process", terms)
    check(other.poll() is None, "a program that is not a worker is left alone")
    check(other_job.poll() is None, "another job's worker is left alone")
    check(
        read_record(jobs, JOB)["status"] == "cancelled",
        "the record is still marked cancelled",
    )


def cancel_with_unit(n, unit, on_path, **env):
    """Cancel a job whose fake worker has `unit` in its record; (worker, systemctl log lines)."""
    log = TMP / f"cancel-unit-{n}.log"
    jobs, _spool = fresh(f"cancel-unit-{n}", FAKE_SYSTEMCTL_LOG=str(log), **env)
    worker, _child = start_fake_worker(JOB)
    make_job(jobs, JOB, pid=worker.pid, **({"unit": unit} if unit else {}))
    if on_path:
        with systemctl_on_path():
            capture(bg.cmd_cancel, ns(job_id=JOB))
    else:
        capture(bg.cmd_cancel, ns(job_id=JOB))
    return worker, (log.read_text().splitlines() if log.exists() else [])


def t_cancel_stops_the_unit():
    worker, calls = cancel_with_unit(0, UNIT, True)
    check(
        calls == [f"--user stop {UNIT}"],
        "cancel runs systemctl --user stop <unit>",
        calls,
    )
    time.sleep(0.3)
    check(
        worker.poll() is None,
        "a successful stop replaces the signal (the fake systemctl kills nothing)",
    )


FALLBACKS = (
    (
        "systemctl stop fails",
        UNIT,
        True,
        {"FAKE_SYSTEMCTL_STOP_RC": "1"},
        [f"--user stop {UNIT}"],
    ),
    ("no systemctl", UNIT, False, {}, []),
    ("unit name is not ours", "--help", True, {}, []),
    ("no unit in the record", None, True, {}, []),
)


def t_cancel_falls_back_to_signal():
    for n, (label, unit, on_path, env, want_calls) in enumerate(FALLBACKS, start=1):
        worker, calls = cancel_with_unit(n, unit, on_path, **env)
        check(
            worker.wait(timeout=10) == -signal.SIGTERM,
            f"{label}: the worker is signalled",
        )
        check(calls == want_calls, f"{label}: systemctl calls", calls)


def t_cancel_refusals():
    jobs, _spool = fresh("cancel-refusals")
    make_job(jobs, "20261019-100002-cccc", status="done", pid=os.getpid())
    out, _, code = capture(bg.cmd_cancel, ns(job_id="20261019-100002-cccc"))
    check(
        out == "20261019-100002-cccc is already done\n" and code is None,
        "cancel of a finished job",
        out,
    )
    check(
        read_record(jobs, "20261019-100002-cccc")["status"] == "done",
        "a finished job is left alone",
    )
    # A record outside the jobs directory must not be reachable through a crafted id.
    make_job(jobs.parent, "outside", status="done", pid=None)
    for bad in ("20261019-999999-ffff", "../../etc/passwd", "../outside", ""):
        out, _, code = capture(bg.cmd_cancel, ns(job_id=bad))
        check(
            code == 1 and out == f"no such job: {bad}\n",
            "cancel of an unknown id",
            (bad, code, out),
        )


def t_cancel_live():
    """The whole path: the detached worker and the hermes it started both stop."""
    gate = TMP / "cancel-gate"
    jobs, spool = fresh(
        "cancel-live", FAKE_HERMES_MODE="gate", FAKE_HERMES_GATE=str(gate)
    )
    job_id, record = start_detached()
    worker = record["pid"]
    check(
        wait_for(lambda: pathlib.Path(os.environ["FAKE_HERMES_LOG"]).exists()),
        "hermes started",
    )
    hermes_pid = hermes_log()["pid"]
    capture(bg.cmd_cancel, ns(job_id=job_id))
    reap(worker)
    check(
        wait_for(lambda: gone(worker) and gone(hermes_pid), 10),
        "worker and hermes both stop",
    )
    gate.write_text("")
    time.sleep(0.3)
    record = read_record(jobs, job_id)
    check(record["status"] == "cancelled", "a cancelled job stays cancelled", record)
    check(announcements(spool) == [], "a cancelled job stays silent")


ENV_KEYS = (
    "IRIS_BG_STEPS",
    "IRIS_BG_MODEL",
    "IRIS_BG_PROVIDER",
    "IRIS_BG_TOOLSETS",
    "IRIS_BG_RESULT",
    "IRIS_BG_DIR",
    "BG_STEPS",
)
ENV_KEYS += ("HERMES_API_KEY", "IRIS_DATA_DIR", "NOT_A_BG_KEY")
ENV_FILE = """# IRIS_BG_DIR=/commented/out
IRIS_BG_STEPS=9
export IRIS_BG_MODEL="quoted-model"
IRIS_BG_PROVIDER=from-file
IRIS_BG_TOOLSETS=terminal,t3code
IRIS_BG_RESULT=speak
BG_STEPS=3
HERMES_API_KEY=placeholder-value
IRIS_DATA_DIR=/somewhere/else
NOT_A_BG_KEY=1
IRIS_BG_NO_EQUALS
"""


def t_env_file():
    fresh("env")
    for key in ENV_KEYS:
        os.environ.pop(key, None)
    os.environ["IRIS_BG_PROVIDER"] = "from-process"
    env_file = HOME / ".hermes/.env"
    env_file.write_text(ENV_FILE)
    try:
        bg._load_settings()
        check(os.environ.get("IRIS_BG_STEPS") == "9", "IRIS_BG_STEPS is read from .env")
        check(
            os.environ.get("IRIS_BG_MODEL") == "quoted-model",
            "export and quotes are handled",
        )
        check(
            os.environ["IRIS_BG_PROVIDER"] == "from-process",
            "a value already in the environment wins",
        )
        check(
            os.environ.get("IRIS_BG_TOOLSETS") == "terminal,t3code",
            "IRIS_BG_TOOLSETS is read from .env",
        )
        check(
            os.environ.get("IRIS_BG_RESULT") == "speak"
            and bg._result_mode() == "speak",
            "IRIS_BG_RESULT is read from .env",
        )
        for other in (
            "BG_STEPS",
            "HERMES_API_KEY",
            "IRIS_DATA_DIR",
            "NOT_A_BG_KEY",
            "IRIS_BG_DIR",
        ):
            check(other not in os.environ, f"{other} in .env is not read")
        check(bg._steps_limit() == 9, "the value from .env is used")
    finally:
        env_file.unlink()
        for key in ENV_KEYS:
            os.environ.pop(key, None)
    bg._load_settings()  # no file: nothing happens
    check("IRIS_BG_STEPS" not in os.environ, "a missing .env is fine")


def t_env_defaults():
    fresh("env-defaults")
    for key in ENV_KEYS:
        os.environ.pop(key, None)
    check(
        bg._jobs_dir() == HOME / ".hermes/background",
        "default records directory",
        bg._jobs_dir(),
    )
    check(
        bg._spool_dir() == HOME / ".local/share/iris/voice-spool",
        "default spool directory",
        bg._spool_dir(),
    )
    check(
        (bg._max_running(), bg._budget_s(), bg._steps_limit()) == (3, 600, 60),
        "defaults 3, 600, 60",
    )
    os.environ["IRIS_BG_STEPS"] = "-4"
    os.environ["IRIS_BG_BUDGET_S"] = "soon"
    check(
        (bg._budget_s(), bg._steps_limit()) == (600, 60),
        "bad numbers fall back to the defaults",
    )
    os.environ["IRIS_BG_DIR"] = "~/elsewhere"
    check(bg._jobs_dir() == HOME / "elsewhere", "IRIS_BG_DIR expands ~", bg._jobs_dir())
    os.environ["IRIS_DATA_DIR"] = "~/data"
    check(
        bg._spool_dir() == HOME / "data/voice-spool",
        "IRIS_DATA_DIR sets the spool",
        bg._spool_dir(),
    )


def flag_values(argv, flag):
    """The values that follow `flag` in a command line (an empty list when it is absent)."""
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == flag]


def t_model_choice():
    fresh("model-choice")
    default = (bg.DEFAULT_MODEL, bg.DEFAULT_PROVIDER)
    check(
        default == ("claude-haiku-5-5", "anthropic"),
        "the built-in default is Haiku on Anthropic",
        default,
    )
    check(bg._model_choice() == default, "no flag, no environment: the default")
    os.environ["IRIS_BG_MODEL"] = "env-model"
    check(
        bg._model_choice() == ("env-model", None),
        "a model alone is passed as given, without the default provider",
        bg._model_choice(),
    )
    os.environ["IRIS_BG_PROVIDER"] = "env-provider"
    check(
        bg._model_choice() == ("env-model", "env-provider"),
        "the environment wins over the default",
        bg._model_choice(),
    )
    check(
        bg._model_choice("flag-model", "flag-provider")
        == ("flag-model", "flag-provider"),
        "the flags win over the environment",
    )
    check(
        bg._model_choice("flag-model", None) == ("flag-model", None),
        "a flag model alone does not borrow the environment's provider",
        bg._model_choice("flag-model", None),
    )
    check(
        bg._model_choice(None, "flag-provider") == (None, "flag-provider"),
        "a flag provider alone does not borrow the environment's model",
        bg._model_choice(None, "flag-provider"),
    )
    os.environ.pop("IRIS_BG_MODEL")
    os.environ.pop("IRIS_BG_PROVIDER")
    check(
        bg._model_choice(None, "flag-provider") == (None, "flag-provider"),
        "a flag provider alone does not borrow the default model",
    )
    os.environ["IRIS_BG_MODEL"] = ""
    os.environ["IRIS_BG_PROVIDER"] = ""
    check(bg._model_choice() == default, "empty environment values count as unset")
    check(bg._model_choice("", "") == default, "empty flags count as not given")
    for key in ("IRIS_BG_MODEL", "IRIS_BG_PROVIDER"):
        os.environ.pop(key)


def t_model_ignores_config():
    fresh("model-config")
    config = HOME / ".hermes/config.yaml"
    config.write_text("delegation:\n  model: cfg-model\n  provider: cfg-provider\n")
    try:
        check(
            bg._model_choice() == (bg.DEFAULT_MODEL, bg.DEFAULT_PROVIDER),
            "delegation.model in config.yaml is no longer read",
            bg._model_choice(),
        )
    finally:
        config.unlink()


def t_helper_defaults():
    fresh("helper-defaults", FAKE_HERMES_MODE="ok")
    record = run_worker()
    argv = hermes_log()["argv"]
    check(flag_values(argv, "-m") == ["claude-haiku-5-5"], "default model", argv)
    check(flag_values(argv, "--provider") == ["anthropic"], "default provider", argv)
    check(
        flag_values(argv, "-t") == ["a2a,file,memory,skills,terminal,web,t3code"],
        "default toolset list",
        argv,
    )
    check(
        (record["model"], record["provider"]) == ("claude-haiku-5-5", "anthropic"),
        "the record holds the default model and provider",
        record,
    )


def start_helper(*flags, goal="deploy it\n"):
    """`start --goal -` as a program with extra flags; returns the finished record."""
    jobs = pathlib.Path(os.environ["IRIS_BG_DIR"])
    done = cli("start", "--title", TITLE, "--goal", "-", *flags, input=goal)
    found = re.match(r"started helper (\S+): ", done.stdout)
    check(done.returncode == 0 and found, "start with flags works", done)
    return finished(jobs, found.group(1)) or {}


def t_helper_flags():
    fresh(
        "helper-flags",
        FAKE_HERMES_MODE="ok",
        IRIS_BG_MODEL="env-model",
        IRIS_BG_PROVIDER="env-provider",
    )
    record = start_helper("--model", "flag-model", "--provider", "flag-provider")
    argv = hermes_log()["argv"]
    check(flag_values(argv, "-m") == ["flag-model"], "--model beats the env", argv)
    check(
        flag_values(argv, "--provider") == ["flag-provider"],
        "--provider beats the env",
        argv,
    )
    check(
        (record.get("model"), record.get("provider"))
        == ("flag-model", "flag-provider"),
        "the record holds the flags' model and provider",
        record,
    )
    record = start_helper("--provider", "flag-provider")
    argv = hermes_log()["argv"]
    check(
        "-m" not in argv and flag_values(argv, "--provider") == ["flag-provider"],
        "a provider alone is passed as given: no model flag, no borrowed model",
        argv,
    )
    check(
        (record.get("model"), record.get("provider")) == (None, "flag-provider"),
        "the record holds the half given pair",
        record,
    )
    start_helper()
    argv = hermes_log()["argv"]
    check(
        flag_values(argv, "-m") == ["env-model"]
        and flag_values(argv, "--provider") == ["env-provider"],
        "without flags the environment is used",
        argv,
    )


def t_helper_toolsets():
    fresh(
        "helper-toolsets-1", FAKE_HERMES_MODE="ok", IRIS_BG_TOOLSETS="terminal,t3code"
    )
    run_worker()
    argv = hermes_log()["argv"]
    check(
        flag_values(argv, "-t") == ["terminal,t3code"],
        "a custom IRIS_BG_TOOLSETS is passed as given",
        argv,
    )
    fresh("helper-toolsets-2", FAKE_HERMES_MODE="ok", IRIS_BG_TOOLSETS="")
    run_worker()
    argv = hermes_log()["argv"]
    check(
        "-t" not in argv and "--toolsets" not in argv,
        "an empty IRIS_BG_TOOLSETS leaves out -t",
        argv,
    )
    check(
        flag_values(argv, "-m") == ["claude-haiku-5-5"]
        and flag_values(argv, "--provider") == ["anthropic"],
        "the model flags stay when -t is left out",
        argv,
    )
    env_file = HOME / ".hermes/.env"
    fresh("helper-toolsets-3", FAKE_HERMES_MODE="ok")
    env_file.write_text("IRIS_BG_TOOLSETS=\n")
    try:
        bg._load_settings()
        check(bg._toolsets() == "", "an empty IRIS_BG_TOOLSETS in .env means no -t")
        os.environ.pop("IRIS_BG_TOOLSETS")
        env_file.write_text('export IRIS_BG_TOOLSETS="file,t3code"\n')
        bg._load_settings()
        check(
            bg._toolsets() == "file,t3code",
            "IRIS_BG_TOOLSETS is read from .env",
            bg._toolsets(),
        )
    finally:
        env_file.unlink()
        os.environ.pop("IRIS_BG_TOOLSETS", None)
    check(bg._toolsets() == bg.DEFAULT_TOOLSETS, "unset: the default list")


def t_worker_uses_record():
    jobs, _spool = fresh(
        "helper-record",
        FAKE_HERMES_MODE="ok",
        IRIS_BG_MODEL="env-model",
        IRIS_BG_PROVIDER="env-provider",
    )
    job = bg._new_job(TITLE, "g")
    other = bg._new_job(TITLE, "g", "flag-model", "flag-provider")
    check(
        (job["model"], job["provider"]) == ("env-model", "env-provider")
        and read_record(jobs, job["id"])["model"] == "env-model",
        "start stores the resolved model and provider in the record",
        job,
    )
    check(
        (other["model"], other["provider"]) == ("flag-model", "flag-provider"),
        "start stores the flags' model and provider",
        other,
    )
    os.environ["IRIS_BG_MODEL"] = "later-model"
    os.environ["IRIS_BG_PROVIDER"] = "later-provider"
    bg.cmd_run(ns(job_id=job["id"]))
    argv = hermes_log()["argv"]
    check(
        flag_values(argv, "-m") == ["env-model"]
        and flag_values(argv, "--provider") == ["env-provider"],
        "the worker uses the record's model, not the environment at worker time",
        argv,
    )
    make_job(jobs, "20261019-100000-aaaa", model="only-model", provider=None)
    bg.cmd_run(ns(job_id="20261019-100000-aaaa"))
    argv = hermes_log()["argv"]
    check(
        flag_values(argv, "-m") == ["only-model"] and "--provider" not in argv,
        "a record with only a model runs with only -m",
        argv,
    )


def t_launch_systemd():
    jobs, _spool = fresh(
        "sysd", FAKE_HERMES_MODE="ok", FAKE_SYSTEMD_RUN_LOG=str(TMP / "sysd-run.log")
    )
    with systemctl_on_path():
        job_id, _ = start_detached()
        record = finished(jobs, job_id)
        reap(read_record(jobs, job_id)["pid"])
    argv = pathlib.Path(os.environ["FAKE_SYSTEMD_RUN_LOG"]).read_text().splitlines()
    check(
        argv[:4] == ["--user", "--scope", "--quiet", "--collect"],
        "systemd-run flags",
        argv[:4],
    )
    check(
        re.fullmatch(rf"--unit=iris-bg-{job_id}-\d{{10}}", argv[4]) is not None,
        "unit name",
        argv[4],
    )
    unit = argv[4].removeprefix("--unit=") + ".scope"
    check(
        record.get("unit") == unit,
        "the record names the scope unit, with its suffix",
        record,
    )
    check(
        argv[5:] == [sys.executable, str(MODULE), "_run", job_id],
        "worker command",
        argv[5:],
    )
    check(
        record is not None and record["status"] == "done",
        "the worker ran inside the fake scope",
        record,
    )


def t_launch_without_user_manager():
    jobs, _spool = fresh(
        "sysd-off", FAKE_HERMES_MODE="ok", FAKE_SYSTEMD_STATE="offline"
    )
    os.environ["FAKE_SYSTEMD_RUN_LOG"] = str(TMP / "sysd-off.log")
    with systemctl_on_path():
        job_id, _ = start_detached()
        record = finished(jobs, job_id)
        reap(read_record(jobs, job_id)["pid"])
    check("unit" not in (record or {}), "no unit is recorded without a scope", record)
    check(not (TMP / "sysd-off.log").exists(), "an offline user manager is not used")
    check(
        record is not None and record["status"] == "done", "the job still runs", record
    )


LIST_ROWS = (
    ("20261019-100000-aaaa", "running", "running one"),
    ("20261019-100001-bbbb", "done", "done one"),
    ("20261019-100002-cccc", "stopped", "stopped one"),
    ("20261019-100003-dddd", "failed", "failed one"),
)


def list_rows(jobs):
    now = time.time()
    make_job(
        jobs,
        LIST_ROWS[0][0],
        title="running one",
        steps=4,
        last_step="terminal: ls /srv",
        last_step_ts=now - 12,
    )
    make_job(
        jobs,
        LIST_ROWS[1][0],
        title="done one",
        status="done",
        seconds=42,
        mentioned=False,
    )
    make_job(
        jobs,
        LIST_ROWS[2][0],
        title="stopped one",
        status="stopped",
        seconds=600,
        error="used all 60 steps",
    )
    make_job(
        jobs,
        LIST_ROWS[3][0],
        title="failed one",
        status="failed",
        seconds=200,
        error="Error: nope",
    )
    (jobs / "notes.json").write_text("{broken")
    out, _, _ = capture(bg.cmd_list, None)
    return {line.split(" | ")[0]: line for line in out.splitlines()}


def t_list_lines():
    jobs, _spool = fresh("report")
    check(capture(bg.cmd_list, None)[0] == "no background jobs\n", "list with no jobs")
    rows = list_rows(jobs)
    check(len(rows) == 4, "one line per job, a broken file is skipped", rows)
    for job_id, status, title in LIST_ROWS:
        parts = rows[job_id].split(" | ")
        ok = (
            parts[1] == "helper"
            and parts[2].startswith(status)
            and parts[3].startswith(title)
        )
        check(ok, f"list line for {status} has id, status and title", rows[job_id])


def t_list_details():
    jobs, _spool = fresh("report-details")
    rows = list_rows(jobs)
    running, done, stopped, failed = (rows[row[0]] for row in LIST_ROWS)
    pattern = r"running \(for \d+ s\) \| running one \| 4 steps, latest 1\d s ago: terminal: ls /srv$"
    check(
        re.search(pattern, running),
        "running line shows steps and the latest step",
        running,
    )
    check(
        "done (42 s) | done one" in done and "steps" not in done,
        "done line shows how long it took",
        done,
    )
    check(
        "stopped (10 min) | stopped one | used all 60 steps" in stopped,
        "stopped line shows the reason",
    )
    check(
        failed.endswith("| failed one | Error: nope"),
        "failed line shows the error",
        failed,
    )


def t_list_newest():
    jobs, _spool = fresh("report-many")
    for n in range(20):
        make_job(
            jobs,
            f"20261019-1000{n:02d}-aaaa",
            status="done",
            seconds=1,
            title=f"job {n}",
        )
    lines = capture(bg.cmd_list, None)[0].splitlines()
    check(
        len(lines) == 15 and "job 5" in lines[0] and "job 19" in lines[-1],
        "list shows the 15 newest",
        lines[:1],
    )


def t_show():
    jobs, _spool = fresh("report-show")
    make_job(jobs, "20261019-100000-eeee", title="show me", status="stopped", error="hit the 10-minute limit",
             answer="Half of it.\nSPOKEN: Half done.", goal="do the thing")  # fmt: skip
    steps = "".join(f"10:00:0{n} step {n}\n" for n in range(6))
    (jobs / "20261019-100000-eeee.progress").write_text(steps)
    out, _, code = capture(bg.cmd_show, ns(job_id="20261019-100000-eeee", steps=2))
    lines = out.splitlines()
    at = lines.index("recent steps:")
    check(
        code is None
        and lines[0] == "20261019-100000-eeee | helper | stopped | show me",
        "show first line",
        lines[:1],
    )
    check(
        lines[1] == "started 2026-10-19T10:00:00+00:00, 6 steps logged",
        "show started line",
        lines[1],
    )
    check("goal: do the thing" in lines, "show prints the goal")
    check(
        lines[at + 1 : at + 3] == ["  10:00:04 step 4", "  10:00:05 step 5"],
        "only the last steps asked for",
        out,
    )
    check(
        "Half of it." in lines and "stopped because: hit the 10-minute limit" in lines,
        "result and reason",
        out,
    )
    out, _, _ = capture(bg.cmd_show, ns(job_id="20261019-100000-eeee", steps=0))
    check("recent steps:" not in out, "show with --steps 0 prints no steps")


def t_show_model():
    jobs, _spool = fresh("report-model")
    job_id = "20261019-100000-aaaa"
    shows = {
        "model: claude-sonnet-5-5 (anthropic)": ("claude-sonnet-5-5", "anthropic"),
        "model: only-model": ("only-model", None),
        "model: Hermes's default model (only-provider)": (None, "only-provider"),
    }
    for line, (model, provider) in shows.items():
        make_job(jobs, job_id, model=model, provider=provider)
        out = capture(bg.cmd_show, ns(job_id=job_id, steps=0))[0].splitlines()
        check(
            line in out and out.index(line) == 2,
            "show names the model after the started line",
            out,
        )
    make_job(jobs, job_id, model=None, provider=None)  # a record without a model
    out = capture(bg.cmd_show, ns(job_id=job_id, steps=0))[0]
    check("model:" not in out, "show prints no model line when there is none", out)


def t_show_unknown():
    fresh("report-unknown")
    out, _, code = capture(bg.cmd_show, ns(job_id="20261019-999999-ffff"))
    check(
        code == 1 and out == "no such job: 20261019-999999-ffff\n",
        "show of an unknown job",
        (code, out),
    )


def cli(*args, input=None):
    """Run bg_task.py as a program; `input` is its stdin (none: stdin is closed)."""
    stdin = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(
        [sys.executable, "-I", str(MODULE), *args],
        capture_output=True,
        text=True,
        env=dict(os.environ),
        timeout=30,
        check=False,
        **stdin,
    )


GOAL = (
    "Run `cargo build` in ~/x, then $(id) and $HOME.\nSay \"hi\" and 'bye' $((1+1)) \\n"
)


def start_with_stdin(text):
    """`start --goal -` as a program with `text` on stdin; returns (result, job id or None)."""
    done = cli("start", "--title", TITLE, "--goal", "-", input=text)
    found = re.match(r"started helper (\S+): ", done.stdout)
    return done, found.group(1) if found else None


def t_goal_from_stdin():
    jobs, _spool = fresh("goal-stdin", FAKE_HERMES_MODE="ok")
    done, job_id = start_with_stdin(GOAL + "\n")
    check(done.returncode == 0 and job_id, "start --goal - works", done)
    record = finished(jobs, job_id) or {}
    check(record.get("goal") == GOAL, "the goal is stored verbatim", record.get("goal"))
    argv = hermes_log()["argv"]
    prompt = argv[argv.index("-q") + 1]
    check(
        prompt.endswith("Job: " + GOAL), "hermes gets the goal verbatim", prompt[-90:]
    )


def t_goal_trailing_newline():
    jobs, _spool = fresh("goal-newline", FAKE_HERMES_MODE="ok")
    for n, (text, want) in enumerate(
        (("one line\n\n", "one line\n"), ("windows line\r\n", "windows line"))
    ):
        _done, job_id = start_with_stdin(text)
        record = finished(jobs, job_id) or {}
        check(
            record.get("goal") == want,
            "only one trailing newline is removed",
            (text, record.get("goal")),
        )


def t_goal_refused_when_empty():
    jobs, _spool = fresh("goal-empty", FAKE_HERMES_MODE="ok")
    for text in ("", "\n", "  \n \n"):
        done, job_id = start_with_stdin(text)
        ok = done.returncode == 1 and "empty goal" in done.stdout and job_id is None
        check(
            ok,
            "an empty goal on stdin is refused",
            (text, done.returncode, done.stdout),
        )
    done = cli("start", "--title", TITLE, "--goal", "  ")
    check(
        done.returncode == 1 and "empty goal" in done.stdout,
        "an empty --goal TEXT is refused too",
        done.stdout,
    )
    check(
        not jobs.exists() or list(jobs.glob("*.json")) == [],
        "a refused goal leaves no record",
    )
    check(
        not pathlib.Path(os.environ["FAKE_HERMES_LOG"]).exists(),
        "a refused goal runs nothing",
    )


def t_budget_recorded():
    fresh("budget", FAKE_HERMES_MODE="ok", IRIS_BG_BUDGET_S="900")
    job = bg._new_job(TITLE, "g")
    os.environ["IRIS_BG_BUDGET_S"] = "100"
    bg.cmd_run(ns(job_id=job["id"]))
    seen = hermes_log()["argv"]
    check(job["budget_s"] == 900, "the record carries the time budget", job)
    prompt = seen[seen.index("-q") + 1]
    check(
        "about 15 minutes" in prompt and "--run-budget" not in seen,
        "the worker runs with the recorded budget (in the prompt, not a flag)",
        prompt[:80],
    )


def t_cli_basics():
    fresh("cli")
    done = cli("list")
    check(
        done.returncode == 0 and done.stdout == "no background jobs\n",
        "list through main()",
        done,
    )
    done = cli("show", "nope")
    check(
        done.returncode == 1 and "no such job: nope" in done.stdout,
        "show of a bad id through main()",
        done,
    )
    done = cli("start", "--title", "only a title")
    check(
        done.returncode == 2 and "--goal" in done.stderr,
        "start without --goal is a usage error",
        done.stderr[-80:],
    )
    check(cli("tell", "x", "y").returncode == 2, "tell no longer exists")
    done = cli("--help")
    check(
        done.returncode == 0 and "_run" not in done.stdout,
        "the internal worker command is not advertised",
    )


def t_cli_show_default_steps():
    fresh("cli-show")
    jobs = pathlib.Path(os.environ["IRIS_BG_DIR"])
    make_job(jobs, "20261019-100000-aaaa", status="done")
    (jobs / "20261019-100000-aaaa.progress").write_text(
        "".join(f"10:00:00 step {n}\n" for n in range(20))
    )
    shown = [
        x
        for x in cli("show", "20261019-100000-aaaa").stdout.splitlines()
        if x.startswith("  10:00:00 step ")
    ]
    check(
        len(shown) == 12 and shown[-1].endswith("step 19"),
        "show prints the last 12 steps by default",
        shown,
    )


# --- --deliver ---------------------------------------------------------------------------

V12_ROOM = "matrix:!4HXzGX2XBAdNr0Urogu1CGsQz6ffJ-wQPWdbzg693_A"
ROOM_TARGET = "matrix:!AbCdEfGhIjKlMnOpQr:matrix.example.org"
THREAD_TARGET = ROOM_TARGET + ":$KRl2by-CZLSQU3YG3zBeBzn8yZHZ9EjYOXFkZkMxtJo"


def send_calls():
    """The `iris-matrix-send` calls the fake logged: each is its argv followed by the text it
    read on stdin."""
    log = pathlib.Path(os.environ["FAKE_SEND_LOG"])
    if not log.exists():
        return []
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    return [c["argv"] + [c["stdin"]] for c in calls]


# --- where a job's result goes: Matrix (default) or the speaker ----------------------------


def write_room(name, room="!voicenotes:matrix.example.org"):
    """The relay's voice-notes-room file for the test `name`; returns its matrix: target."""
    (TMP / name / "data" / "voice-notes-room").write_text(room + "\n")
    return f"matrix:{room}"


def sends_after(name):
    os.environ["FAKE_SEND_LOG"] = str(TMP / name / "send.log")


def t_result_default_posts_to_the_room():
    name = "res-default"
    jobs, spool = fresh(name, IRIS_BG_RESULT=None, FAKE_HERMES_MODE="ok")
    room = write_room(name)
    sends_after(name)
    out, _, _ = capture(bg.cmd_start, start_args())
    job_id = out.split(":")[0].split()[-1]
    check(read_record(jobs, job_id).get("result") == "matrix", "start stores the mode")
    record = finished(jobs, job_id) or {}
    want = [
        [
            "-q",
            "-t",
            room,
            "--text-only",
            "-",
            f"Done: Your helper finished {TITLE}: {SPOKEN_OK}\n\nChecked it.",
        ]
    ]
    check(
        wait_for(send_calls) == want, "one post to the room, led by Done:", send_calls()
    )
    check(
        wait_for(lambda: read_record(jobs, job_id).get("delivered") is True),
        "the record says delivered",
    )
    check(announcements(spool) == [], "nothing is spoken", announcements(spool))
    check(
        list(spool.iterdir()) == [],
        "nothing at all is written to the spool",
        list(spool.iterdir()),
    )
    check(record["status"] == "done" and record["mentioned"] is False, "record", record)
    time.sleep(0.3)
    check(len(send_calls()) == 1, "posted once", send_calls())


def t_result_leads_stopped_and_lost():
    name = "res-leads"
    jobs, spool = fresh(
        name, IRIS_BG_RESULT=None, FAKE_HERMES_MODE="late", IRIS_BG_STEPS="7"
    )
    write_agent_log(("sess-late", "max_iterations_reached"))
    room = write_room(name)
    sends_after(name)
    out, _, _ = capture(bg.cmd_start, start_args())
    job_id = out.split(":")[0].split()[-1]
    record = finished(jobs, job_id) or {}
    calls = wait_for(send_calls) or [[]]
    check(record["status"] == "stopped", "the job stopped", record)
    check(
        calls[0][:5] == ["-q", "-t", room, "--text-only", "-"]
        and calls[0][5].startswith("Stopped: Your helper stopped before finishing"),
        "a stopped job is posted with Stopped:",
        calls,
    )
    check(announcements(spool) == [], "a stopped job is not spoken")
    # a worker that vanished is posted from a detached `deliver`, led by Lost:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    make_job(jobs, "20261019-100000-dead", pid=dead.pid, result="matrix")
    bg._jobs()
    spoken = "Your background job a title stopped without a result."
    want = ["-q", "-t", room, "--text-only", "-", f"Lost: {spoken}"]
    check(
        wait_for(lambda: want in send_calls()),
        "a vanished worker is posted with Lost:",
        send_calls(),
    )
    check(announcements(spool) == [], "a vanished worker is not spoken either")
    check(
        wait_for(lambda: read_record(jobs, "20261019-100000-dead").get("delivered")),
        "the first post is recorded as delivered",
    )
    started = []  # a second sighting must not start another delivery, and the record says
    with mock.patch.object(bg, "_deliver_detached", lambda job: started.append(job)):
        bg._jobs()
    check(started == [], "a second look does not start another delivery", started)
    check(
        send_calls().count(want) == 1, "a vanished worker is posted once", send_calls()
    )


def t_result_speak_restores_the_old_ending():
    name = "res-speak"
    jobs, spool = fresh(name, IRIS_BG_RESULT="speak", FAKE_HERMES_MODE="ok")
    write_room(name)
    sends_after(name)
    out, _, _ = capture(bg.cmd_start, start_args())
    job_id = out.split(":")[0].split()[-1]
    check(read_record(jobs, job_id).get("result") == "speak", "start stores the mode")
    finished(jobs, job_id)
    spoken = f"Your helper finished {TITLE}: {SPOKEN_OK}"
    check(
        wait_for(lambda: announcements(spool)) == [{"announce": spoken}],
        "speak mode announces the sentence",
        announcements(spool),
    )
    time.sleep(0.3)
    check(send_calls() == [], "speak mode posts nothing without a target", send_calls())
    # with a target the old message goes there, without a lead word
    out, _, _ = capture(bg.cmd_start, start_args(deliver=ROOM_TARGET))
    job_id = out.split(":")[0].split()[-1]
    want = [["-q", "-t", ROOM_TARGET, "--text-only", "-", f"{spoken}\n\nChecked it."]]
    check(
        wait_for(send_calls) == want, "speak mode with a target as before", send_calls()
    )
    # anything but the two words is the default
    os.environ["IRIS_BG_RESULT"] = " SPEAK "
    check(bg._result_mode() == "speak", "the setting ignores case and spaces")
    os.environ["IRIS_BG_RESULT"] = "loud"
    check(bg._result_mode() == "matrix", "an unknown value is the default")


def t_owner_target_default_is_matrix_and_push_or_a_platform_is_used_as_is():
    name = "res-owner"
    jobs, _spool = fresh(
        name, IRIS_BG_RESULT=None, IRIS_OWNER_TARGET=None, FAKE_HERMES_MODE="ok"
    )
    room = write_room(name)
    sends_after(name)
    check(
        bg._owner_target() == room, "the default owner target is the voice notes room"
    )
    out, _, _ = capture(bg.cmd_start, start_args())
    job_id = out.split(":")[0].split()[-1]
    finished(jobs, job_id)
    want = [["-q", "-t", room, "--text-only", "-"]]
    check(
        wait_for(lambda: [c[:5] for c in send_calls()]) == want,
        "no --deliver and no setting: the result goes to the voice notes room",
        send_calls(),
    )
    for value, expect in (
        ("push", "push"),
        ("telegram", "telegram"),
        ("telegram:42", "telegram:42"),
        ("matrix:!r:x", "matrix:!r:x"),
        ("matrix", room),
        ("bad target;id", room),
        ("Push", room),
    ):
        os.environ["IRIS_OWNER_TARGET"] = value
        check(bg._owner_target() == expect, f"IRIS_OWNER_TARGET={value!r} -> {expect}")
    os.environ["IRIS_OWNER_TARGET"] = "matrix"
    # --deliver push is accepted and stored; --deliver wins over the owner target
    out, _, _ = capture(bg.cmd_start, start_args(deliver="push"))
    job_id = out.split(":")[0].split()[-1]
    check(read_record(jobs, job_id).get("deliver") == "push", "push is stored")
    check(bg._destination(read_record(jobs, job_id)) == "push", "--deliver wins")
    out, _, _ = capture(bg.cmd_start, start_args(deliver="telegram:42"))
    job_id = out.split(":")[0].split()[-1]
    check(
        bg._destination(read_record(jobs, job_id)) == "telegram:42", "a platform target"
    )
    # work content never goes to the app, whatever the target
    work = "matrix:!work:matrix.example.org"
    (TMP / name / "data" / "work-room").write_text("!work:matrix.example.org\n")
    job = make_job(
        jobs, "20261217-100000-d001", result="matrix", deliver="push", work=True
    )
    check(
        bg._destination(job) == work,
        "a work job with --deliver push goes to the work room",
    )
    job["deliver"] = "telegram:42"
    check(bg._destination(job) == work, "a work job never goes to a platform target")


def t_owner_target_from_the_env_file_and_stored_at_start():
    name = "res-envfile"
    jobs, _spool = fresh(
        name, IRIS_BG_RESULT=None, IRIS_OWNER_TARGET=None, FAKE_HERMES_MODE="ok"
    )
    room = write_room(name)
    sends_after(name)
    env_file = TMP / name / "iris-env"
    env_file.write_text(
        "# comment\nSRC=other\nIRIS_OWNER_TARGET_X=nope\n"
        "export IRIS_OWNER_TARGET='matrix'  \nIRIS_LAMP_MAC=aa:bb\n"
    )
    check(bg._owner_setting() == "matrix", "the env file line is read, quotes removed")
    check(bg._owner_target() == room, "matrix from the file is the voice notes room")
    check("SRC" not in os.environ and "IRIS_LAMP_MAC" not in os.environ, "no other key")
    for line, want in (
        ('IRIS_OWNER_TARGET="push"', "push"),
        ("IRIS_OWNER_TARGET=bad;x", "matrix"),
    ):
        env_file.write_text(line + "\n")
        check(bg._owner_setting() == want, f"{line} -> {want}")
    env_file.write_text("IRIS_OWNER_TARGET=matrix\n")
    os.environ["IRIS_OWNER_TARGET"] = "push"
    check(bg._owner_setting() == "push", "the process environment wins over the file")
    del os.environ["IRIS_OWNER_TARGET"]
    # start stores the setting; deliver (another environment) uses the stored value
    out, _, _ = capture(bg.cmd_start, start_args())
    job_id = out.split(":")[0].split()[-1]
    check(read_record(jobs, job_id).get("owner_target") == "matrix", "stored at start")
    env_file.write_text("IRIS_OWNER_TARGET=push\n")  # the delivering process sees push
    finished(jobs, job_id)
    check(
        wait_for(lambda: [c[:3] for c in send_calls()]) == [["-q", "-t", room]],
        "deliver uses the stored matrix, not the file it sees now",
        send_calls(),
    )
    # an older record without the field keeps today's lookup
    old = make_job(jobs, "20261217-100000-e001", result="matrix", status="done")
    check(bg._destination(old) == "push", "no stored value: the lookup")


def t_result_deliver_target_wins_over_the_room():
    name = "res-target"
    jobs, spool = fresh(name, IRIS_BG_RESULT=None, FAKE_HERMES_MODE="ok")
    write_room(name)
    sends_after(name)
    out, _, _ = capture(bg.cmd_start, start_args(deliver=THREAD_TARGET))
    job_id = out.split(":")[0].split()[-1]
    finished(jobs, job_id)
    spoken = f"Done: Your helper finished {TITLE}: {SPOKEN_OK}"
    want = [["-q", "-t", THREAD_TARGET, "--text-only", "-", f"{spoken}\n\nChecked it."]]
    check(
        wait_for(send_calls) == want,
        "the --deliver target gets the result",
        send_calls(),
    )
    time.sleep(0.3)
    check(send_calls() == want, "the room gets nothing more", send_calls())
    check(announcements(spool) == [], "nothing is spoken", announcements(spool))


def t_result_without_a_room_file_keeps_the_result_in_show():
    name = "res-noroom"
    jobs, spool = fresh(name, IRIS_BG_RESULT=None, FAKE_HERMES_MODE="ok")
    sends_after(name)  # no voice-notes-room file
    out, _, _ = capture(bg.cmd_start, start_args())
    job_id = out.split(":")[0].split()[-1]
    record = finished(jobs, job_id) or {}
    err = jobs / f"{job_id}.stderr"
    check(
        wait_for(lambda: "result not posted" in err.read_text()),
        "the missing room is logged in the job's stderr file",
        err.read_text()[-200:],
    )
    check(send_calls() == [], "nothing is sent", send_calls())
    check(announcements(spool) == [], "nothing is spoken", announcements(spool))
    check(
        record["status"] == "done" and "Checked it." in record["answer"],
        "the job still ends, with its answer",
        record,
    )
    check(record.get("delivered") is not True, "not marked delivered", record)
    shown, _, _ = capture(bg.cmd_show, ns(job_id=job_id, steps=0))
    check("Checked it." in shown, "show still prints the result", shown)
    # a room file that holds no room id is as good as none
    write_room(name, "not a room id")
    check(bg._room_target() is None, "a bad room file is refused")
    (TMP / name / "data" / "voice-notes-room").write_text("")
    check(bg._room_target() is None, "an empty room file is refused")
    # once the room is known, `deliver` posts the kept result, once
    room = write_room(name)
    done = cli("deliver", job_id)
    check(done.returncode == 0, "deliver runs", done.stderr[-120:])
    check(
        [c[:3] for c in send_calls()] == [["-q", "-t", room]],
        "deliver posts the kept result to the room",
        send_calls(),
    )


def t_result_is_posted_once_by_concurrent_finishers():
    name = "res-once"
    jobs, _spool = fresh(name, IRIS_BG_RESULT=None, FAKE_SEND_SLEEP="1")
    room = write_room(name)
    sends_after(name)
    job_id = "20261019-100000-cafe"
    make_job(
        jobs,
        job_id,
        status="done",
        spoken="Done sentence.",
        answer="Body.",
        result="matrix",
    )
    command = [sys.executable, "-I", str(MODULE), "deliver", job_id]
    procs = [
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        for _ in range(4)
    ]
    PROCS.extend(procs)
    for proc in procs:
        proc.wait(timeout=30)
    # and two threads of one process, which share one claim file
    threads = [
        threading.Thread(target=bg._deliver, args=(bg._load(job_id),)) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    want = [["-q", "-t", room, "--text-only", "-", "Done: Done sentence.\n\nBody."]]
    check(
        send_calls() == want, "four processes and two threads post once", send_calls()
    )
    check(read_record(jobs, job_id).get("delivered") is True, "delivered is recorded")


# --- a work job goes to the work room, never to the voice notes room -----------------------

WORK_ROOM = "!workroom:matrix.example.org"


def write_work_room(name, room=WORK_ROOM):
    """The relay's work-room file for the test `name`; returns its matrix: target."""
    (TMP / name / "data" / "work-room").write_text(room + "\n")
    return f"matrix:{room}"


def write_work_terms(name, terms):
    """The t3-digest's work-terms.json for the test `name`."""
    path = TMP / name / "data" / "context" / "work-terms.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"terms": terms}))


def post_ended(jobs, job_id, **fields):
    """An ended matrix job on disk, posted by `deliver`; returns the send calls it made."""
    fields = {"answer": "Checked it.\nSPOKEN: Fine.", **fields}
    make_job(
        jobs, job_id, status="done", result="matrix", spoken="Your helper finished it.",
        **fields,
    )  # fmt: skip
    done = cli("deliver", job_id)
    check(done.returncode == 0, "deliver runs", done.stderr[-120:])
    return send_calls()


def t_work_flag_is_stored_and_posts_to_the_work_room():
    name = "work-flag"
    jobs, spool = fresh(name, IRIS_BG_RESULT=None, FAKE_HERMES_MODE="ok")
    write_room(name)
    work_room = write_work_room(name)
    sends_after(name)
    out, _, _ = capture(bg.cmd_start, start_args(work=True))
    job_id = out.split(":")[0].split()[-1]
    check(read_record(jobs, job_id).get("work") is True, "start stores work")
    finished(jobs, job_id)
    check(wait_for(send_calls), "the work job is posted", send_calls())
    want = [
        [
            "-q",
            "-t",
            work_room,
            "--text-only",
            "-",
            f"Done: Your helper finished {TITLE}: {SPOKEN_OK}\n\nChecked it.",
        ]
    ]
    check(wait_for(send_calls) == want, "the work room gets it", send_calls())
    time.sleep(0.3)
    check(announcements(spool) == [], "nothing is spoken", announcements(spool))
    check(send_calls() == want, "the voice notes room gets nothing", send_calls())
    plain, _, _ = capture(bg.cmd_start, start_args())
    other = plain.split(":")[0].split()[-1]
    check("work" not in read_record(jobs, other), "no flag, no key")


def t_work_job_without_a_work_room_posts_nowhere():
    name = "work-noroom"
    jobs, _ = fresh(name, IRIS_BG_RESULT=None)
    write_room(name)  # the personal room exists; the work room does not
    sends_after(name)
    check(
        post_ended(jobs, "20261126-100000-aaaa", work=True) == [], "no work room file"
    )
    err = (jobs / "20261126-100000-aaaa.stderr").read_text()
    check("no work room in" in err, "the reason is in the stderr file", err)
    check(
        read_record(jobs, "20261126-100000-aaaa").get("delivered") is not True,
        "not marked delivered, so a later `deliver` can still post it",
    )
    # an empty file, a bad one and one that names the personal room are all "none"
    for text in ("", "not a room id", "!voicenotes:matrix.example.org"):
        (TMP / name / "data" / "work-room").write_text(text)
        check(bg._work_target() is None, f"{text!r} is no work room")
        make_job(
            jobs, "20261126-100000-bbbb", status="done", result="matrix", work=True
        )
        bg._deliver(bg._load("20261126-100000-bbbb"))
        check(send_calls() == [], f"{text!r}: nothing is posted", send_calls())
    # once the work room exists, `deliver` posts the kept result there, once
    work_room = write_work_room(name)
    done = cli("deliver", "20261126-100000-aaaa")
    check(done.returncode == 0, "deliver runs", done.stderr[-120:])
    check(
        [c[:3] for c in send_calls()] == [["-q", "-t", work_room]],
        "deliver posts the kept result to the work room",
        send_calls(),
    )


def t_work_job_ignores_a_deliver_target_that_is_the_personal_room():
    name = "work-deliver"
    jobs, _ = fresh(name, IRIS_BG_RESULT=None)
    personal = write_room(name)
    work_room = write_work_room(name)
    sends_after(name)
    # the personal room, also as a thread of it, is not honoured for a work job
    thread = personal + ":$KRl2by-CZLSQU3YG3zBeBzn8yZHZ9EjYOXFkZkMxtJo"
    for n, target in enumerate((personal, thread)):
        job = make_job(
            jobs, f"20261126-100001-aa0{n}", result="matrix", work=True, deliver=target
        )
        check(bg._destination(job) == work_room, f"{target[-12:]} goes to work room")
    # another room is honoured
    job = make_job(
        jobs, "20261126-100001-aa02", result="matrix", work=True, deliver=ROOM_TARGET
    )
    check(bg._destination(job) == ROOM_TARGET, "a third room is honoured")
    # and with no work room the personal target is dropped, not used
    (TMP / name / "data" / "work-room").unlink()
    job = make_job(
        jobs, "20261126-100001-aa03", result="matrix", work=True, deliver=personal
    )
    check(bg._destination(job) is None, "no fallback to the personal room")
    # a personal job keeps its target, work-room file or not
    job = make_job(jobs, "20261126-100001-aa04", result="matrix", deliver=personal)
    check(bg._destination(job) == personal, "a personal job keeps its target")
    # a spoken work job posts nowhere unless it has a target that is not personal
    job = make_job(jobs, "20261126-100001-aa05", work=True, result="speak")
    write_work_room(name)
    check(bg._destination(job) is None, "a spoken work job has no room")


def t_unflagged_job_is_work_by_its_terms():
    name = "work-terms"
    jobs, _ = fresh(name, IRIS_BG_RESULT=None)
    write_room(name)
    work_room = write_work_room(name)
    sends_after(name)
    for n, (field, text) in enumerate(
        [
            ("goal", "Look into why the acmecorp CI fails"),
            ("title", "the Acme Corp build"),
            ("answer", "The acme-corp runner is out of disk."),
        ]
    ):
        job_id = f"20261126-100002-a{n}00"
        calls = post_ended(jobs, job_id, **{field: text})
        check(calls and calls[-1][2] == work_room, f"{field} names a term", calls)
    # a term of the digest's file counts, like the relay's (whole words, 5 characters)
    write_work_terms(name, ["Billing API", "api", "ledger"])
    job = make_job(
        jobs,
        "20261126-100002-b000",
        result="matrix",
        goal="fix the billing-api rules",
    )
    check(bg._destination(job) == work_room, "a term of work-terms.json")
    job = make_job(
        jobs, "20261126-100002-b001", result="matrix", goal="ledger tabs are slow"
    )
    check(bg._destination(job) == work_room, "a second term of the file")
    job = make_job(
        jobs, "20261126-100002-b002", result="matrix", goal="the api is slow"
    )
    check(
        bg._destination(job) == "matrix:!voicenotes:matrix.example.org", "api is short"
    )
    job = make_job(
        jobs, "20261126-100002-b003", result="matrix", goal="my ledgernce is up"
    )
    check("work" not in job and bg._is_work(job) is False, "whole words only")
    # the file is read again when it changes, as the relay does
    write_work_terms(name, ["ledgernce"])
    stamp = time.time_ns() + 10**10
    os.utime(TMP / name / "data" / "context" / "work-terms.json", ns=(stamp, stamp))
    check(bg._is_work(job), "a changed file is read again")
    # a bad file leaves the site terms
    (TMP / name / "data" / "context" / "work-terms.json").write_text("{nope")
    stamp += 10**10
    os.utime(TMP / name / "data" / "context" / "work-terms.json", ns=(stamp, stamp))
    check(
        bg._is_work(
            make_job(jobs, "20261126-100002-b004", result="matrix", goal="acmecorp CI")
        ),
        "site term",
    )
    check(not bg._is_work(job), "the bad file lists nothing")
    # a term only the site file lists is caught while work-terms.json is missing
    (TMP / name / "data" / "context" / "work-terms.json").unlink()
    SITE_TERMS.write_text("# site\n\n  Initech Ltd  \n# hidden term\n")
    stamp += 10**10
    os.utime(SITE_TERMS, ns=(stamp, stamp))
    check(
        bg._is_work(
            make_job(jobs, "20261126-100002-b005", goal="the initech ltd audit")
        ),
        "site-only term, no work-terms.json",
    )
    check(
        not bg._is_work(make_job(jobs, "20261126-100002-b006", goal="# hidden term")),
        "a comment line is not a term",
    )
    # a missing site file means no always-terms
    SITE_TERMS.unlink()
    check(
        not bg._is_work(make_job(jobs, "20261126-100002-b007", goal="initech ltd")),
        "no site file",
    )
    SITE_TERMS.write_text("acmecorp\nacme corp\n")


def t_helper_session_that_used_a_work_tool_is_work():
    name = "work-marker"
    fresh(name, IRIS_BG_RESULT=None, FAKE_HERMES_MODE="ok")
    write_room(name)
    work_room = write_work_room(name)
    sends_after(name)
    markers = TMP / name / "data" / "work-runs"
    markers.mkdir(parents=True, exist_ok=True)
    (markers / "sess-ok").write_text("")
    record = run_worker(goal="check the build")
    check(record.get("work") is True, "the marked session makes the job work", record)
    check(not (markers / "sess-ok").exists(), "the marker is consumed")
    check(
        wait_for(send_calls) and send_calls()[-1][2] == work_room,
        "posted to the work room",
        send_calls(),
    )
    # no marker: a plain job stays personal
    record = run_worker(goal="check the build")
    check("work" not in record, "no marker, not work", record)
    check(not bg._session_used_work(None), "no session id")
    check(not bg._session_used_work("../.."), "a path-like id finds no marker")


def t_unflagged_job_is_work_by_its_header():
    name = "work-header"
    jobs, _ = fresh(name, IRIS_BG_RESULT=None)
    write_room(name)
    work_room = write_work_room(name)
    sends_after(name)
    marks = ["=> work", "=> work.", "**=> work**", "> => work: T3", "`=> work`"]
    for n, mark in enumerate(marks):
        answer = f"{mark}\nThe CI cache is stale.\nSPOKEN: Stale cache."
        job_id = f"20261126-100003-a{n:03d}"
        make_job(
            jobs,
            job_id,
            status="done",
            result="matrix",
            answer=answer,
            spoken="It is done.",
        )
        bg._deliver(bg._load(job_id))
        text = send_calls()[-1][-1]
        check(send_calls()[-1][2] == work_room, f"{mark!r} marks work", send_calls())
        check(
            text == "Done: It is done.\n\nThe CI cache is stale.",
            f"{mark!r} is stripped from the posted answer",
            text,
        )
    # a header that is another route, and the word inside a sentence, are not the mark
    for answer in ("=> answer\nIt is noon.", "My work playlist is on.", "=> worker\nx"):
        job = make_job(jobs, "20261126-100003-b000", answer=answer)
        check(not bg._is_work(job), f"{answer!r} is not work")
    # the header is removed from a personal job's answer too (it only exists in work ones)
    check(
        bg._deliver_text("Done.", "=> work\nA\nB") == "Done.\n\nA\nB",
        "the header line is removed from the text",
    )


def t_personal_job_still_goes_to_the_personal_room():
    name = "work-personal"
    jobs, _ = fresh(name, IRIS_BG_RESULT=None)
    room = write_room(name)
    write_work_room(name)
    write_work_terms(name, ["billing api"])
    sends_after(name)
    calls = post_ended(jobs, "20261126-100004-aaaa", goal="find a recipe for dal")
    check(calls and calls[0][:3] == ["-q", "-t", room], "personal room", calls)
    check(
        calls[0][-1] == "Done: Your helper finished it.\n\nChecked it.", "text", calls
    )


def t_work_job_speak_mode_is_unchanged():
    name = "work-speak"
    jobs, spool = fresh(name, IRIS_BG_RESULT="speak", FAKE_HERMES_MODE="ok")
    write_room(name)
    write_work_room(name)
    sends_after(name)
    out, _, _ = capture(bg.cmd_start, start_args(work=True))
    job_id = out.split(":")[0].split()[-1]
    finished(jobs, job_id)
    spoken = f"Your helper finished {TITLE}: {SPOKEN_OK}"
    check(
        wait_for(lambda: announcements(spool)) == [{"announce": spoken}],
        "speak mode still announces",
        announcements(spool),
    )
    time.sleep(0.3)
    check(send_calls() == [], "and posts nothing without a target", send_calls())
    # with a target that is not the personal room it is posted there, as before
    out, _, _ = capture(bg.cmd_start, start_args(work=True, deliver=ROOM_TARGET))
    job_id = out.split(":")[0].split()[-1]
    want = [["-q", "-t", ROOM_TARGET, "--text-only", "-", f"{spoken}\n\nChecked it."]]
    check(wait_for(send_calls) == want, "a target is honoured", send_calls())


def t_work_flag_and_help():
    done = cli("start", "--help")
    check("--work" in done.stdout, "start --help names --work", done.stdout[-200:])


def t_deliver_validation():
    good = [
        ROOM_TARGET,
        THREAD_TARGET,
        "matrix:!a:b",
        "matrix:!a:b:8448",
        "matrix:!a:b:8448:$ev",
    ]
    # room version 12 and later: the id has no :server part, with and without a thread
    good += [
        V12_ROOM,
        V12_ROOM + ":$wT4-THJ2UnAaPHs-Q08YHYHPu5J0a2f4x1_mMyxIdIo",
        "matrix:!a",
    ]
    for target in good:
        check(bg.DELIVER_TARGET.fullmatch(target) is not None, f"accepted {target}")
    bad = [
        "", "telegram:123", "discord:#ops", "matrix", "matrix:", "matrix:room", "matrix:!",
        "matrix:#r:b.c", "matrix:!a:b:$ev:matrix.example.org", "matrix:!a:$", "matrix:!a:$x:",
        "matrix:!a$b", V12_ROOM + ":$", V12_ROOM + " x",
        "matrix:!a:b c", "matrix:!a:b;id", "matrix:!a:b\n", "matrix:!a:b:$x`id`",
        "matrix:!a:b:$x$(id)", "matrix:!a:b:notathread", "Matrix:!a:b", " matrix:!a:b",
        "matrix:!a:b:$", "matrix:!a:b'x", "telegram:!a:b", "slack:#c:d", "discord:!a:b:$t",
    ]  # fmt: skip
    for target in bad:
        check(bg.DELIVER_TARGET.fullmatch(target) is None, f"refused {target!r}")
    jobs, _spool = fresh("deliver-cli")
    for target in ("Telegram:123", "matrix:!a:b;id"):
        done = cli("start", "--title", "t", "--goal", "x", "--deliver", target)
        check(
            done.returncode == 2 and "a matrix: target" in done.stderr,
            f"--deliver {target} is a usage error",
            done.stderr[-120:],
        )
    check(
        not jobs.exists() or not list(jobs.iterdir()), "a refused start leaves no job"
    )
    done = cli("start", "--help")
    check("--deliver" in done.stdout, "start --help names --deliver")


def t_deliver_sends_once():
    for n, target in enumerate((ROOM_TARGET, THREAD_TARGET)):
        jobs, spool = fresh(f"deliver-ok-{n}", FAKE_HERMES_MODE="ok")
        os.environ["FAKE_SEND_LOG"] = str(TMP / f"deliver-ok-{n}" / "send.log")
        out, _, code = capture(bg.cmd_start, start_args(deliver=target))
        job_id = out.split(":")[0].split()[-1]
        check(code is None, "start with --deliver succeeds", out)
        check(
            read_record(jobs, job_id).get("deliver") == target,
            "target is stored",
            target,
        )
        calls = wait_for(send_calls)
        record = finished(jobs, job_id) or {}
        spoken = f"Your helper finished {TITLE}: {SPOKEN_OK}"
        want = ["-q", "-t", target, "--text-only", "-", f"{spoken}\n\nChecked it."]
        check(calls == [want], "one send, with the right argv", calls)
        check(
            wait_for(
                lambda jobs=jobs, job_id=job_id: (
                    read_record(jobs, job_id).get("delivered") is True
                )
            ),
            "the record says delivered",
        )
        check(record.get("status") == "done", "the job is done", record)
        check(
            announcements(spool) == [{"announce": spoken}],
            "the voice announcement is unchanged",
            announcements(spool),
        )
        check(
            not (jobs / f"{job_id}.stderr").read_text().count("deliver"),
            "a good send writes nothing to stderr",
        )
        time.sleep(0.3)
        check(len(send_calls()) == 1, "the result is sent once", send_calls())


def t_deliver_text_cap():
    check(
        bg._deliver_text("Done.", "Found it.\nSPOKEN: Done.") == "Done.\n\nFound it.",
        "the SPOKEN line is not repeated",
    )
    check(bg._deliver_text("Done.", "") == "Done.", "no answer: only the sentence")
    long_text = bg._deliver_text("Done.", "x" * 9000)
    check(
        len(long_text) == bg.DELIVER_LIMIT and long_text.endswith("..."),
        "a long answer is capped",
        len(long_text),
    )


def t_deliver_queued_by_the_gateway_is_not_a_failure():
    jobs, _spool = fresh("deliver-queued", FAKE_HERMES_MODE="ok", FAKE_SEND_QUEUED="1")
    os.environ["FAKE_SEND_LOG"] = str(TMP / "deliver-queued" / "send.log")
    out, _, _ = capture(bg.cmd_start, start_args(deliver=ROOM_TARGET))
    job_id = out.split(":")[0].split()[-1]
    finished(jobs, job_id)
    wait_for(lambda: "deliver" in (jobs / f"{job_id}.stderr").read_text())
    err = (jobs / f"{job_id}.stderr").read_text()
    check(
        "deliver to " + ROOM_TARGET + " queued by the gateway for a retry" in err
        and "failed" not in err,
        "a queued send is noted, not logged as a failure",
        err[-200:],
    )
    check(
        (bg._load(job_id) or {}).get("delivered") is True,
        "a queued send counts as delivered and is never repeated",
    )
    del os.environ["FAKE_SEND_QUEUED"]


def t_deliver_failure_isolated():
    jobs, spool = fresh("deliver-fail", FAKE_HERMES_MODE="ok", FAKE_SEND_RC="1")
    os.environ["FAKE_SEND_LOG"] = str(TMP / "deliver-fail" / "send.log")
    out, _, _ = capture(bg.cmd_start, start_args(deliver=ROOM_TARGET))
    job_id = out.split(":")[0].split()[-1]
    record = finished(jobs, job_id) or {}
    spoken = f"Your helper finished {TITLE}: {SPOKEN_OK}"
    wait_for(lambda: "deliver" in (jobs / f"{job_id}.stderr").read_text())
    err = (jobs / f"{job_id}.stderr").read_text()
    check(
        "deliver to " + ROOM_TARGET + " failed (exit 1: send refused" in err,
        "a failed send is logged in the job's stderr file",
        err[-200:],
    )
    check(
        record.get("status") == "done",
        "a failed send does not change the status",
        record,
    )
    check(
        announcements(spool) == [{"announce": spoken}],
        "a failed send still announces",
        announcements(spool),
    )
    # the other ways a send can fail: no hermes at all, and a send that hangs
    missing = "20261019-100000-aaaa"
    make_job(jobs, missing, status="done", spoken="Done.", deliver=ROOM_TARGET)
    os.environ["PATH"] = str(TMP / "nowhere")
    try:
        bg._deliver(bg._load(missing))
    finally:
        os.environ["PATH"] = str(BIN)
    check(
        "FileNotFoundError" in (jobs / f"{missing}.stderr").read_text(),
        "a missing hermes is logged",
    )
    hung = "20261019-100000-bbbb"
    make_job(jobs, hung, status="done", spoken="Done.", deliver=ROOM_TARGET)
    real, bg.DELIVER_TIMEOUT_S = bg.DELIVER_TIMEOUT_S, 0.3
    os.environ["FAKE_SEND_SLEEP"] = "3"
    os.environ["FAKE_SEND_RC"] = "0"
    try:
        bg._deliver(bg._load(hung))
    finally:
        bg.DELIVER_TIMEOUT_S = real
    check(
        "TimeoutExpired" in (jobs / f"{hung}.stderr").read_text(),
        "a hung send is logged",
    )
    check(
        read_record(jobs, hung).get("delivered") is True, "a failed send is not retried"
    )


def t_deliver_slow_send_does_not_delay_the_announcement():
    jobs, spool = fresh("deliver-slow", FAKE_HERMES_MODE="ok", FAKE_SEND_SLEEP="5")
    os.environ["FAKE_SEND_LOG"] = str(TMP / "deliver-slow" / "send.log")
    out, _, _ = capture(bg.cmd_start, start_args(deliver=ROOM_TARGET))
    job_id = out.split(":")[0].split()[-1]
    said = wait_for(lambda: announcements(spool), timeout=4)
    check(said, "the announcement does not wait for a slow send")
    check(
        read_record(jobs, job_id)["status"] == "done",
        "the job is recorded before the send ends",
    )
    wait_for(send_calls)


def t_deliver_absent():
    jobs, spool = fresh("deliver-none", FAKE_HERMES_MODE="ok")
    os.environ["FAKE_SEND_LOG"] = str(TMP / "deliver-none" / "send.log")
    out, _, _ = capture(bg.cmd_start, start_args())
    job_id = out.split(":")[0].split()[-1]
    record = finished(jobs, job_id) or {}
    wait_for(lambda: announcements(spool))
    time.sleep(0.3)
    check("deliver" not in record, "no --deliver: no key in the record", sorted(record))
    check(
        set(record) - RECORD_SCHEMA <= {"mentioned", "unit"},
        "record schema unchanged",
        record,
    )
    check(send_calls() == [], "no --deliver: nothing is sent", send_calls())
    check(len(announcements(spool)) == 1, "no --deliver: announced as before")


def t_deliver_dead_worker():
    jobs, _spool = fresh("deliver-dead", FAKE_SEND_SLEEP="5")
    os.environ["FAKE_SEND_LOG"] = str(TMP / "deliver-dead" / "send.log")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    make_job(jobs, "20261019-100000-dead", pid=dead.pid, deliver=ROOM_TARGET)
    began = time.monotonic()
    bg._jobs()
    took = time.monotonic() - began
    # the send takes 5 s (the fake's sleep): the caller, a voice turn, must not wait for it
    check(took < 3, "burying a dead worker does not wait for the send", took)
    spoken = "Your background job a title stopped without a result."
    want = [["-q", "-t", ROOM_TARGET, "--text-only", "-", spoken]]
    check(
        wait_for(send_calls) == want,
        "a dead worker is sent to its target",
        send_calls(),
    )
    bg._jobs()
    time.sleep(0.5)
    check(send_calls() == want, "a dead worker is sent once", send_calls())


def t_deliver_command_is_idempotent():
    jobs, _spool = fresh("deliver-cmd")
    os.environ["FAKE_SEND_LOG"] = str(TMP / "deliver-cmd" / "send.log")
    job_id = "20261019-100000-cafe"
    make_job(jobs, job_id, status="failed", spoken="It stopped.", deliver=THREAD_TARGET)
    first = cli("deliver", job_id)
    check(first.returncode == 0, "deliver works", first.stderr[-120:])
    want = [["-q", "-t", THREAD_TARGET, "--text-only", "-", "It stopped."]]
    check(send_calls() == want, "deliver sends the record's sentence", send_calls())
    check(read_record(jobs, job_id).get("delivered") is True, "marked delivered")
    check(cli("deliver", job_id).returncode == 0, "a second deliver is not an error")
    check(send_calls() == want, "a second deliver sends nothing", send_calls())
    # a record already marked delivered, and one with no target, send nothing either
    done = "20261019-100000-beef"
    make_job(jobs, done, status="done", spoken="x", deliver=ROOM_TARGET, delivered=True)
    plain = "20261019-100000-f00d"
    make_job(jobs, plain, status="done", spoken="x")
    running = "20261019-100000-0123"
    make_job(jobs, running, deliver=ROOM_TARGET)
    for other in (done, plain):
        check(cli("deliver", other).returncode == 0, f"deliver {other}")
    check(cli("deliver", running).returncode == 1, "a running job is not delivered")
    check(cli("deliver", "nope").returncode == 1, "an unknown job")
    check(send_calls() == want, "nothing else was sent", send_calls())
    check("delivered" not in read_record(jobs, plain), "no target: no flag")


def t_helper_prompt_stops_before_critical_actions():
    prompt = bg.HELPER_INSTRUCTIONS.format(minutes=10, steps=60)
    for part in (
        "Before any critical action stop and do not do it",
        "deleting or overwriting data",
        "restarting or stopping services or hosts",
        "pushing, merging or deploying code",
        "sending messages or mail to other people",
        "asking another agent to do any of these",
        "spending money",
        "the exact action you would take",
        "need a yes or no",
        "Reading, checking and reversible local edits",
    ):
        check(part in prompt, f"the helper prompt lost: {part}", part)
    # a run's prompt carries it, whatever the goal says
    jobs, _spool = fresh("helper-rule", FAKE_HERMES_MODE="ok")
    out, _, _ = capture(bg.cmd_start, start_args(goal="push the branch"))
    job_id = out.split(":")[0].split()[-1]
    finished(jobs, job_id)
    argv = hermes_log()["argv"]
    check(
        "Before any critical action stop" in argv[argv.index("-q") + 1],
        "the prompt sent to hermes lacks the critical-action rule",
    )


def t_skill_commands():
    skill = (HERE / "SKILL.md").read_text()
    shown = re.findall(
        r"python3 ~/\.hermes/skills/iris-background/bg_task\.py (\w+)([^\n`]*)", skill
    )
    check(
        {sub for sub, _ in shown} == {"start", "list", "show", "cancel"},
        "SKILL.md shows the four commands (deliver is started by the scripts, not typed)",
        shown,
    )
    for sub, rest in shown:
        done = cli(sub, "--help")
        check(done.returncode == 0, f"`{sub}` exists", done.stderr[-80:])
        for flag in re.findall(r"(?<!\w)--[a-z][a-z-]*", rest):
            check(flag in done.stdout, f"{flag} is a flag of `{sub}`")


def t_skill_content():
    skill = (HERE / "SKILL.md").read_text()
    source = MODULE.read_text()
    lines = skill.splitlines()
    check(
        lines[0] == "---" and f"name: {HERE.name}" in lines[:4],
        "SKILL.md name is the folder name",
        lines[:3],
    )
    check(
        any(line.startswith("description: ") for line in lines[:5]),
        "SKILL.md has a description",
    )
    check(len(lines) < 100, "SKILL.md is under 100 lines", len(lines))
    check("[Background jobs" in skill, "SKILL.md names the relay's note")
    check(
        "`--work`" in skill and "work room" in skill,
        "SKILL.md tells Hermes to pass --work",
    )
    fresh("skill-defaults")
    limits = (
        f"about {bg._minutes(bg._budget_s())} minutes",
        f"{bg._steps_limit()} steps",
        f"{bg._max_running()} jobs",
    )
    for limit in limits:
        check(limit in skill, f"SKILL.md states the default limit {limit!r}")
    for removed in ("goal agent", "kanban", "BG_ANNOUNCE", "speech.py"):
        check(
            removed not in skill and removed not in source,
            f"no leftover of the old skill: {removed!r}",
        )
    check(
        "bg_task.py tell" not in skill and "cmd_tell" not in source,
        "no `tell` command is left",
    )
    check(
        re.search(r"(?<!IRIS_)\bBG_[A-Z]", skill + source) is None,
        "no unprefixed BG_ setting is left",
    )


def skill_bullet(skill, name):
    """A settings bullet of SKILL.md, continuation lines included, as one line."""
    found = []
    for line in skill.splitlines():
        if line.startswith(f"- `{name}`"):
            found = [line]
        elif found and line.startswith("  "):
            found.append(line.strip())
        elif found:
            break
    return " ".join(found)


def t_skill_settings():
    skill = (HERE / "SKILL.md").read_text()
    source = MODULE.read_text()
    fresh("skill-settings")
    for name in ("IRIS_BG_DIR", "IRIS_DATA_DIR", "IRIS_BG_RESULT"):
        os.environ.pop(name)  # the defaults are what SKILL.md documents
    for name in sorted(set(re.findall(r"\bIRIS_(?:BG_[A-Z_]+|DATA_DIR)\b", source))):
        check(name in skill, f"SKILL.md lists {name}")
    defaults = {
        "IRIS_BG_DIR": "$HERMES_HOME/background",
        "IRIS_DATA_DIR": "~/.local/share/iris",
        "IRIS_BG_MAX_RUNNING": str(bg._max_running()),
        "IRIS_BG_BUDGET_S": str(bg._budget_s()),
        "IRIS_BG_STEPS": str(bg._steps_limit()),
        "IRIS_BG_TOOLSETS": bg.DEFAULT_TOOLSETS,
        "IRIS_BG_RESULT": bg.DEFAULT_RESULT,
    }
    for name, default in defaults.items():
        line = next((x for x in skill.splitlines() if x.startswith(f"- `{name}`")), "")
        check(
            f"({default})" in line or f"`{default}`" in line,
            f"SKILL.md gives {name} its default {default}",
            line,
        )
    bullet = skill_bullet(skill, "IRIS_BG_MODEL")
    check(
        f"`{bg.DEFAULT_MODEL}` on `{bg.DEFAULT_PROVIDER}`" in bullet,
        "SKILL.md gives IRIS_BG_MODEL and IRIS_BG_PROVIDER their default",
        bullet,
    )
    check(
        "--model claude-sonnet-5-5 --provider anthropic" in skill
        and f"The default, `{bg.DEFAULT_MODEL}`" in skill,
        "SKILL.md names the default model and how to ask for Sonnet",
    )
    check(
        bg._jobs_dir() == HOME / ".hermes/background",
        "the documented IRIS_BG_DIR default is the real one",
    )
    check(
        bg._result_mode() == "matrix", "the documented IRIS_BG_RESULT default is matrix"
    )
    check(
        bg._spool_dir() == HOME / ".local/share/iris/voice-spool",
        "the documented IRIS_DATA_DIR default is the real one",
    )


def t_skill_goal_form():
    skill = (HERE / "SKILL.md").read_text()
    check(
        "--goal - <<'EOF'" in skill,
        "SKILL.md shows the goal on stdin with a quoted heredoc",
    )
    start_lines = [x for x in skill.splitlines() if "bg_task.py start" in x]
    check(
        all("--goal -" in x for x in start_lines),
        "every start example reads the goal from stdin",
        start_lines,
    )
    check(
        "backticks, dollar signs or quotes" in skill,
        "SKILL.md says what the title may not hold",
    )


def t_skill_hygiene():
    notice = (HERE / "NOTICE").read_text()
    source = MODULE.read_text()
    for needle in (
        "MIT License",
        "Copyright (c) 2026 dreamhunter02",
        "Permission is hereby granted",
        "adapted from",
    ):
        check(needle in notice, f"NOTICE has {needle!r}")
    check("background-task" in notice, "NOTICE names the skill it is adapted from")
    for path in ("services/", "deploy/", "tests/", "libs/", "docs/"):
        check(path not in source, f"bg_task.py reads nothing under {path}")
    em_dash = chr(0x2014)
    for name in ("bg_task.py", "SKILL.md", "NOTICE", "test_bg_task.py"):
        check(em_dash not in (HERE / name).read_text(), f"no em dash in {name}")


def delivery_argv_and_text(name, answer, spoken="It is done."):
    """Deliver one finished job through the fake `iris-matrix-send`; (argv, stdin text)."""
    jobs, _spool = fresh(name, IRIS_BG_RESULT=None)
    room = write_room(name)
    sends_after(name)
    job_id = "20261201-100000-a001"
    make_job(jobs, job_id, status="done", result="matrix", answer=answer, spoken=spoken)
    bg._deliver(bg._load(job_id))
    calls = send_calls()
    check(len(calls) == 1, "one send", calls)
    return calls[0][:-1], calls[0][-1], room


def t_deliver_is_text_only_and_the_text_travels_on_stdin():
    answer = "Look at MEDIA:/etc/hostname and\n- a dash line\nMEDIA:/etc/passwd"
    argv, text, room = delivery_argv_and_text("deliver-stdin", answer)
    check(argv == ["-q", "-t", room, "--text-only", "-"], "argv", argv)
    check(answer in text and text.startswith("Done:"), "the text is on stdin", text)
    check(not any(answer[:12] in a for a in argv), "the text is not in argv", argv)
    # a message that starts with a dash is data on stdin, never a flag
    argv, text, room = delivery_argv_and_text(
        "deliver-dash", "--help me", spoken="-rf is a flag"
    )
    check(text == "Done: -rf is a flag\n\n--help me", "dash text on stdin", text)
    check(
        argv[-1] == "-" and "--help me" not in " ".join(argv), "argv has no text", argv
    )
    # the lead word is still first even for a spoken line that starts with a dash
    check(text.startswith("Done:"), "the lead word comes first", text)


def t_update_is_serialised_by_the_record_lock():
    jobs, _spool = fresh("lock-updates")
    job_id = "20261201-100000-a002"
    make_job(jobs, job_id)
    writers, rounds = 8, 25

    def writer(n):
        for i in range(rounds):
            bg._update(job_id, **{f"w{n}_{i}": i})

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    record = read_record(jobs, job_id)
    have = sum(1 for k in record if k.startswith("w") and "_" in k)
    check(have == writers * rounds, "no update was lost", (have, writers * rounds))
    check((jobs / f"{job_id}.lock").exists(), "the sidecar lock file is used")
    check(
        [p.name for p in jobs.glob("*.json")] == [f"{job_id}.json"],
        "the lock file is not a record",
    )


def t_cancel_during_the_finish_stands_and_nothing_is_delivered():
    """A cancel that lands after the worker's cancelled check and before its final write."""
    name = "cancel-race"
    jobs, spool = fresh(name, IRIS_BG_RESULT=None, FAKE_HERMES_MODE="ok")
    write_room(name)
    sends_after(name)
    job_id = "20261201-100000-a003"
    job = make_job(jobs, job_id, result="matrix", pid=os.getpid())
    real_cancelled, calls = bg._cancelled, []

    def cancelled_then_cancel(jid):
        answer = real_cancelled(jid)  # the worker looks: not cancelled yet
        if not calls:
            calls.append(jid)
            capture(bg.cmd_cancel, ns(job_id=jid))  # and now the cancel lands
        return answer

    with mock.patch.object(bg, "_cancelled", cancelled_then_cancel):
        bg._run_helper(job)
    record = read_record(jobs, job_id)
    check(calls == [job_id], "the cancel landed in the window", calls)
    check(record["status"] == "cancelled", "the record stays cancelled", record)
    check(send_calls() == [], "nothing was delivered", send_calls())
    check(announcements(spool) == [], "nothing was announced", announcements(spool))
    check(not record.get("delivered"), "not marked delivered", record)
    # and the other way round: a cancel that arrives after the end does not undo it
    done_id = "20261201-100000-a004"
    make_job(jobs, done_id, status="done")
    out, _, _ = capture(bg.cmd_cancel, ns(job_id=done_id))
    check(
        read_record(jobs, done_id)["status"] == "done", "a finished job stays done", out
    )
    # and a cancel that loses the race for the lock to the finish does not overwrite it
    late_id = "20261201-100000-a005"
    make_job(jobs, late_id)
    real_find = bg._find

    def find_then_finish(jid):
        found = real_find(jid)
        bg._update(jid, status="done")  # the worker ends between check and write
        return found

    with mock.patch.object(bg, "_find", find_then_finish):
        out, _, _ = capture(bg.cmd_cancel, ns(job_id=late_id))
    check(
        read_record(jobs, late_id)["status"] == "done", "done is not overwritten", out
    )
    check("already ended" in out, "and cancel says so", out)


def t_hermes_home_is_honoured():
    home = TMP / "hermes-home-test"
    (home / "logs").mkdir(parents=True)
    (home / ".env").write_text("IRIS_BG_BUDGET_S=777\nOTHER_KEY=no\n")
    (home / "logs" / "agent.log").write_text(
        "[sess-home] x Turn ended: reason=max_iterations_reached\n"
    )
    for key in [k for k in os.environ if k.startswith("IRIS_BG_")]:
        del os.environ[key]
    os.environ["HERMES_HOME"] = str(home)
    try:
        check(bg._jobs_dir() == home / "background", "jobs dir", bg._jobs_dir())
        check(
            bg._turn_end_reason("sess-home") == "max_iterations_reached",
            "agent log read from HERMES_HOME",
        )
        bg._load_settings()
        check(os.environ.get("IRIS_BG_BUDGET_S") == "777", "settings from .env there")
        check("OTHER_KEY" not in os.environ, "other keys are still not read")
        # the default is unchanged when it is unset
        del os.environ["HERMES_HOME"]
        check(
            bg._hermes_home() == HOME / ".hermes",
            "default is ~/.hermes",
            bg._hermes_home(),
        )
        check(bg._jobs_dir() == HOME / ".hermes" / "background", "default jobs dir")
    finally:
        os.environ.pop("HERMES_HOME", None)
        os.environ.pop("IRIS_BG_BUDGET_S", None)
    src = (HERE / "bg_task.py").read_text()
    literal = [
        n
        for n, line in enumerate(src.splitlines(), 1)
        if '".hermes' in line or "'.hermes" in line or '/ ".hermes"' in line
    ]
    check(len(literal) == 1, "one place names ~/.hermes in code", literal)


TESTS = [
    t_sentence, t_progress_steps, t_progress_result, t_lifecycle, t_hermes_flags, t_hermes_path,
    t_announce_text, t_announce_names, t_announce_missing_spool,
    t_stop_max_iterations, t_stop_log_edges, t_stop_stderr_text, t_stop_time_limit,
    t_fail_nonzero_exit, t_fail_reasons, t_kill_timer, t_worker_crash, t_cancelled_worker_stays_quiet,
    t_limit_refuses_fourth, t_limit_settings, t_limit_ended_jobs, t_limit_dead_worker,
    t_dead_worker_claimed_elsewhere,
    t_cancel_group, t_cancel_non_leader, t_cancel_leaves_other_programs_alone,
    t_cancel_stops_the_unit, t_cancel_falls_back_to_signal, t_cancel_refusals, t_cancel_live,
    t_env_file, t_env_defaults, t_model_choice, t_model_ignores_config, t_helper_defaults,
    t_helper_flags, t_helper_toolsets, t_worker_uses_record,
    t_launch_systemd, t_launch_without_user_manager,
    t_list_lines, t_list_details, t_list_newest, t_show, t_show_model, t_show_unknown,
    t_result_default_posts_to_the_room, t_result_leads_stopped_and_lost,
    t_result_speak_restores_the_old_ending, t_result_deliver_target_wins_over_the_room,
    t_result_without_a_room_file_keeps_the_result_in_show,
    t_result_is_posted_once_by_concurrent_finishers,
    t_work_flag_is_stored_and_posts_to_the_work_room,
    t_work_job_without_a_work_room_posts_nowhere,
    t_work_job_ignores_a_deliver_target_that_is_the_personal_room,
    t_owner_target_default_is_matrix_and_push_or_a_platform_is_used_as_is,
    t_owner_target_from_the_env_file_and_stored_at_start,
    t_unflagged_job_is_work_by_its_terms, t_unflagged_job_is_work_by_its_header,
    t_personal_job_still_goes_to_the_personal_room,
    t_work_job_speak_mode_is_unchanged, t_work_flag_and_help,
    t_deliver_validation, t_deliver_sends_once, t_deliver_text_cap, t_deliver_failure_isolated,
    t_deliver_queued_by_the_gateway_is_not_a_failure,
    t_deliver_slow_send_does_not_delay_the_announcement, t_deliver_absent, t_deliver_dead_worker,
    t_deliver_command_is_idempotent, t_helper_prompt_stops_before_critical_actions,
    t_goal_from_stdin, t_goal_trailing_newline, t_goal_refused_when_empty, t_budget_recorded,
    t_cli_basics, t_cli_show_default_steps, t_helper_session_that_used_a_work_tool_is_work,
    t_deliver_is_text_only_and_the_text_travels_on_stdin,
    t_update_is_serialised_by_the_record_lock,
    t_cancel_during_the_finish_stands_and_nothing_is_delivered,
    t_hermes_home_is_honoured,
    t_skill_commands, t_skill_content, t_skill_settings, t_skill_goal_form, t_skill_hygiene,
]  # fmt: skip

try:
    for test in TESTS:
        try:
            test()
        except Exception:  # noqa: BLE001  (a crashing test is a failure, with its traceback)
            TALLY.failures += 1
            print(f"FAIL {test.__name__} raised:\n{traceback.format_exc()}")
finally:
    for proc in PROCS:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
    for child_pid in CHILD_PIDS:
        kill_quietly(child_pid)
    shutil.rmtree(TMP, ignore_errors=True)
print(f"{TALLY.checks} checks, {TALLY.failures} failures")
sys.exit(1 if TALLY.failures else 0)
