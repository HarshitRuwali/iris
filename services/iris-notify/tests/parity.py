"""Run the Python and the Rust iris-notify on the same fixtures and compare what they do.

    python3 parity.py <path to the Rust iris-notify>

Each scenario runs twice, once per program, in a sandbox HOME of its own. Every program it
would run (iris-mail, iris-matrix-send, journalctl, wpctl) is a stub that records its
arguments and input, and PATH holds nothing else, so nothing is sent, spoken or read from
the machine. The output of every step, the exit codes, the state file, the announce files,
the file modes and the calls of the stubs must be the same (times of day aside). Exit 0
when they all match.
"""

import datetime
import fcntl
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

SERVICE = pathlib.Path(__file__).resolve().parent.parent
PYTHON = [sys.executable, "-B", "-E", "-s", str(SERVICE / "iris_notify.py")]
RELAY = SERVICE.parent / "iris-voice-relay"
ZONE = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
NOW = time.time()
LOCAL = datetime.datetime.fromtimestamp(NOW, ZONE)
FLOAT = re.compile(r"\b\d{10}(\.\d+)?\b")
# An event start that `at` made: it differs by when each program ran.
START = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+05:30")
STAMP = re.compile(r"^\d\d:\d\d:\d\d ", re.MULTILINE)

STUB = """#!{python}
import json, os, pathlib, sys
box = pathlib.Path(os.environ["HOME"])
name = pathlib.Path(sys.argv[0]).name
data = "" if sys.stdin is None or name != "iris-matrix-send" else sys.stdin.read()
args = sys.argv[1:]
with open(box / "calls", "a") as calls:
    calls.write(json.dumps([name, args, data]) + "\\n")
spec = box / "stubs" / (name + (("." + args[2]) if name == "journalctl" else "") + ".json")
code, out, err = json.loads(spec.read_text()) if spec.exists() else (0, "", "")
if (box / "stubs" / (name + ".held")).exists():
    # A child left behind that keeps the output open.
    import subprocess
    subprocess.Popen(["/bin/sleep", "12"])
sys.stdout.write(out)
sys.stderr.write(err)
sys.exit(code)
"""


def at(minutes=0, days=0):
    # From the clock of this moment, not of the harness's start: each program must see the
    # same "starts in N minutes", however long the one before it took.
    now = datetime.datetime.now(ZONE)
    return (now + datetime.timedelta(minutes=minutes, days=days)).isoformat(
        timespec="seconds"
    )


def hhmm(minutes=0):
    return (LOCAL + datetime.timedelta(minutes=minutes)).strftime("%H:%M")


class Box:
    def __init__(self, program):
        self.program = program
        self.home = pathlib.Path(tempfile.mkdtemp(prefix="iris-parity-"))
        self.data = self.home / ".local/share/iris"
        self.bin = self.home / ".local/bin"
        for folder in (self.data / "context", self.bin, self.home / "stubs",
                       self.home / ".config/iris"):  # fmt: skip
            folder.mkdir(parents=True)
        for name in ("iris-mail", "iris-matrix-send", "journalctl", "wpctl"):
            (self.bin / name).write_text(STUB.format(python=sys.executable))
            (self.bin / name).chmod(0o755)
        self.log = []
        # Quiet hours well away from now, and no summary due, unless a scenario says.
        self.env = {
            "IRIS_NOTIFY_QUIET_FROM": hhmm(120),
            "IRIS_NOTIFY_QUIET_TO": hhmm(180),
            "IRIS_NOTIFY_WRAP_AT": hhmm(240),
            "IRIS_NOTIFY_WEEKLY_AT": f"{LOCAL + datetime.timedelta(days=3):%a} 03:00",
        }
        self.stub("iris-mail", 1, "", "iris-mail: error: not authorised yet")
        self.stub("wpctl", 0, "Volume: 0.60\n")

    def stub(self, name, code, out="", err=""):
        (self.home / "stubs" / f"{name}.json").write_text(json.dumps([code, out, err]))

    def write(self, name, value):
        path = self.data / name
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def presence(self, state, voice=None):
        now = time.time()
        raw = {"state": state, "checked": now}
        if voice is not None:
            raw["last_voice"] = now - voice
        self.write("presence.json", raw)

    def run(self, *args, **env):
        base = {
            "HOME": str(self.home),
            "PATH": str(self.bin),
            "XDG_RUNTIME_DIR": str(self.home),
            "TZ": "Asia/Kolkata",
            "LANG": "C.UTF-8",
            "IRIS_NOTIFY_JOURNALCTL": str(self.bin / "journalctl"),
            "IRIS_NOTIFY_LATENCY_DIR": str(RELAY),
            **self.env,
            **env,
        }
        done = subprocess.run(
            [*self.program, *args], env=base, cwd=self.home, capture_output=True,
            text=True, timeout=60, stdin=subprocess.DEVNULL, check=False,
        )  # fmt: skip
        self.log.append(
            (args, done.returncode, self.clean(done.stdout), self.clean(done.stderr))
        )
        return done

    def clean(self, text):
        def near(found):
            return "NOW" if abs(float(found[0]) - NOW) < 30 * 86400 else found[0]

        text = text.replace(str(self.home), "~")
        text = re.sub(r"\b\d{13}\.json\b", "MS.json", text)
        return FLOAT.sub(near, STAMP.sub("T ", START.sub("AT", text)))

    def state(self):
        out = {}
        for path in sorted(self.home.rglob("*")):
            rel = str(path.relative_to(self.home))
            if not path.is_file() or rel.startswith((".local/bin/", "stubs/")):
                continue
            key = self.clean(rel)
            while key in out:
                key += "+"
            text = path.read_text(errors="replace")
            out[key] = (oct(path.stat().st_mode & 0o777), self.clean(text))
        return out


