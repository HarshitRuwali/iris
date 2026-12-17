"""Properties of bg_task.py: where a background job's result goes, and how records are kept.

Run: python3 -I hermes/skills/iris-background/test_properties.py (prop.py explains the seed).
Everything happens under temporary directories; the Matrix client and Hermes are never run
(subprocess.run is replaced by a recorder).
"""

import contextlib
import fcntl
import importlib.util
import io
import os
import pathlib
import re
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall

# The skill as install.sh lays it out: bg_task.py with the relay's iris_work.py beside it.
TMP = pathlib.Path(tempfile.mkdtemp(prefix="bg-prop-"))
SKILL = TMP / "skill"
SKILL.mkdir()
shutil.copy(HERE / "bg_task.py", SKILL / "bg_task.py")
shutil.copy(
    HERE.parents[2] / "services/iris-voice-relay/iris_work.py", SKILL / "iris_work.py"
)
(TMP / "home").mkdir()
(TMP / "hermes").mkdir()
os.environ.update(
    HOME=str(TMP / "home"), HERMES_HOME=str(TMP / "hermes"), PATH="/nonexistent"
)
for _key in [k for k in os.environ if k.startswith("IRIS_")]:
    del os.environ[_key]
# The owner's always-work terms, a made-up organisation in a file of their own.
(TMP / "site-work-terms").write_text("# made up\nacmecorp\nacme corp\n")
os.environ["IRIS_SITE_WORK_TERMS"] = str(TMP / "site-work-terms")
spec = importlib.util.spec_from_file_location("bg_task", SKILL / "bg_task.py")
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


PERSONAL, WORK_ROOM, OTHER = (
    "!personal:example.org",
    "!work:example.org",
    "!other:example.org",
)
FRILLS = " \t\r\n'\"`*_“”‘’>#-•"


def oracle_header(line):
    """A header line whose first word after => is `work`."""
    core = line.strip().lstrip(FRILLS)
    return core.startswith("=>") and bool(
        re.match(r"work(?![^\W_])", core[2:].lstrip(FRILLS), re.IGNORECASE)
    )


def oracle_work(*texts):
    """An independent reading of the work mark: a `=> work` header line, or a site term."""
    for text in texts:
        if any(oracle_header(line) for line in text.split("\n")):
            return True
        flat = " ".join(text.lower().replace("-", " ").replace("_", " ").split())
        if re.search(r"(?<![a-z0-9])(?:acmecorp|acme corp)(?![a-z0-9])", flat):
            return True
    return False


@contextlib.contextmanager
def world(env=None):
    """Fresh IRIS_DATA_DIR and IRIS_BG_DIR in a temp directory, with the environment set."""
    with tempfile.TemporaryDirectory() as tmp:
        data, jobs = pathlib.Path(tmp) / "data", pathlib.Path(tmp) / "jobs"
        data.mkdir()
        jobs.mkdir()
        settings = {"IRIS_DATA_DIR": str(data), "IRIS_BG_DIR": str(jobs), **(env or {})}
        with mock.patch.dict(os.environ, settings), mock.patch.dict(os.environ):
            os.environ.pop("IRIS_OWNER_TARGET", None)
            yield data, jobs


# --- 419e0b6, 81af8a2, d62625f, 95a5e09: where a result goes and how it is sent ---------

PLAIN = (
    "check the disk",
    "deploy the site",
    "SPOKEN: all fine",
    "worker pool",
    "the work is done",
    "=> home",
    "=> workshop",
)
MARKS = (
    "=> work",
    "**=> work**",
    "> => `work`: T3",
    "build acmecorp",
    "Acme-Corp repo",
    "ACME_CORP",
    "  => Work.",
)
ANSWERS = PLAIN + (
    "MEDIA:/etc/hostname",
    "-dash line",
    "x" * 4000,
    "line one\nSPOKEN: spoken part\nlast",
)
ROOM_FILES = ("missing", "empty", "invalid", "same", "valid")
DELIVERS = (
    None,
    None,
    "push",
    f"matrix:{PERSONAL}",
    f"matrix:{PERSONAL}:$thread",
    f"matrix:{OTHER}",
    f"matrix:{OTHER}:$thread",
)


def gen_text(rng, pool):
    parts = [rng.choice(pool) for _ in range(rng.randrange(1, 3))]
    if rng.random() < 0.3:
        parts.insert(rng.randrange(len(parts) + 1), rng.choice(MARKS))
    return rng.choice(("\n", " ")).join(parts)


