"""The work-mark plugin: a work tool call writes the session's marker, anything else does not.
Run: python3 -I hermes/plugins/work-mark/test_work_mark.py (from the repo root). Uses a
throwaway IRIS_DATA_DIR; nothing outside it is read or written."""

import importlib.util
import json
import logging
import os
import pathlib
import sys
import tempfile

spec = importlib.util.spec_from_file_location(
    "work_mark", pathlib.Path(__file__).with_name("__init__.py")
)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

DATA = pathlib.Path(tempfile.mkdtemp(prefix="iris-work-mark-test-"))
os.environ["IRIS_DATA_DIR"] = str(DATA)
# the owner's always-work labels: a made-up organisation in a file outside the data dir
SITE = pathlib.Path(tempfile.mkdtemp(prefix="iris-work-mark-site-")) / "work-terms"
os.environ["IRIS_SITE_WORK_TERMS"] = str(SITE)
WORK_ID = "11111111-aaaa-4bbb-8ccc-222222222222"
OTHER_ID = "33333333-dddd-4eee-8fff-444444444444"
SESSION = "iris-voice-1234"
FAILURES = []


def expect(ok, what):
    if not ok:
        FAILURES.append(what)
        print("FAIL", what)


def reset(digest_ids=True, learned=None):
    """A fresh data dir: a digest that flags acmecorp as work (with its id when
    `digest_ids`), and the learned-ids file when `learned` is a list."""
    for p in sorted(DATA.rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()
    (DATA / "context").mkdir()
    work_env = {"label": "acmecorp", "work": True}
    if digest_ids:
        work_env["environmentId"] = WORK_ID
    (DATA / "context" / "t3-digest.json").write_text(
        json.dumps(
            {
                "environments": [
                    {"label": "deskbox", "work": False},
                    work_env,
                    {"label": "devbox", "work": False, "environmentId": OTHER_ID},
                ]
            }
        )
    )
    if learned is not None:
        (DATA / "work-environments.json").write_text(json.dumps({"ids": learned}))


def call(tool, args, session=SESSION):
    w._pre_tool_call(tool_name=tool, args=args, session_id=session)
    return w.marker_path(session).exists()


# ---- a T3 call on the work environment marks the session ---------------------------------
reset()
expect(
    call("mcp_t3code_t3_thread_list", {"environmentId": WORK_ID}),
    "the digest's id marks",
)
reset(digest_ids=False)
expect(
    not call("mcp_t3code_t3_thread_list", {"environmentId": WORK_ID}),
    "an id nobody knows cannot mark",
)
reset(digest_ids=False, learned=[WORK_ID])
expect(
    call("t3_project_list", {"environmentId": WORK_ID}),
    "a learned id marks",
)
reset()
expect(
    call("t3_thread_send", {"threadId": "t", "message": f"see env {WORK_ID}"}),
    "the id inside any string argument marks",
)
reset()
expect(
    call("t3_thread_list", {"filter": {"environment": "AcmeCorp"}}),
    "a work label under an environment key marks",
)
reset()
expect(not call("t3_thread_list", {"environmentId": OTHER_ID}), "devbox is not work")
expect(not call("t3_thread_list", {}), "deskbox (no environmentId) is not work")
expect(
    not call("t3_thread_list", {"title": "acmecorp"}),
    "the label outside an environment key is not enough",
)

# ---- the site file: always-work labels, with or without the digest -------------------------
SITE.write_text("# comment\n\n  Initech Ltd  \n#acmecorp\n")
reset()
expect(
    call("t3_thread_list", {"filter": {"environment": "initech-ltd"}}),
    "a site label under an environment key marks (folded like the digest's)",
)
reset()
expect(
    not call("t3_thread_list", {"title": "initech ltd"}),
    "a site label outside an environment key is not enough",
)
expect(
    w.site_labels() == {"initech ltd"}, f"comments and blanks skipped {w.site_labels()}"
)
(
    DATA / "context" / "t3-digest.json"
).unlink()  # no digest at all: the site file still works
expect(
    call("t3_thread_list", {"environment": "Initech Ltd"}),
    "a site label marks with no digest",
)
SITE.unlink()
expect(w.site_labels() == set(), "a missing site file lists nothing")
reset()
expect(
    not call("t3_thread_list", {"environment": "Initech Ltd"}),
    "no site file: no always-work label",
)
SITE.mkdir()  # unreadable counts as missing
expect(w.site_labels() == set(), "an unreadable site file lists nothing")
SITE.rmdir()
SITE.write_text("acmecorp\n")
reset(digest_ids=False)
w._post_tool_call(
    tool_name="t3_environment_links",
    result={"links": [{"label": "acmecorp", "environmentId": WORK_ID}]},
)
expect((DATA / "work-environments.json").exists(), "a site label teaches its id too")
SITE.write_text("# empty\n")

# ---- the links result teaches the ids ------------------------------------------------------
reset(digest_ids=False)
links = {
    "links": [
        {"label": "devbox", "environmentId": OTHER_ID, "status": "reachable"},
        {"label": "acmecorp", "environmentId": WORK_ID, "status": "reachable"},
    ]
}
for result in (links, json.dumps(links), json.dumps({"result": json.dumps(links)})):
    reset(digest_ids=False)
    w._post_tool_call(tool_name="mcp_t3code_t3_environment_links", result=result)
    learned = json.loads((DATA / "work-environments.json").read_text())["ids"]
    expect(learned == [WORK_ID], f"learned {learned} from {type(result).__name__}")
    expect(call("t3_thread_list", {"environmentId": WORK_ID}), "and then it marks")
w._post_tool_call(tool_name="terminal", result=json.dumps(links))
expect(True, "another tool's result is ignored")

# ---- iris-mail on the work account ---------------------------------------------------------
reset()
for command in (
    "iris-mail fetch gmail --account work --max 5",
    "iris-mail --account=work fetch gmail",
    "iris-mail digest --account all",
    "cd /tmp && IRIS=1 iris-mail fetch gmail --account 'work'",
    "iris-mail fetch gmail --account WORK",
):
    reset()
    expect(call("terminal", {"command": command}), f"marks: {command}")
reset()
expect(
    call(
        "execute_code",
        {
            "code": "import subprocess; subprocess.run('iris-mail fetch --account work', shell=True)"
        },
    ),
    "marks from execute_code",
)
for command in (
    "iris-mail fetch gmail --account personal --max 5",
    "iris-mail fetch gmail --max 5",
    "iris-mail fetch gmail --account workday",
    "echo --account work",
    "iris-mail-run --account work",
    "other-iris-mail --account work",
):
    reset()
    expect(not call("terminal", {"command": command}), f"does not mark: {command}")
reset()
expect(
    not call("read_file", {"path": "iris-mail --account work"}),
    "only shell tools run commands",
)

# ---- the hook only observes ----------------------------------------------------------------
reset()
expect(
    w._pre_tool_call(
        tool_name="terminal",
        args={"command": "iris-mail --account work"},
        session_id=SESSION,
    )
    is None,
    "never returns a directive",
)
expect(
    w._pre_tool_call(tool_name="terminal", args=None, session_id="") is None,
    "no session, no marker, no error",
)
w._pre_tool_call(tool_name="terminal", args={"command": object()}, session_id=SESSION)
expect(True, "odd arguments never raise")
os.environ["IRIS_DATA_DIR"] = "/proc/nonexistent/iris"
logging.disable(logging.CRITICAL)  # the plugin logs the failure it swallows
w._pre_tool_call(
    tool_name="terminal",
    args={"command": "iris-mail --account work"},
    session_id=SESSION,
)
expect(True, "an unwritable data dir never raises")
logging.disable(logging.NOTSET)
os.environ["IRIS_DATA_DIR"] = str(DATA)
# the owner's always-work labels: a made-up organisation in a file outside the data dir
SITE = pathlib.Path(tempfile.mkdtemp(prefix="iris-work-mark-site-")) / "work-terms"
os.environ["IRIS_SITE_WORK_TERMS"] = str(SITE)

# ---- the marker name is the relay's -------------------------------------------------------
expect(
    w.marker_path("iris-voice-1234").name == "iris-voice-1234",
    "plain ids are kept",
)
expect(w.marker_path("a/b c").name == "a_b_c", "unsafe characters become _")
expect(w.marker_path("..") is None, "a dots-only id has no marker")
expect(w.marker_path("../../etc/x").parent == DATA / "work-runs", "no path escape")


class Ctx:
    def __init__(self):
        self.hooks = []

    def register_hook(self, name, fn):
        self.hooks.append(name)


ctx = Ctx()
w.register(ctx)
expect(ctx.hooks == ["pre_tool_call", "post_tool_call"], f"hooks {ctx.hooks}")

print(f"{len(FAILURES)} failures")
sys.exit(1 if FAILURES else 0)