def command_line(box):
    for args in (["-h"], [], ["bogus"], ["tick", "-h"], ["status", "-h"], ["test", "-h"],
                 ["dry-run", "-h"], ["test"], ["test", "zz"], ["tick", "x"],
                 ["status", "--js"], ["test", "--w", "t3"], ["tick", "--json"]):  # fmt: skip
        box.run(*args)


def status(box):
    box.run("status")
    box.run("status", "--json")
    for state, voice in (("home", 60), ("away", 9000), ("unknown", 60), ("odd", None)):
        box.presence(state, voice)
        box.run("status")
        box.run("status", "--json")
    box.run("status", IRIS_NOTIFY_SPEAK="0", IRIS_NOTIFY_QUIET_FROM=hhmm(-5),
            IRIS_NOTIFY_WRAP_AT=hhmm(-5), IRIS_NOTIFY_T3="off")  # fmt: skip
    box.run("status", IRIS_NOTIFY_WEEKLY_AT=LOCAL.strftime("%A ") + hhmm(-5))
    box.run("status", IRIS_NOTIFY_WEEKLY_AT=LOCAL.strftime("%a ") + hhmm(5))
    (box.home / ".config/iris/env").write_text(
        "# c\nIRIS_NOTIFY_SPEAK='0'\nIRIS_NOTIFY_QUIET_FROM=00:00\nbad line\n"
    )
    box.run("status")
    box.write("work-room", "!w:example.org\n")
    box.write("voice-notes-room", "!n:example.org\n")
    box.write("notify-state.json", "[not an object")
    box.run("status", "--json")


def calendar(box, events):
    box.stub("iris-mail", 0, json.dumps({"events": events}))


def meetings(box):
    def event(ident, minutes, title, **more):
        return {
            "account": "personal",
            "id": ident,
            "start": at(minutes),
            "title": title,
            **more,
        }

    box.presence("home")
    box.run("tick")
    calendar(box, [event("a", 10, "Standup  "), event("b", 90, "Later"),
                   event("c", 5, None), event("d", 8, "Day", all_day=True),
                   {"id": "bad", "start": "nope"}, event("e", -3, "Past"),
                   event("f", 14, "é" * 100), event(7, 12, "")])  # fmt: skip
    box.run("tick", IRIS_NOTIFY_CALENDAR_REFRESH_S="30")
    state = json.loads((box.data / "notify-state.json").read_text())
    state["meetings"]["fetched"] = 0
    box.write("notify-state.json", state)
    box.run("tick")
    box.run("tick")
    for code, err in ((1, "boom"), (1, "Calendar is not granted"), (1, "boom")):
        box.stub("iris-mail", code, "", err)
        state = json.loads((box.data / "notify-state.json").read_text())
        state["meetings"]["fetched"] = 0
        box.write("notify-state.json", state)
        box.run("tick")
    box.run("status")


def alert(title, status="firing"):
    return json.dumps({"ts": 1, "room": "r", "title": title, "status": status}) + "\n"


