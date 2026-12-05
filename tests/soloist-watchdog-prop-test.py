#!/usr/bin/env python3
"""Property of deploy/voice/soloist/soloist-watchdog.sh over generated sequences of runs.

Each run has a service state (active or not, started long ago or just now), a status answer
(healthy, logged out, error exit, no answer in time), a restart threshold and maybe --dry-run.
A small model of the documented rule predicts the restarts and the failure count after every
run: nothing is checked while the service is inactive (the count is cleared) or inside the
grace period (the count is left alone), a healthy check clears the count, N failed checks in a
row restart, --dry-run restarts nothing and never changes the count. The stub `timeout`
answers 124 at once, so no run sleeps. Run: python3 -I tests/soloist-watchdog-prop-test.py
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tests")]
from prop import forall

SCRIPT = ROOT / "deploy/voice/soloist/soloist-watchdog.sh"
SOLOIST = """#!/usr/bin/env bash
[ "$1 $2" = "ctl status" ] || exit 2
case "$SOLOIST_STATE" in
  ok) printf 'soloist: running (pid 1)\\n  logged in: yes\\n' ;;
  loggedout) printf 'soloist: running (pid 1)\\n  logged in: no\\n' ;;
  error) echo "soloist: not running" >&2; exit 1 ;;
esac
"""
TIMEOUT = """#!/usr/bin/env bash
[ "$SOLOIST_STATE" = hang ] && exit 124
shift
exec "$@"
"""
SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >>"$CALLS"
case "$*" in
  *is-active*) [ "$SOLOIST_ACTIVE" = 1 ] ;;
  *ActiveEnterTimestamp*) echo "@$SOLOIST_SINCE" ;;
  *) exit 0 ;;
esac
"""
GRACE = 90


def gen_runs(rng):
    needed = rng.choice((1, 2, 2, 3))
    runs = [
        {
            "active": rng.random() < 0.85,
            "fresh": rng.random() < 0.15,
            "state": rng.choice(("ok", "ok", "loggedout", "error", "hang")),
            "dry": rng.random() < 0.15,
        }
        for _ in range(rng.randrange(3, 9))
    ]
    return needed, runs


def model_step(run, count, needed):
    """The documented rule for one run: (failure count after it, whether it restarts)."""
    if not run["active"]:
        return (count if run["dry"] else 0), False
    if run["fresh"]:
        return count, False
    if run["state"] == "ok":
        return (count if run["dry"] else 0), False
    if count + 1 < needed:
        return (count if run["dry"] else count + 1), False
    return (count if run["dry"] else 0), not run["dry"]


def lay_out(root, needed):
    """The stub commands and the environment of one scenario."""
    stubs = root / "stubs"
    stubs.mkdir()
    for name, text in (
        ("soloist", SOLOIST),
        ("timeout", TIMEOUT),
        ("systemctl", SYSTEMCTL),
    ):
        (stubs / name).write_text(text)
        (stubs / name).chmod(0o755)
    return {
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "HOME": str(root / "home"),
        "XDG_STATE_HOME": str(root / "state"),
        "SOLOIST_BIN": str(stubs / "soloist"),
        "SOLOIST_WATCHDOG_FAILS": str(needed),
        "SOLOIST_WATCHDOG_GRACE_S": str(GRACE),
        "CALLS": str(root / "calls"),
    }


REASONS = {"hang": "no answer", "error": "exited 1", "loggedout": "not logged in"}


def run_once(run, env, calls):
    calls.write_text("")
    since = int(time.time()) - (5 if run["fresh"] else 3600)
    run_env = {
        **env,
        "SOLOIST_ACTIVE": "1" if run["active"] else "0",
        "SOLOIST_SINCE": str(since),
        "SOLOIST_STATE": run["state"],
    }
    argv = [str(SCRIPT), *(["--dry-run"] if run["dry"] else [])]
    done = subprocess.run(
        argv, env=run_env, capture_output=True, text=True, timeout=30, check=False
    )
    return done, calls.read_text().count("restart soloist.service")


def check_runs(case):
    needed, runs = case
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        env = lay_out(root, needed)
        calls, count_file = root / "calls", root / "state/iris/soloist-watchdog-fails"
        count = 0
        for number, run in enumerate(runs):
            done, restarted = run_once(run, env, calls)
            assert done.returncode == 0, (number, done.stderr)
            count, want_restart = model_step(run, count, needed)
            if run["active"] and not run["fresh"] and run["state"] != "ok":
                phrase = REASONS[run["state"]]
                assert phrase in done.stdout, (
                    f"run {number}: the reason {phrase!r} is not named: {done.stdout!r}"
                )
            assert restarted == (1 if want_restart else 0), (
                f"run {number} {run}: restarts {restarted}, model {want_restart}"
            )
            got = int(count_file.read_text()) if count_file.exists() else 0
            assert got == count, f"run {number} {run}: count {got}, model {count}"


class SoloistWatchdogTest(unittest.TestCase):
    def test_restarts_and_the_failure_count_follow_the_documented_rule(self):
        """For every run sequence, threshold and dry-run mix: restarts and count match the model."""
        forall(gen_runs, check_runs, cases=20)


if __name__ == "__main__":
    unittest.main()
