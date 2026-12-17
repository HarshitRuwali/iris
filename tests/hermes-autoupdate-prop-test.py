#!/usr/bin/env python3
"""Properties of the report delivery in deploy/fleet/hermes-autoupdate/hermes-autoupdate.

The delivery functions are cut out of the script (from its "delivery" section to the
--send-test block) and run in bash against stub commands in a throwaway HOME: a stub
iris-matrix-send (ping answers scripted, sends logged), a stub hermes that records any
`send`, and a stub sleep that returns at once. For every scenario of ping outcomes, send
exit status, report text and earlier unsent report the rules hold: never `hermes send`,
exit 0 only when the report went out, 4 when not, and a report that did not go out is kept
in a private file that the next successful run removes. No real sleep, no Matrix, no
gateway. Run: python3 -I tests/hermes-autoupdate-prop-test.py
"""

import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tests")]
from prop import forall

SCRIPT = ROOT / "deploy/fleet/hermes-autoupdate/hermes-autoupdate"


def delivery_source():
    """The shell text of log, oneline and the delivery section (up to the --send-test block)."""
    text = SCRIPT.read_text()
    helpers = re.search(r"^log\(\) \{.*?^\}\n", text, re.DOTALL | re.MULTILINE).group(0)
    oneline = re.search(r"^oneline\(\).*$", text, re.MULTILINE).group(0)
    start = text.index(
        "# ---------------------------------------------------------------- delivery"
    )
    end = text.index("if ((SEND_TEST)); then")
    return f"{helpers}\n{oneline}\n{text[start:end]}"


HARNESS = r"""
set -u
HOST=testhost ROLE=worker
OWNER_TARGET=$OWNER DRY_RUN=$DRY NOTIFY=$NOTIFY SEND_TEST=$SENDTEST LOGFILE="$T/run.log"
PING_WAIT_SECONDS=$WAIT PING_INTERVAL_SECONDS=1
STATE_DIR="$T/state" UNSENT_FILE="$T/state/unsent-report.txt" EXIT_UNSENT=4
source "$T/delivery.sh"
deliver "$REPORT"
echo "rc=$?"
"""

CLIENT = r"""#!/usr/bin/env bash
dir=$CALLS
mkdir -p "$dir"
if [[ ${1:-} == --ping ]]; then
  n=$(($(cat "$dir/pings" 2>/dev/null || echo 0) + 1))
  echo "$n" >"$dir/pings"
  seq=$(cat "$dir/ping.seq")
  word=$(printf '%s\n' $seq | sed -n "${n}p")
  [[ -z $word ]] && word=$(printf '%s\n' $seq | tail -n 1)
  [[ $word == ok ]] && exit 0
  echo "not ready" >&2
  exit 1
fi
n=$(($(cat "$dir/sends" 2>/dev/null || echo 0) + 1))
echo "$n" >"$dir/sends"
printf '%s\n' "$*" >"$dir/send.$n.args"
cat >"$dir/send.$n.stdin"
code=$(cat "$dir/send.rc")
((code != 0)) && echo "send refused" >&2
exit "$code"
"""

HERMES = '#!/usr/bin/env bash\necho "hermes $*" >>"$CALLS/hermes.log"\nexit 1\n'
SLEEP = '#!/usr/bin/env bash\necho "$*" >>"$CALLS/sleeps"\nexit 0\n'

REPORTS = (
    "report body",
    "-dash first\nsecond line",
    "MEDIA:/etc/hostname\nline",
    "tab\there",
    "Ünïcode ✓ line",
    "x" * 3000,
)
PRIOR = ("none", "none", "unsent")


def gen_case(rng):
    return {
        "mode": rng.choice(("matrix", "matrix", "matrix", "none", "dry")),
        "send_test": rng.random() < 0.2,
        "client": rng.choice(("path", "path", "path", "local", "absent")),
        "owner": rng.choice(("matrix", "push", "telegram:42", "matrix")),
        "pings": [rng.choice(("ok", "fail")) for _ in range(rng.randrange(1, 5))],
        "wait": rng.choice((0, 1, 3, 6)),
        "send_rc": rng.choice((0, 0, 0, 1, 2, 3)),
        "report": rng.choice(REPORTS),
        "prior": rng.choice(PRIOR),
    }


def write_exe(path, text):
    path.write_text(text)
    path.chmod(0o755)


TOOLS = (
    "bash",
    "timeout",
    "date",
    "sed",
    "tr",
    "cut",
    "mkdir",
    "chmod",
    "cat",
    "head",
    "printf",
    "rm",
    "dirname",
    "tail",
    "seq",
    "hostname",
    "id",
)