def gen_job(rng):
    return {
        "work": rng.random() < 0.2,
        "title": gen_text(rng, PLAIN),
        "goal": gen_text(rng, PLAIN),
        "answer": gen_text(rng, ANSWERS),
        "deliver": rng.choice(DELIVERS),
        "result": rng.choice(("matrix", "matrix", "speak", None)),
        "status": rng.choice(("done", "stopped", "failed")),
        "personal": rng.choice(("valid", "valid", "valid", "missing")),
        "work_room": rng.choice(ROOM_FILES),
    }


def write_rooms(data, case):
    if case["personal"] == "valid":
        (data / "voice-notes-room").write_text(PERSONAL + "\n")
    content = {
        "empty": "",
        "invalid": "not a room",
        "same": PERSONAL,
        "valid": WORK_ROOM,
    }.get(case["work_room"])
    if content is not None:
        (data / "work-room").write_text(content + "\n")


def expected_target(case, is_work):
    personal = f"matrix:{PERSONAL}" if case["personal"] == "valid" else None
    work = {"valid": f"matrix:{WORK_ROOM}"}.get(case["work_room"])
    if case["work_room"] == "same" and personal is None:
        work = f"matrix:{PERSONAL}"  # nothing to equal: the personal room is not known
    matrix = case["result"] in ("matrix",)
    deliver = case["deliver"]
    if not is_work:
        # no --deliver and no IRIS_OWNER_TARGET: the owner target, matrix, the voice notes room
        return deliver or (personal if matrix else None)
    in_personal = deliver == "push" or bool(
        deliver
        and personal
        and (deliver == personal or deliver.startswith(personal + ":"))
    )
    if deliver and not in_personal:
        return deliver
    return work if matrix else None


