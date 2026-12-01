"""Run: python3 -I services/iris-voice-relay/tests/test_handoff_check.py (from the repo root).

The one-turn hand-off checker (handoff_check.py), its corpus (handoff_corpus.txt) and the
live replay script (handoff_replay.py). The checker gets good and bad replies; the replay
script is tested with a fake relay and fake events, and must refuse to run without --live.
No Hermes, no network, no audio.
"""

import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import time

TESTS = pathlib.Path(__file__).resolve().parent
RELAY = TESTS.parent


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hc = load(RELAY / "handoff_check.py")
replay = load(TESTS / "handoff_replay.py")


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


GOOD = [
    "Looking into it; I'll tell you when it's done, and the summary goes to the voice notes room.",
    "On it, I'll post what I find in this thread.",
    "Looking into the CI failure; the result will be in the work room.",
    "I'm checking why the update fails and will post the result in the Homelab Alerts room.",
    "Looking into the disk alert, and I'll tell you when it's done.",
]
BAD = {
    "Looking into it. I'll post what I find in the voice notes room.": "2 sentences",
    "Looking into it in the voice notes room. Back soon.": "2 sentences",
    "": "0 sentences",
    "Looking into it; I'll post what I find.": "no destination",
    "I'll check the room lights.": "no destination",
    "Looking into the disk alert, and I'll post the result in the room.": "no destination",
    "I'll check the thread.": "no destination",
    "I'll check the work item.": "no destination",
    "Looking into it, I'll post it in the voice notes room if I can.": "'if'",
    "Looking into it but I'll post it in the voice notes room.": "'but'",
    "I'm not sure, but I'll post it in the voice notes room.": "'not sure'",
    "Which host? I'll post what I find in the voice notes room.": "question",
    "Shall I look into it and post in the voice notes room?": "question",
    "Notify me later in the voice notes room.": None,  # "notify" is not the word "if"
}


def test_good_and_bad_replies():
    for reply in GOOD:
        check(hc.check_reply(reply, True) == [], f"good reply refused: {reply}")
    for reply, want in BAD.items():
        problems = " | ".join(hc.check_reply(reply, True))
        if want is None:
            check(problems.count("holds a condition") == 0, f"{reply!r}: {problems}")
        else:
            check(want in problems, f"{reply!r} missed {want}: {problems}")
    check(
        hc.check_reply(GOOD[0], False) == ["no helper was started"],
        "a reply with no helper start passed",
    )
    check(hc.check_reply(GOOD[0], None) == [], "an unknown helper start is skipped")
    for not_true in ("false", "true", 1, 0, "", [], {}):
        check(
            hc.check_reply(GOOD[0], not_true) == ["no helper was started"],
            f"{not_true!r} counted as a started helper",
        )
    check(
        hc.check_reply(
            "Looking into it;\n  I'll post it in the voice\nnotes room.", True
        )
        == [],
        "line breaks inside one sentence",
    )
    check(
        len(hc.sentences("One. Two! Three? Four")) == 4
        and len(hc.sentences("v1.2 is out; see this thread.")) == 1,
        "sentence split",
    )


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-I", str(RELAY / "handoff_check.py"), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_files_and_exit_codes():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="handoff-check-"))
    lines = tmp / "replies.txt"
    lines.write_text("\n".join(GOOD) + "\n\n")
    done = run_cli(str(lines))
    check(done.returncode == 0, f"good lines: {done}")
    check(f"{len(GOOD)} of {len(GOOD)} replies pass" in done.stdout, done.stdout)
    check("helper start not checked" in done.stdout, "the skipped check is said")
    lines.write_text("\n".join(GOOD + ["Which host?"]) + "\n")
    done = run_cli(str(lines))
    check(done.returncode == 1 and "FAIL" in done.stdout, f"a bad line: {done}")
    entries = [
        {"request": "Look into this alert.", "reply": GOOD[0], "started_helper": True},
        {"request": "Resolve it.", "reply": GOOD[1], "started_helper": False},
        {"request": "Fix it.", "started_helper": True},
    ]
    as_json = tmp / "replies.json"
    as_json.write_text(json.dumps(entries))
    done = run_cli("--json", str(as_json))
    check(done.returncode == 1, f"json run: {done}")
    verdicts = [
        line.split(" | ")[0] for line in done.stdout.splitlines() if " | " in line
    ]
    check(
        verdicts == ["PASS", "FAIL no helper was started", "FAIL no reply text"],
        f"json verdicts: {verdicts}",
    )
    check("1 of 3 replies pass" in done.stdout, done.stdout)
    loose = [
        {"reply": GOOD[0], "started_helper": "false"},
        {"reply": GOOD[0], "started_helper": "true"},
        {"reply": GOOD[0], "started_helper": None},
        {"reply": GOOD[0]},
        {"reply": GOOD[0], "started_helper": True},
    ]
    as_json.write_text(json.dumps(loose))
    done = run_cli("--json", str(as_json))
    verdicts = [
        line.split(" | ")[0] for line in done.stdout.splitlines() if " | " in line
    ]
    check(
        verdicts == ["FAIL no helper was started"] * 4 + ["PASS"],
        f"loose started_helper values: {verdicts}",
    )
    done = run_cli(str(tmp / "missing.txt"))
    check(
        done.returncode == 2 and "cannot read" in done.stderr, f"missing file: {done}"
    )
    as_json.write_text('{"not": "a list"}')
    check(run_cli("--json", str(as_json)).returncode == 2, "json that is not a list")
    done = run_cli("--help")
    check(done.returncode == 0 and "--json" in done.stdout, "--help")


