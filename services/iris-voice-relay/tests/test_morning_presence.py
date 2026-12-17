"""Run: python3 -I services/iris-voice-relay/tests/test_morning_presence.py (from the repo root).

The morning brief while the owner is away: iris_morning.py reads presence.json (written by
iris-presence). Away and fresh: the brief goes to Matrix through iris-matrix-send and nothing
is written to the spool. Home, unknown, no file, a broken file or a stale "away": the
brief is spoken as before. No network, no Matrix: the post is a stub script or a fake.
"""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from speaker_guard import guard_speaker

guard_speaker()  # a stub iris-matrix-send, a temporary IRIS_DATA_DIR

HERE = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("iris_morning", HERE / "iris_morning.py")
morning = importlib.util.module_from_spec(spec)
spec.loader.exec_module(morning)
morning.iris_weather.forecast = lambda **kw: None  # no weather, no network

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


def sandbox():
    tmp = pathlib.Path(tempfile.mkdtemp())
    os.environ["IRIS_DATA_DIR"] = str(tmp)
    return tmp


def write_presence(tmp, state, checked=None):
    data = {"state": state, "checked": time.time() if checked is None else checked}
    (tmp / "presence.json").write_text(json.dumps(data))


def spooled(tmp):
    spool = tmp / "voice-spool"
    return sorted(p.name for p in spool.iterdir()) if spool.exists() else []


def recording_matrix(tmp, exit_code=0):
    """A stub iris-matrix-send that logs its arguments one per line; returns its log path."""
    log = tmp / "matrix.log"
    script = tmp / "send"
    # The arguments one per line, then the text, which arrives on stdin (never in argv).
    script.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\ncat >> {log}\nexit {exit_code}\n'
    )
    script.chmod(0o755)
    os.environ["IRIS_MATRIX_SEND"] = str(script)
    return log


def test_presence_state():
    tmp = sandbox()
    check(morning.presence_state() == "unknown", "no file")
    (tmp / "presence.json").write_text("{broken")
    check(morning.presence_state() == "unknown", "broken file")
    (tmp / "presence.json").write_text(json.dumps({"state": "away"}))
    check(morning.presence_state() == "unknown", "no checked time")
    for state in ("home", "away", "unknown"):
        write_presence(tmp, state)
        check(morning.presence_state() == state, f"fresh {state}")
    write_presence(tmp, "mystery")
    check(morning.presence_state() == "unknown", "unrecognised state")
    old = time.time() - morning.PRESENCE_STALE_S - 60
    write_presence(tmp, "away", checked=old)
    check(morning.presence_state() == "unknown", "stale away is not believed")
    write_presence(tmp, "home", checked=old)
    check(morning.presence_state() == "home", "a stale home is still home")


def test_away_posts_to_matrix_and_speaks_nothing():
    tmp = sandbox()
    log = recording_matrix(tmp)
    write_presence(tmp, "away")
    rc = morning.main(["--date", "2026-10-22"])
    sent = log.read_text().splitlines() if log.exists() else []
    check(rc == 0, f"rc {rc}")
    check(spooled(tmp) == [], f"spool must stay empty: {spooled(tmp)}")
    check(sent[:3] == ["-q", "--to", "push"], f"owner target defaults to push: {sent}")
    check(sent[3:5] == ["--text-only", "-"], f"posted as plain text: {sent}")
    check(
        sent[-1].startswith("Good morning. It is Thursday, the 22nd"), f"text: {sent}"
    )
    (tmp / "voice-notes-room").write_text("!room:example.org\n")
    morning.main(["--date", "2026-10-22"])
    check(
        log.read_text().splitlines()[2] == "push",
        "push stays push even with a voice notes room",
    )
    os.environ["IRIS_OWNER_TARGET"] = "matrix"
    try:
        morning.main(["--date", "2026-10-22"])
        check(
            log.read_text().splitlines()[2] == "matrix:!room:example.org",
            "IRIS_OWNER_TARGET=matrix: the voice notes room",
        )
        (tmp / "voice-notes-room").unlink()
        morning.main(["--date", "2026-10-22"])
        check(
            log.read_text().splitlines()[2] == "matrix",
            "IRIS_OWNER_TARGET=matrix without a room file: the home room",
        )
    finally:
        del os.environ["IRIS_OWNER_TARGET"]


def test_away_with_a_failed_post_fails_and_still_speaks_nothing():
    tmp = sandbox()
    recording_matrix(tmp, exit_code=3)
    write_presence(tmp, "away")
    rc = morning.main(["--date", "2026-10-22"])
    check(rc == 1, f"rc {rc}")
    check(spooled(tmp) == [], "spool must stay empty")


def test_home_and_unknown_speak_as_before():
    for state in ("home", "unknown", None):
        tmp = sandbox()
        log = recording_matrix(tmp)
        if state:
            write_presence(tmp, state)
        rc = morning.main(["--date", "2026-10-22"])
        names = spooled(tmp)
        check(rc == 0 and len(names) == 1, f"{state}: {names}")
        check(not log.exists(), f"{state}: nothing is posted by the brief itself")
        text = json.loads((tmp / "voice-spool" / names[0]).read_text())["announce"]
        check(text.startswith("Good morning. It is Thursday"), f"{state}: {text}")


def test_stale_away_speaks():
    tmp = sandbox()
    recording_matrix(tmp)
    write_presence(tmp, "away", checked=time.time() - morning.PRESENCE_STALE_S - 60)
    morning.main(["--date", "2026-10-22"])
    check(len(spooled(tmp)) == 1, "a dead timer must not silence the brief")


def test_dry_run_while_away_writes_and_posts_nothing():
    tmp = sandbox()
    log = recording_matrix(tmp)
    write_presence(tmp, "away")
    rc = morning.main(["--dry-run", "--date", "2026-10-22"])
    check(rc == 0 and spooled(tmp) == [] and not log.exists(), "dry run")


test_presence_state()
test_away_posts_to_matrix_and_speaks_nothing()
test_away_with_a_failed_post_fails_and_still_speaks_nothing()
test_home_and_unknown_speak_as_before()
test_stale_away_speaks()
test_dry_run_while_away_writes_and_posts_nothing()
if failures:
    sys.exit("FAIL: " + "; FAIL: ".join(failures))
print("ok: the morning brief while away (Matrix only), home and unknown unchanged")