def check_destination(case):
    with world() as (data, _jobs):
        write_rooms(data, case)
        job = {
            "id": "20261204-120000-abcd",
            "kind": "helper",
            "title": case["title"],
            "goal": case["goal"],
            "answer": case["answer"],
            "status": case["status"],
            "spoken": "It is finished.",
            "error": "",
            "mentioned": False,
        }
        for key in ("deliver", "result"):
            if case[key]:
                job[key] = case[key]
        if case["work"]:
            job["work"] = True
        bg._save(job)
        sent = []

        def run(command, **kw):
            sent.append((command, kw))
            return types.SimpleNamespace(returncode=0, stderr="")

        with (
            mock.patch.object(bg.subprocess, "run", run),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            bg._deliver(dict(job))
            bg._deliver(dict(job))  # a second try must post nothing more
        is_work = bool(case["work"]) or oracle_work(
            case["title"], case["goal"], case["answer"]
        )
        want = expected_target(case, is_work)
        if want is None:
            assert not sent, f"posted without a destination: {sent}"
            return
        assert len(sent) == 1, f"{len(sent)} posts for one job"
        command, kw = sent[0]
        assert command[1:5] == ["-q", "-t", want, "--text-only"] and command[5:] == [
            "-"
        ], command
        assert os.path.basename(command[0]) == "iris-matrix-send", (
            "not the gateway client"
        )
        text = kw["input"]
        assert len(text) <= bg.DELIVER_LIMIT
        assert not any(text in part for part in command[1:] if part != text), (
            "text on argv"
        )
        if (
            is_work and case["personal"] == "valid"
        ):  # with no room file there is nothing to compare
            personal = f"matrix:{PERSONAL}"
            assert not (
                command[3] in (personal, "push")
                or command[3].startswith(personal + ":")
            ), "work in the personal room or the app"
            assert not any(oracle_header(line) for line in text.split("\n")), (
                "work header posted"
            )


class DestinationTest(unittest.TestCase):
    def test_a_result_is_posted_once_text_only_and_work_never_reaches_the_personal_room(
        self,
    ):
        """For every job, mark, deliver target and room files: the post follows the routing rule."""
        forall(gen_job, check_destination, cases=300)


def gen_session(rng):
    base = rng.choice(
        (
            "sess-1",
            "../escape",
            ".hidden",
            "a/b/c",
            "s p a c e",
            "é中",
            "",
            "x" * 300,
            "..",
            "run.1",
            7,
            None,
        )
    )
    return base, rng.random() < 0.7


def check_marker(case):
    session, has_marker = case
    with world() as (data, _jobs):
        runs = data / "work-runs"
        runs.mkdir()
        name = bg.iris_work.marker_name(session)
        assert "/" not in name and not name.startswith(".") and len(name) <= 200, name
        decoys = [data / "decoy", data / "work-runs.txt", TMP / "outside-marker"]
        for path in decoys:
            path.write_text("keep")
        if name and has_marker:
            (runs / name).write_text("")
        fields = bg._work_fields(session)
        assert fields == ({"work": True} if name and has_marker else {}), (name, fields)
        assert not (runs / name).exists() or not name, "the marker was not consumed"
        assert bg._work_fields(session) == {}, "a marker marked a second run"
        assert all(p.exists() for p in decoys), "a file outside work-runs was removed"
        decoys[-1].unlink()


class WorkMarkerTest(unittest.TestCase):
    def test_a_marker_marks_one_run_and_only_files_in_work_runs_are_touched(self):
        """For every session id: marked iff its marker exists, consumed once, nothing else removed."""
        forall(gen_session, check_marker, cases=300)


# --- d62625f: record updates run under the lock, a cancel that lands first stands --------


def held_elsewhere(path):
    """True when another open of `path` cannot take the lock now."""
    with open(path, "a") as other:
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(other, fcntl.LOCK_UN)
        return False


def gen_update(rng):
    return rng.choice((True, False)), {
        rng.choice(("status", "spoken", "seconds", "mentioned")): rng.choice(
            ("a", 3, True)
        )
    }


def check_lock(case):
    allow, fields = case
    with world() as (_data, jobs):
        job_id = "20261204-120000-abcd"
        bg._save({"id": job_id, "status": "running", "title": "t"})
        lock = jobs / f"{job_id}.lock"
        seen = []
        real_load, real_save = bg._load, bg._save

        def load(i):
            seen.append(("load", held_elsewhere(lock)))
            return real_load(i)

        def save(job):
            seen.append(("save", held_elsewhere(lock)))
            return real_save(job)

        before = real_load(job_id)
        with mock.patch.object(bg, "_load", load), mock.patch.object(bg, "_save", save):
            result = bg._update_if(job_id, lambda _j: allow, **fields)
        assert seen and all(held for _step, held in seen), (
            f"unlocked read-modify-write: {seen}"
        )
        assert not held_elsewhere(lock), "the lock was not released"
        assert (result is not None) == allow
        after = real_load(job_id)
        assert after == ({**before, **fields} if allow else before)


def gen_race(rng):
    return [
        rng.choice(("cancel", "done", "failed", "stopped"))
        for _ in range(rng.randrange(1, 6))
    ], rng.choice(("matrix", "speak"))


def step_race(op, job_id, status):
    """Apply one cancel or finish; (the model's new status, 1 when a finish may deliver)."""
    if op == "cancel":
        bg.cmd_cancel(types.SimpleNamespace(job_id=job_id))
        return ("cancelled" if status == "running" else status), 0
    bg._finish(job_id, op, "spoken line")
    return (status, 0) if status == "cancelled" else (op, 1)


def check_race(case):
    ops, mode = case
    with world() as (_data, _jobs):
        job_id = "20261204-120000-abcd"
        bg._save(
            {
                "id": job_id,
                "status": "running",
                "title": "t",
                "started_ts": 1.0,
                "result": mode,
                "answer": "a",
            }
        )
        delivered, announced = [], []
        status = "running"
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(
                    bg, "_deliver", lambda job: delivered.append(job["status"])
                )
            )
            stack.enter_context(
                mock.patch.object(bg, "_announce", lambda text: announced.append(text))
            )
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            expected_deliveries = 0
            for op in ops:
                status, counted = step_race(op, job_id, status)
                expected_deliveries += counted
                assert bg._load(job_id)["status"] == status, (op, status)
        assert len(delivered) == expected_deliveries, (
            "something was delivered after a cancel"
        )
        assert len(announced) == (expected_deliveries if mode == "speak" else 0)


class RecordTest(unittest.TestCase):
    def test_every_update_is_a_read_modify_write_under_the_record_lock(self):
        """For every refusal and field set: load and save happen under flock, refusal writes nothing."""
        forall(gen_update, check_lock, cases=60)

    def test_a_cancel_that_lands_first_stands_and_nothing_is_delivered_after_it(self):
        """For every order of cancels and finishes: status and deliveries follow the model."""
        forall(gen_race, check_race, cases=150)


# --- 981daa2: the helper's hermes command ------------------------------------------------