def add_alerts(box, *lines):
    with open(box.data / "alerts.jsonl", "a", newline="") as handle:
        handle.write("".join(lines))


def alerts(box):
    box.presence("home")
    add_alerts(box, alert("old"))
    box.run("tick")
    add_alerts(box, alert("disk full"), alert("disk full"), alert("old"), "junk\n", "\n",
               alert("old", "resolved"), alert("old"), alert("x", "odd"),
               '{"title": 5, "status": "firing"}\r\n', '{"title": "half')  # fmt: skip
    box.run("tick")
    add_alerts(
        box, ' written", "status": "firing"}\n', alert("z" * 200), alert("é \U0001f600")
    )
    box.run("tick")
    box.run("tick", IRIS_NOTIFY_HOLD_S="0")
    add_alerts(box, *[alert(f"burst number {n} " + "word " * 10) for n in range(9)])
    box.run("tick", IRIS_NOTIFY_SPEAK_GAP_S="0")
    box.run("tick", IRIS_NOTIFY_SPEAK_GAP_S="0")
    (box.data / "alerts.jsonl").write_text(alert("after rotation"))
    box.presence("away")
    box.run("tick")
    box.run("status")


def digest(box, *envs):
    box.write("context/t3-digest.json", {"environments": [
        {"label": label, "work": work, "projects": [
            {"title": project, "threads": [
                {"id": i, "title": title, "state": state, "updated_at": updated}
                for i, title, state, updated in threads]}
            for project, threads in projects]}
        for label, work, projects in envs]})  # fmt: skip


def t3(box):
    box.write("work-room", "!work:example.org\n")
    box.write("voice-notes-room", "!notes:example.org\n")
    box.write("context/work-terms.json", {"terms": ["big gadget"]})
    (box.home / ".config/iris/work-terms").write_text("acmecorp\n")

    def threads(state, updated):
        return [("t2", "second", state, updated), ("t1", " first ", state, updated),
                ("t3", "AcmeCorp fix", state, updated), ("", "no id", state, updated),
                ("t4", None, state, updated)]  # fmt: skip

    def show(state, updated="u1"):
        digest(box, ("desk", False, [("Zed", threads(state, updated)),
                                     ("no-project", [("n", "loose", state, updated)]),
                                     ("Big_Gadget", [("g", "x", state, updated)])]),
               ("office", True, [("P", [("w", "work thing", state, updated)])]))  # fmt: skip

    show("done", "u0")
    box.run("tick")
    show("running")
    box.run("tick")
    box.stub("iris-matrix-send", 3, "", "no")
    show("done")
    box.run("tick")
    box.run("status")
    box.stub("iris-matrix-send", 0, "", "queued: later")
    box.run("tick")
    for state in ("running", "error", "running", "waiting"):
        show(state, f"u-{state}")
        box.run("tick")
    show("running", "u9")
    box.run("tick")
    digest(box)
    box.run("tick")
    (box.data / "work-room").write_text("!notes:example.org\n")
    box.run("test", "t3", "--work")
    state = json.loads((box.data / "notify-state.json").read_text())
    state["queue"] = [{"kind": "t3", "text": "stuck", "created": NOW, "tries": 39},
                      {"kind": "t3", "text": "old", "created": 1, "tries": 0},
                      {"kind": "t3", "text": "kept", "created": NOW, "tries": 1}]  # fmt: skip
    box.write("notify-state.json", state)
    box.stub("iris-matrix-send", 1)
    box.run("tick")
    (box.bin / "iris-matrix-send").unlink()
    box.run("test", "alert")


def journal_lines(*messages):
    return "".join(
        f"{at(days=-days, minutes=-1)} host unit[123]: {message}\n"
        for days, message in messages
    )


def journals(box):
    box.stub("journalctl.iris-listen", 0, journal_lines(
        (0, "t=1.2 WAKE iris"), (0, "WAKE iris"), (1, "WAKE iris"), (5, "heard retry=2"),
        (0, "retry=0")) + "not a line\n")  # fmt: skip
    box.stub("journalctl.iris-voice-relay", 0, journal_lines(
        (0, "10:00:00 latency: first_text=1 first_audio=1.25 path=fast"),
        (0, "latency: first_audio=3.5 path=fast"),
        (0, "latency: local first_audio=0.4 path=local"),
        (2, "latency: first_audio=- path=hermes"),
        (2, "latency: first_audio=9 path=weird"),
        (0, "ignored as background audio"), (0, "event run.failed"),
        (0, "run run_1 (2 in parallel)")))  # fmt: skip