def test_the_corpus():
    text = (TESTS / "handoff_corpus.txt").read_text()
    requests = replay.requests_in(TESTS / "handoff_corpus.txt")
    check(len(requests) == 20, f"{len(requests)} requests, want 20")
    check(len(set(requests)) == len(requests), "duplicate requests")
    check(all(r.endswith((".", "?")) for r in requests), "a request is not a sentence")
    check(chr(0x2014) not in text, "an em dash in the corpus")


EVENTS = [
    {"event": "run.started"},
    {"event": "tool.started", "tool": "terminal", "preview": "python3 ~/.hermes/skills/iris-background/bg_task.py start --title x --goal -"},
    {"event": "message.delta", "delta": "Looking into it; I'll tell you when it's done, "},
    {"event": "message.delta", "delta": "and the summary goes to the voice notes room."},
    {"event": "run.completed", "output": "Looking into it; I'll tell you when it's done, and the summary goes to the voice notes room."},
]  # fmt: skip


def test_collect():
    got = replay.collect(EVENTS)
    check(
        got == {"reply": GOOD[0], "started_helper": True},
        f"{got}",
    )
    other = [e for e in EVENTS if e["event"] != "tool.started"]
    check(replay.collect(other)["started_helper"] is False, "no tool event: no helper")
    for event in (
        {"event": "tool.started", "tool": "web_search", "preview": "bg_task.py start"},
        {"event": "tool.started", "tool": "terminal", "preview": "bg_task.py list"},
        {"event": "tool.completed", "tool": "terminal", "preview": "bg_task.py start"},
        {
            "event": "tool.started",
            "tool": "terminal",
            "preview": "python3 bg_task.py list --all start",
        },
        {
            "event": "tool.started",
            "tool": "terminal",
            "preview": "bg_task.py show 2026 | grep start",
        },
        {
            "event": "tool.started",
            "tool": "terminal",
            "preview": "bg_task.py start-all",
        },
    ):
        check(not replay.starts_helper(event), f"counted as a helper start: {event}")
    only_output = [{"event": "run.completed", "output": " Done. "}]
    check(replay.collect(only_output)["reply"] == "Done.", "falls back to the output")


class FakeRelay:
    """The few relay names handoff_replay uses, with scripted runs and no network."""

    END_EVENTS = ("run.completed", "run.failed")

    def __init__(self):
        import threading

        self.threading = threading
        self.posts = []

    def instructions(self):
        return "THE INSTRUCTIONS"

    def api(self, method, path, body=None):
        self.posts.append((method, path, body))
        return {"run_id": f"run-{len(self.posts)}"}

    def read_events(self, run_id, events):
        for event in EVENTS:
            events.put(event)
        events.put({"event": "relay.stream_closed"})


def test_replay_with_a_fake_relay():
    relay = FakeRelay()
    sys.stdout, saved = io.StringIO(), sys.stdout
    try:
        entries = replay.replay(relay, ["Look into this alert.", "Resolve it."])
    finally:
        sys.stdout = saved
    check(
        [e["request"] for e in entries] == ["Look into this alert.", "Resolve it."],
        "requests",
    )
    check(all(e["started_helper"] for e in entries), f"{entries}")
    first = relay.posts[0]
    check(first[:2] == ("POST", "/v1/runs"), f"{first}")
    check(
        first[2]
        == {
            "input": "Look into this alert.",
            "instructions": "THE INSTRUCTIONS",
            "session_id": first[2]["session_id"],
        },
        f"the run body: {first[2]}",
    )
    first_id, second_id = (post[2]["session_id"] for post in relay.posts)
    stamp = first_id.removeprefix("iris-voice-test-replay-").removesuffix("-1")
    check(stamp.isdigit() and len(stamp) >= 13, f"no millisecond stamp: {first_id}")
    check(
        second_id == f"iris-voice-test-replay-{stamp}-2",
        f"own session each: {second_id}",
    )
    # a second run never reuses the first run's sessions
    time.sleep(0.01)
    sys.stdout, saved = io.StringIO(), sys.stdout
    try:
        replay.replay(relay, ["Look into this alert."])
    finally:
        sys.stdout = saved
    check(relay.posts[-1][2]["session_id"] != first_id, "a second run carried history")
    check(hc.report(entries, io.StringIO()) == 0, "the fake replies pass the checker")


def test_replay_refuses_without_live():
    done = subprocess.run(
        [sys.executable, "-I", str(TESTS / "handoff_replay.py")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    check(done.returncode == 2, f"exit {done.returncode}, want 2")
    check("--live" in done.stderr and "refusing" in done.stderr, done.stderr)
    check(done.stdout == "", f"it printed on stdout: {done.stdout!r}")
    out = TESTS / "handoff-replay.json"
    check(not out.exists(), "a refused run wrote a file")
    done = subprocess.run(
        [sys.executable, "-I", str(TESTS / "handoff_replay.py"), "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    check(done.returncode == 0 and "--live" in done.stdout, "--help names --live")


test_good_and_bad_replies()
test_files_and_exit_codes()
test_the_corpus()
test_collect()
test_replay_with_a_fake_relay()
test_replay_refuses_without_live()
print(
    "ok: hand-off checker (reply shape, files, corpus, replay script, refusal without --live)"
)