def build(case, t):
    """Lay out the stub commands, the home and the scripted answers of one scenario."""
    (t / "bin").mkdir()
    (t / "home/.local/bin").mkdir(parents=True)
    (t / "calls").mkdir()
    (t / "delivery.sh").write_text(delivery_source())
    (t / "calls/ping.seq").write_text(" ".join(case["pings"]))
    (t / "calls/send.rc").write_text(str(case["send_rc"]))
    client_dir = {"path": t / "bin", "local": t / "home/.local/bin"}.get(case["client"])
    if client_dir:
        write_exe(client_dir / "iris-matrix-send", CLIENT)
    write_exe(t / "bin/hermes", HERMES)
    write_exe(t / "bin/sleep", SLEEP)
    for tool in TOOLS:
        found = shutil.which(tool)
        if found:
            (t / "bin" / tool).symlink_to(found)
    if case["prior"] == "unsent":
        (t / "state").mkdir()
        (t / "state/unsent-report.txt").write_text(
            "hermes-autoupdate report not sent, 2026-01-01T00:00:00Z\nreason: old\n\nold report\n"
        )


def run_case(case, t):
    env = {
        "PATH": str(t / "bin"),
        "HOME": str(t / "home"),
        "T": str(t),
        "CALLS": str(t / "calls"),
        "XDG_RUNTIME_DIR": str(t / "run"),
        "DRY": "1" if case["mode"] == "dry" else "0",
        "NOTIFY": "none" if case["mode"] == "none" else "matrix",
        "SENDTEST": "1" if case["send_test"] else "0",
        "WAIT": str(case["wait"]),
        "OWNER": case["owner"],
        "REPORT": case["report"],
    }
    return subprocess.run(
        ["bash", "-c", HARNESS],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def assert_delivery(case):
    with tempfile.TemporaryDirectory() as tmp:
        t = pathlib.Path(tmp)
        build(case, t)
        check_outcome(case, t, run_case(case, t))


def read_calls(t):
    calls = t / "calls"
    sleeps = (
        (calls / "sleeps").read_text().split() if (calls / "sleeps").exists() else []
    )
    return calls, sleeps


def check_quiet(case, calls, rc, done):
    """--dry-run and --notify none print the report and never touch the client."""
    assert rc == 0 and not (calls / "pings").exists() and not (calls / "sends").exists()
    assert case["report"].split("\n")[0] in done.stdout


def check_never_ready(case, calls, sleeps, rc, attempts):
    assert rc == 4, f"report not sent but exit {rc}"
    assert not (calls / "sends").exists(), "sent although the outbox never answered"
    if case["client"] != "absent":
        assert int((calls / "pings").read_text()) == attempts, (
            "gave up before the wait ended"
        )
        assert len(sleeps) == attempts - 1


def check_ready(case, calls, sleeps, rc, ready_at):
    assert int((calls / "pings").read_text()) == ready_at, (
        "kept pinging after a ready answer"
    )
    assert len(sleeps) == ready_at - 1
    first = calls / "send.1.args"
    if case["send_test"] or case["prior"] == "none":
        assert first.read_text().strip() == f"-q -t {case['owner']} --text-only -"
        assert (calls / "send.1.stdin").read_text() == case["report"] + "\n"
    assert rc == (0 if case["send_rc"] == 0 else 4), (rc, case["send_rc"])
    if case["send_rc"] != 0:
        # exit 2 on `-t push` (an old client) is retried once with `-t matrix`, nothing else is
        retried = case["owner"] != "matrix" and case["send_rc"] == 2
        assert int((calls / "sends").read_text()) == (2 if retried else 1), "retry rule"
        if retried:
            assert (calls / "send.2.args").read_text().strip() == (
                "-q -t matrix --text-only -"
            )


def check_unsent_file(case, t, calls, rc, done):
    unsent = t / "state/unsent-report.txt"
    if rc == 4 and not case["send_test"]:
        assert unsent.exists(), "an unsent report was not kept"
        assert stat.S_IMODE(unsent.stat().st_mode) == 0o600
        assert stat.S_IMODE(unsent.parent.stat().st_mode) == 0o700
        assert case["report"] in unsent.read_text() and "NOT sent" in done.stdout
    if rc == 4 and case["send_test"]:
        assert not unsent.exists() or case["prior"] == "unsent"
    if rc == 0 and not case["send_test"]:
        assert not unsent.exists(), (
            "the earlier unsent report was not cleared after a send"
        )
        if case["prior"] == "unsent":
            assert "an earlier report" in (calls / "send.2.stdin").read_text()


def check_outcome(case, t, done):
    calls, sleeps = read_calls(t)
    rc = int(re.search(r"^rc=(\d+)$", done.stdout, re.MULTILINE).group(1))
    assert not (calls / "hermes.log").exists(), "the report went through hermes"
    if case["mode"] in ("none", "dry"):
        return check_quiet(case, calls, rc, done)
    attempts, pings = case["wait"] + 1, case["pings"]
    ready_at = next(
        (i + 1 for i in range(attempts) if pings[min(i, len(pings) - 1)] == "ok"), None
    )
    if case["client"] == "absent" or ready_at is None:
        check_never_ready(case, calls, sleeps, rc, attempts)
    else:
        check_ready(case, calls, sleeps, rc, ready_at)
    return check_unsent_file(case, t, calls, rc, done)


class DeliveryTest(unittest.TestCase):
    def test_a_report_is_never_sent_with_hermes_and_is_kept_when_it_cannot_go_out(self):
        """For every ping script, send status, report and earlier file: exit 0/4 and files follow the rules."""
        forall(gen_case, assert_delivery, cases=400)


if __name__ == "__main__":
    unittest.main()