def summaries(box):
    journals(box)
    digest(box, ("desk", False, [("P", [("a", "x", "running", "u")])]))
    box.run("tick")
    digest(box, ("desk", False, [("P", [("a", "x", "done", "u2")])]))
    due = {"IRIS_NOTIFY_WRAP_AT": hhmm(-1),
           "IRIS_NOTIFY_WEEKLY_AT": LOCAL.strftime("%a ") + hhmm(-1)}  # fmt: skip
    box.run("tick", **due)
    box.run("tick", **due)
    box.run("test", "wrap")
    box.run("test", "weekly")
    box.run("dry-run")
    box.stub("journalctl.iris-voice-relay", 1, "")
    box.run("test", "wrap")
    box.run("test", "weekly")
    box.stub("journalctl.iris-listen", 2, "")
    box.run("test", "wrap")
    box.run("test", "weekly")


def speaker(box):
    box.run("tick")
    for out in ("Volume: 0.02 [MUTED]\n", "Volume: 0.02 [MUTED]\n", "Volume: 0.50\n"):
        box.stub("wpctl", 0, out)
        box.run("tick")
        box.run("status")
    box.stub("wpctl", 1)
    box.run("tick")
    (box.bin / "wpctl").unlink()
    box.run("tick")
    box.run("tick", IRIS_SINK="alsa_output.none")


def held_output(box):
    """A program that exits and leaves its output held open counts as out of time."""
    box.stub("wpctl", 0, "Volume: 0.02 [MUTED]\n")
    (box.home / "stubs/wpctl.held").touch()
    box.run("tick")
    box.run("status", "--json")


def bad_env_file(box):
    """A settings file that is not UTF-8 stops the program: it may hold an off switch."""
    box.presence("home")
    add_alerts(box, alert("x"))
    (box.home / ".config/iris/env").write_bytes(b"# caf\xe9\nIRIS_NOTIFY_SPEAK=0\n")
    for args in (["test", "alert"], ["tick"], ["status"], ["dry-run"]):
        box.run(*args)
        # Python says it with a traceback: only the status and the output are compared.
        box.log[-1] = box.log[-1][:3]


def switches(box):
    box.presence("home")
    for kind in ("meeting", "alert", "t3", "speaker"):
        box.run("test", kind)
        box.run("test", kind, "--work")
    calendar(box, [{"id": "a", "start": at(10), "title": "Sync"}])
    add_alerts(box, alert("x"))
    box.run("dry-run")
    box.run("tick", IRIS_NOTIFY="0")
    box.run("dry-run", IRIS_NOTIFY="no")
    box.run("tick", IRIS_NOTIFY_MEETINGS="0", IRIS_NOTIFY_ALERTS="false")
    box.presence("away")
    box.run("dry-run")
    box.data.joinpath("notify.lock").touch()
    with open(box.data / "notify.lock") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        box.run("tick")
        box.run("test", "alert")


SCENARIOS = [
    command_line, status, meetings, alerts, t3, summaries, speaker, held_output,
    bad_env_file, switches,
]  # fmt: skip


def window(left, right):
    left, right = repr(left), repr(right)
    where = next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), 0)
    cut = slice(max(where - 200, 0), where + 300)
    return f"  python: {left[cut]}\n  rust:   {right[cut]}"


def compare(scenario, rust):
    boxes = [Box(PYTHON), Box([rust])]
    for box in boxes:
        scenario(box)
    problem = ""
    for left, right in zip(boxes[0].log, boxes[1].log):
        if left != right:
            problem = f"step {left[0]}\n{window(left[1:], right[1:])}"
            break
    left, right = boxes[0].state(), boxes[1].state()
    for key in sorted(set(left) | set(right)):
        if left.get(key) != right.get(key) and not problem:
            problem = f"file {key}\n{window(left.get(key), right.get(key))}"
    steps, files = len(boxes[0].log), len(left)
    for box in boxes:
        shutil.rmtree(box.home)
    return steps, files, problem


def main():
    rust = str(pathlib.Path(sys.argv[1]).resolve())
    failed = 0
    for scenario in SCENARIOS:
        steps, files, problem = compare(scenario, rust)
        failed += bool(problem)
        print(
            f"{'FAIL' if problem else 'ok'} {scenario.__name__}: {steps} runs, {files} files"
        )
        if problem:
            print(problem)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
