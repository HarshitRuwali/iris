"""The conversation the relay exports for iris-judge (IRIS_DIALOG_FILE).
Run: python3 -I services/iris-voice-relay/tests/test_dialog_export.py (from the repo root).

After every finished wake or follow exchange (not a work one) the relay writes the last HISTORY_TTL_S of the history (the newest
HISTORY_MAX / 2 pairs, each text cut to 300 characters) to a private JSON file, replaced
atomically, so iris-judge can tell that what he says next continues a talk with her. A local
command's pair goes through the same call. A failure is logged once per kind and never raised.
Everything is stubbed; the only files are in a temporary directory.
"""

import atexit
import importlib.util
import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: no test may reach the desk speaker

spec = importlib.util.spec_from_file_location(
    "iris_voice_relay",
    pathlib.Path(__file__).resolve().parent.parent / "iris_voice_relay.py",
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
LOGS = []
m.log = LOGS.append
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-dialog-test-"))
atexit.register(shutil.rmtree, TMP, True)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def settle(relay):
    """Wait for the relay's dialog writer thread to finish."""
    check(relay.dialog_idle.wait(5), "the dialog writer did not finish")


def read(path):
    return json.loads(pathlib.Path(path).read_text())


def test_the_default_is_beside_the_judge_log():
    saved = dict(os.environ)
    try:
        os.environ.pop("IRIS_DIALOG_FILE", None)
        os.environ["IRIS_JUDGE_DIR"] = str(TMP / "judge-default")
        check(
            m.dialog_file() == TMP / "judge-default" / "dialog.json",
            f"default {m.dialog_file()}",
        )
        os.environ["IRIS_DIALOG_FILE"] = str(TMP / "elsewhere.json")
        check(m.dialog_file() == TMP / "elsewhere.json", "the setting is ignored")
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_export_shape_window_cut_and_mode():
    path = TMP / "d1" / "judge" / "dialog.json"  # the directory is made
    os.environ["IRIS_DIALOG_FILE"] = str(path)
    now = 1_800_000_000.0
    history = [(now - m.HISTORY_TTL_S - 5, "too old", "gone")]
    history += [(now - 100 + i, f"said {i}", f"reply {i}") for i in range(20)]
    history[-1] = (now - 1, "x" * 500, "y" * 500)
    m.export_dialog(history, now=now)
    data = read(path)
    check(data["updated"] == int(now), f"{data['updated']}")
    ex = data["exchanges"]
    check(len(ex) == m.HISTORY_MAX // 2, f"{len(ex)} exchanges")
    check("too old" not in json.dumps(data), "an exchange past the TTL was kept")
    check(ex[-1]["said"] == "x" * 300 and ex[-1]["reply"] == "y" * 300, "not cut")
    check([e["at"] for e in ex] == sorted(e["at"] for e in ex), "not oldest first")
    check(set(ex[0]) == {"at", "said", "reply"}, f"{ex[0]}")
    check(stat.S_IMODE(path.stat().st_mode) == 0o600, "the file is not 0600")
    check(
        stat.S_IMODE(path.parent.stat().st_mode) == 0o700, "the directory is not 0700"
    )
    check(
        [p.name for p in path.parent.iterdir()] == ["dialog.json"],
        "a temp file was left",
    )
    m.export_dialog([], now=now)
    check(read(path)["exchanges"] == [], "an empty history is not written empty")


def test_a_wake_or_follow_exchange_is_exported_a_local_command_too():
    path = TMP / "d2.json"
    os.environ["IRIS_DIALOG_FILE"] = str(path)
    r = m.Relay()
    r.record_local("play some music", "Playing.", origin="wake")  # a local command
    settle(r)
    check(
        [(e["said"], e["reply"]) for e in read(path)["exchanges"]]
        == [("play some music", "Playing.")],
        f"{read(path)}",
    )
    with r.lock:
        r.add_exchange("what's the weather", "Sunny.", origin="follow")  # remember
    settle(r)
    ex = read(path)["exchanges"]
    check(len(ex) == 2 and ex[-1]["reply"] == "Sunny.", f"{ex}")
    # many exchanges: the history is cut back, the file follows the history
    for i in range(30):
        with r.lock:
            r.add_exchange(f"q{i}", f"a{i}", origin="wake")
    settle(r)
    ex = read(path)["exchanges"]
    check(len(ex) <= m.HISTORY_MAX // 2 and ex[-1]["said"] == "q29", f"{len(ex)}")
    check(len(ex) == len(r.history), "the file and the history differ")


def test_a_heard_or_armed_exchange_is_kept_but_never_exported():
    path = TMP / "d6.json"
    os.environ["IRIS_DIALOG_FILE"] = str(path)
    r = m.Relay()
    for origin in ("heard", "armed", None):
        r.record_local("pause the music", "Paused.", origin=origin)
    settle(r)
    check(len(r.history) == 3, "the history (Hermes, fast tier) lost an exchange")
    check(len(r.recent_history()) == 6, "Hermes does not get every exchange")
    check(not path.exists(), "a session never checked against his voice was exported")
    r.record_local("play music", "Playing.", origin="wake")
    r.record_local("louder", "Louder.", origin="heard")
    r.record_local("skip", "Skipped.", origin="armed")
    settle(r)
    check(
        [e["said"] for e in read(path)["exchanges"]] == ["play music"],
        f"{read(path)}",
    )
    check(len(r.history) == 6, "the history changed")


def test_a_run_remembers_its_session_origin():
    path = TMP / "d7.json"
    os.environ["IRIS_DIALOG_FILE"] = str(path)
    r = m.Relay()
    with r.lock:
        r.runs["r1"] = {"text": "from the tv", "session": "s", "origin": "heard"}
        r.record_reply("r1", "s", "A reply.", False)
        r.runs["r2"] = {"text": "from him", "session": "s", "origin": "wake"}
        r.record_reply("r2", "s", "Another.", False)
    settle(r)
    check([e["said"] for e in read(path)["exchanges"]] == ["from him"], f"{read(path)}")
    req = m.Utterance("who is it", "follow", None, None, time.time())
    with r.lock:
        r.register_run("r3", "s", req)
    check(r.runs["r3"]["origin"] == "follow", "register_run does not keep the origin")


def test_work_exchanges_are_left_out_of_the_file_not_the_history():
    path = TMP / "d8.json"
    os.environ["IRIS_DIALOG_FILE"] = str(path)
    r = m.Relay()
    with r.lock:
        r.add_exchange("what's the weather", "Sunny.", origin="wake")
        r.add_exchange(
            "how is the build", "Work: the build is green.", work=True, origin="wake"
        )
    settle(r)
    check(
        [e["said"] for e in read(path)["exchanges"]] == ["what's the weather"], "work"
    )
    check(len(r.history) == 2, "the history lost the work exchange")
    check(len(r.recent_history()) == 4, "Hermes does not get the work exchange")


def test_the_file_is_written_after_the_lock_is_released():
    path = TMP / "d9.json"
    os.environ["IRIS_DIALOG_FILE"] = str(path)
    r = m.Relay()
    held = []
    real = m.export_dialog

    def spy(exchanges, now=None):
        held.append(threading.get_ident())
        return real(exchanges, now)

    m.export_dialog = spy
    try:
        with r.lock:
            r.add_exchange("hello", "Hi.", origin="wake")
        settle(r)
    finally:
        m.export_dialog = real
    check(
        len(held) == 1 and held[0] != threading.get_ident(),
        "the file was written by the thread that held the lock",
    )
    check(read(path)["exchanges"][0]["said"] == "hello", "not written")


def test_no_exchange_no_file_for_ignored_and_test_runs():
    path = TMP / "d3.json"
    os.environ["IRIS_DIALOG_FILE"] = str(path)
    r = m.Relay()
    with r.lock:
        r.runs["r1"] = {"text": "background talk", "session": "s"}
        r.record_reply("r1", "s", "[IGNORE]", False)
        r.runs["r2"] = {"text": "a test", "session": "s"}
        r.record_reply("r2", "s", "A reply.", True)
    check(not path.exists() and r.history == [], "an ignored or test run was exported")


def test_a_failure_is_logged_once_per_kind_and_never_raised():
    blocker = TMP / "not-a-dir"
    blocker.write_text("x")
    os.environ["IRIS_DIALOG_FILE"] = str(blocker / "sub" / "dialog.json")
    del LOGS[:]
    m._dialog_failed.clear()
    r = m.Relay()
    for i in range(3):
        r.record_local(f"q{i}", f"a{i}", origin="wake")  # must not raise
    settle(r)
    lines = [x for x in LOGS if "dialog file not written" in x]
    check(len(lines) == 1, f"logged {len(lines)} times: {LOGS}")
    check(len(r.history) == 3, "the history was not kept")
    check("q0" not in " ".join(LOGS), "the words were logged")


def test_concurrent_writers_leave_a_whole_file():
    path = TMP / "d5.json"
    os.environ["IRIS_DIALOG_FILE"] = str(path)
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            if path.exists():
                try:
                    read(path)
                except ValueError as e:
                    bad.append(e)

    t = threading.Thread(target=reader)
    t.start()
    for i in range(200):
        m.export_dialog([(time.time(), f"q{i}", "a" * 200)])
    stop.set()
    t.join(5)
    check(not bad, f"a reader saw a partial file: {bad[:1]}")


test_the_default_is_beside_the_judge_log()
test_export_shape_window_cut_and_mode()
test_a_wake_or_follow_exchange_is_exported_a_local_command_too()
test_a_heard_or_armed_exchange_is_kept_but_never_exported()
test_a_run_remembers_its_session_origin()
test_work_exchanges_are_left_out_of_the_file_not_the_history()
test_the_file_is_written_after_the_lock_is_released()
test_no_exchange_no_file_for_ignored_and_test_runs()
test_a_failure_is_logged_once_per_kind_and_never_raised()
test_concurrent_writers_leave_a_whole_file()
print("ok: the conversation export for iris-judge")
