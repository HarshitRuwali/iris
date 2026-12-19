"""Feeds spool files through the Python relay's real `take_job` and prints what it did.

Run by libs/iris-spool/tests/python_parity.rs, never by hand against the live system:

    python3 -I take_job_probe.py <the relay's folder>

Stdin holds one JSON object per line, {"id": <n>, "hex": "<the file's bytes in hex>"}. For each
one the probe writes the bytes as `<ms>.json` into a temporary spool, calls `Relay.take_job` on
it with `on_session`, `take_announcement` and `say_failure` replaced by recorders, and prints
one JSON line: what the relay handed `on_session` (or the announcement it saw, or that it
failed), and where the file ended up. The relay loads under the repository's speaker guard (stub
players, no Hermes, a temporary data directory), so nothing here can reach the desk speaker, the
room, the player or the real state directory. Standard library only.
"""

import importlib.util
import json
import pathlib
import sys
import tempfile

RELAY = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(RELAY / "tests"))
from speaker_guard import guard_speaker

guard_speaker()  # before the relay loads: it reads its settings at import


def load():
    spec = importlib.util.spec_from_file_location(
        "iris_voice_relay", RELAY / "iris_voice_relay.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


relay_module = load()
relay_module.log = lambda msg: None
TMP = pathlib.Path(tempfile.mkdtemp(prefix="iris-spool-probe-"))
relay_module.SPOOL, relay_module.NOTES = TMP / "spool", TMP / "notes"
relay_module.SPOOL.mkdir()
relay_module.NOTES.mkdir()


class Seen:
    """What the stubbed relay methods were handed for one file."""

    def __init__(self):
        self.session = None
        self.announce = None
        self.failure = None
        self.lone_surrogate = False


def run_case(case_id, raw):
    seen = Seen()
    relay = relay_module.Relay()

    def on_session(
        text, wav, test=False, origin="wake", note=None, bare=False, listened=None
    ):
        listened = listened or relay_module.Listened()
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            # a lone surrogate: Python holds it, a JSON reader in Rust refuses it
            seen.lone_surrogate = True
            text = None
        seen.session = {
            "text": text,
            "test": test,
            "origin": origin,
            "bare": bare,
            "heard_ms": listened.heard_ms,
            "intent": listened.intent,
            "early": listened.early,
            "weak": listened.weak,
            "busy": listened.busy,
            "name_at": listened.name_at,
            "judged": listened.judged,
            "judge_mode": listened.judge_mode,
        }

    def take_announcement(j, data):
        problem = relay_module.announce_problem(data["announce"])
        text = data["announce"]
        seen.announce = {
            "problem": problem,
            "chars": len(text.strip()) if isinstance(text, str) else 0,
            "test": bool(data.get("test")),
        }
        j.unlink(missing_ok=True)

    def say_failure(error):
        seen.failure = type(error).__name__

    relay.on_session = on_session
    relay.take_announcement = take_announcement
    relay.say_failure = say_failure
    name = f"{1_700_000_000_000 + case_id}.json"
    path = relay_module.SPOOL / name
    path.write_bytes(raw)
    relay.take_job(path)
    moved = (relay_module.NOTES / name).exists()
    bad = (relay_module.NOTES / (name + ".bad")).exists()
    for folder in (relay_module.SPOOL, relay_module.NOTES):
        for leftover in folder.iterdir():
            leftover.unlink()
    if seen.announce is not None:
        outcome = "announce"
    elif seen.session is not None:
        outcome = "session"
    else:
        outcome = "failed"
    return {
        "id": case_id,
        "outcome": outcome,
        "moved": moved,
        "bad": bad,
        "failure": seen.failure,
        "lone_surrogate": seen.lone_surrogate,
        "session": seen.session,
        "announce": seen.announce,
    }


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    case = json.loads(line)
    result = run_case(case["id"], bytes.fromhex(case["hex"]))
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
sys.stdout.flush()
