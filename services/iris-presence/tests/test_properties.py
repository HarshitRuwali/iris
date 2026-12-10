"""Properties of iris-presence: the voice signal is the newest of every source that hears him.

Run: python3 -I services/iris-presence/tests/test_properties.py (prop.py explains the seed).
The journal is a fake `_run`, the corpus index a file in a temporary directory.
"""

import importlib.util
import json
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall

spec = importlib.util.spec_from_file_location(
    "iris_presence", HERE.parent / "iris_presence.py"
)
presence = importlib.util.module_from_spec(spec)
sys.modules["iris_presence"] = presence
spec.loader.exec_module(presence)

JUNK = (
    "not a stamp line",
    "",
    "  1795756085.5 indented stamp",
    "x 1795756085.5 mid-line stamp",
    "12345 no fraction",
    "-- Boot 0a1b --",
)
MESSAGES = (
    "box python3[2]: 10:40:12 session (23 chars)",
    "box python3[2]: 10:40:13 local pause (54 ms)",
    "box python3[2]: said hello",
    "box iris-listen[3]: heard noise",
)


def gen_sources(rng):
    stamps = sorted(
        round(rng.uniform(1.79e9, 1.8e9), 6) for _ in range(rng.randrange(0, 6))
    )
    journal = []
    for stamp in stamps:
        journal.append(f"{stamp:.6f} {rng.choice(MESSAGES)}")
        if rng.random() < 0.4:
            journal.append(rng.choice(JUNK))
    if rng.random() < 0.3:
        journal.insert(rng.randrange(len(journal) + 1), rng.choice(JUNK))
    ms = sorted(rng.randrange(10**12, 2 * 10**12) for _ in range(rng.randrange(0, 5)))
    index = []
    for value in ms:
        index.append(json.dumps({"ms": value, "s": 4.2}))
        if rng.random() < 0.2:
            index.append(rng.choice(("{broken", "[]", '{"x": 1}', "")))
    return {
        "journal": journal,
        "code": rng.choice((0, 0, 0, 1, None)),
        "index": index if rng.random() < 0.9 else None,
    }


def index_ms(line):
    """The `ms` of one index line as seconds, or None for a line that is not a record."""
    try:
        return float(json.loads(line)["ms"]) / 1000
    except (ValueError, KeyError, TypeError):
        return None


def expected(case):
    times = []
    if case["code"] == 0:
        for line in case["journal"]:
            found = re.match(r"^(\d+\.\d+) ", line)
            if found:
                times.append(float(found.group(1)))
    if case["index"] is not None:
        newest = [ms for ms in map(index_ms, reversed(case["index"])) if ms is not None]
        times += newest[:1]
    return max(times) if times else None


def check_last_voice(case):
    with tempfile.TemporaryDirectory() as tmp:
        index = pathlib.Path(tmp) / "index.jsonl"
        if case["index"] is not None:
            index.write_text("\n".join(case["index"]) + "\n")
        cfg = presence.Config(
            {"IRIS_DATA_DIR": tmp, "IRIS_PRESENCE_CORPUS_INDEX": str(index)}, home=tmp
        )
        system = presence.System(cfg)
        calls = []

        def run(argv, timeout, stdin=None):
            calls.append(argv)
            return case["code"], "\n".join(case["journal"]) + "\n"

        with (
            mock.patch.object(system, "_run", run),
            mock.patch.object(presence, "log", lambda *_: None),
        ):
            got = system.last_voice()
        want = expected(case)
        assert got == want, f"last_voice {got}, newest of the sources {want}"
        argv = calls[0]
        units = [argv[i + 1] for i, word in enumerate(argv) if word == "-u"]
        assert units == ["iris-voice-relay"] and "--user" in argv, argv
        pattern = argv[argv.index("-g") + 1]
        assert re.search(pattern, "x local pause (54 ms)") and re.search(
            pattern, "x session (23 chars)"
        )
        # not a name wake the relay may have dropped, not a skipped or test session
        for other in (
            "SHADOW name wake kws=yes",
            "heard noise",
            "local pause 54 ms",
            "session skipped (filler only, 1 words)",
            "test session",
        ):
            assert not re.search(pattern, other), other


class LastVoiceTest(unittest.TestCase):
    def test_the_voice_signal_is_the_newest_of_the_corpus_and_the_journal(self):
        """For every index and journal: newest source wins, junk and a failed journal are ignored."""
        forall(gen_sources, check_last_voice, cases=300)


if __name__ == "__main__":
    unittest.main()