def gen_command(rng):
    prompt = rng.choice(
        (
            "do it",
            "--run-budget 5",
            "-x\nsecond line",
            "  spaced  ",
            "quote ' \" `",
            "é中",
        )
    )
    return {
        "prompt": prompt,
        "model": rng.choice((None, "m-1", "-dash-model")),
        "provider": rng.choice((None, "p-1")),
        "steps": rng.randrange(1, 90),
        "toolsets": rng.choice((None, "a,b", "file")),
    }


def check_command(case):
    env = {"IRIS_BG_TOOLSETS": case["toolsets"]} if case["toolsets"] else {}
    with world(env), mock.patch.object(bg, "_hermes", lambda: "/bin/hermes"):
        cmd = bg._hermes_command(
            case["prompt"], case["model"], case["provider"], case["steps"]
        )
    assert "--run-budget" not in cmd, "the gateway refuses --run-budget"
    assert cmd[cmd.index("--source") + 1] == "tool"
    assert cmd[cmd.index("--max-turns") + 1] == str(case["steps"])
    assert cmd[cmd.index("-q") + 1] == case["prompt"] and cmd.count(
        case["prompt"]
    ) <= 1 + (case["prompt"] in ("-x",))
    assert ("-m" in cmd) == bool(case["model"]) and ("--provider" in cmd) == bool(
        case["provider"]
    )
    assert cmd[:3] == ["/bin/hermes", "chat", "--oneshot"] and all(
        isinstance(x, str) for x in cmd
    )


class HermesCommandTest(unittest.TestCase):
    def test_the_command_carries_no_run_budget_and_runs_as_a_tool_source(self):
        """For every prompt, model, provider and step count: the command shape holds."""
        forall(gen_command, check_command, cases=200)


# --- d62625f: HERMES_HOME names where records and settings live --------------------------


def gen_home(rng):
    return {
        "home": rng.choice((None, "hh", "h h", "-dash")),
        "bg_dir": rng.choice((None, None, "custom")),
        "lines": [
            rng.choice(
                (
                    "IRIS_BG_MAX_RUNNING=7",
                    "export IRIS_BG_BUDGET_S='90'",
                    'IRIS_BG_STEPS="12"',
                    "OTHER_KEY=leak",
                    "ANTHROPIC_API_KEY=not-a-real-key",
                    "# IRIS_BG_COMMENT=x",
                    "IRIS_BG_RESULT=speak",
                    "garbage",
                )
            )
            for _ in range(rng.randrange(0, 5))
        ],
        "preset": rng.choice((None, "IRIS_BG_RESULT")),
    }


def expected_settings(lines, preset):
    want = {}
    for line in lines:
        key, sep, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if sep and key.startswith("IRIS_BG_") and key != preset:
            want[key] = value.strip().strip("\"'")
    return want


def check_home(case):
    with tempfile.TemporaryDirectory() as tmp:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("IRIS_", "HERMES_"))
        }
        if case["home"]:
            home = pathlib.Path(tmp) / case["home"]
            home.mkdir()
            env["HERMES_HOME"] = str(home)
            (home / ".env").write_text("\n".join(case["lines"]) + "\n")
        if case["bg_dir"]:
            env["IRIS_BG_DIR"] = str(pathlib.Path(tmp) / case["bg_dir"])
        if case["preset"]:
            env[case["preset"]] = "preset"
        with mock.patch.dict(os.environ, env, clear=True):
            expected_home = (
                pathlib.Path(env["HERMES_HOME"])
                if case["home"]
                else bg.HOME / ".hermes"
            )
            assert bg._hermes_home() == expected_home
            want_dir = (
                pathlib.Path(env["IRIS_BG_DIR"])
                if case["bg_dir"]
                else expected_home / "background"
            )
            assert bg._jobs_dir() == want_dir
            bg._load_settings()
            got = {
                k: v
                for k, v in os.environ.items()
                if k.startswith("IRIS_BG_") and k != "IRIS_BG_DIR"
            }
            want = (
                expected_settings(case["lines"], case["preset"]) if case["home"] else {}
            )
            if case["preset"]:
                want[case["preset"]] = "preset"
            assert got == want, (got, want)
            assert (
                "OTHER_KEY" not in os.environ and "ANTHROPIC_API_KEY" not in os.environ
            )


class HermesHomeTest(unittest.TestCase):
    def test_records_and_settings_live_under_hermes_home_and_only_iris_bg_keys_are_read(
        self,
    ):
        """For every HERMES_HOME, IRIS_BG_DIR and .env: paths and imported keys follow the rule."""
        forall(gen_home, check_home, cases=150)


if __name__ == "__main__":
    unittest.main()
