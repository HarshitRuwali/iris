#!/usr/bin/env python3
"""Tests for tools/asr-bench/bench.py. Standard library only; no recordings are used: the
WAVs are generated silence and the transcripts are hand-written.

    python3 -I tools/asr-bench/test_bench.py

The wake-rule checks build the listener's library with rustc; without rustc they are
skipped and say so."""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import wave
from pathlib import Path
from types import MappingProxyType

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bench

HAVE_RUSTC = shutil.which("rustc") is not None
ROOT = Path(tempfile.mkdtemp(prefix="asr-bench-test-"))


def tearDownModule():
    shutil.rmtree(ROOT, ignore_errors=True)


def silent_wav(path, secs):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * int(secs * 16000))


def quiet(fn, *a):
    """Run `fn(*a)` with stdout captured; return (exit status, output)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn(*a)
    return rc, buf.getvalue()


class Text(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(
            bench.normalize("What's the time? It's 10:15!"),
            ["what", "is", "the", "time", "it", "is", "ten", "fifteen"],
        )
        self.assertEqual(
            bench.normalize("Set volume to 40%."),
            ["set", "volume", "to", "forty", "percent"],
        )
        self.assertEqual(bench.normalize("Okay, Iris’s lamp"), ["ok", "iris's", "lamp"])
        self.assertEqual(bench.normalize(""), [])

    def test_numbers(self):
        self.assertEqual(bench.number_words(0), "zero")
        self.assertEqual(bench.number_words(21), "twenty one")
        self.assertEqual(bench.number_words(305), "three hundred five")
        self.assertEqual(bench.number_words(2026), "two thousand twenty six")

    def test_distance(self):
        self.assertEqual(
            bench.edit_distance(["pause", "the", "songs"], ["or", "the", "songs"]), 1
        )
        self.assertEqual(bench.distance([], []), 0.0)
        self.assertEqual(bench.distance(["a"], []), 1.0)


class Consensus(unittest.TestCase):
    def test_agree(self):
        label, tier = bench.consensus(
            ["Pause the songs.", "pause the songs", "Pause the song."]
        )
        self.assertEqual((label, tier), (["pause", "the", "songs"], "agree"))

    def test_close_and_disputed(self):
        _, tier = bench.consensus(
            ["turn off the lamp", "turn off the lamb", "turn off the lamp now"]
        )
        self.assertEqual(tier, "close")
        _, tier = bench.consensus(["position songs", "was all", "pause the songs"])
        self.assertEqual(tier, "disputed")

    def test_silence_majority(self):
        self.assertEqual(bench.consensus(["", "", "thank you"]), ([], "agree"))

    def test_leave_out(self):
        hyps = {
            "a": {"x": {"text": "turn off the lamp"}},
            "b": {"x": {"text": "turn off the lamp"}},
            "c": {"x": {"text": "turn out the"}},
        }
        full = bench.silver_labels(hyps, ["a", "b", "c"])
        self.assertEqual(full["x"], (["turn", "off", "the", "lamp"], "agree"))
        # c is never its own reference
        loo = bench.silver_labels(hyps, ["a", "b", "c"], exclude="c")
        self.assertEqual(loo["x"][0], ["turn", "off", "the", "lamp"])
        loo_a = bench.silver_labels(hyps, ["a", "b", "c"], exclude="a")
        self.assertEqual(loo_a["x"][1], "disputed")


class Files(unittest.TestCase):
    def test_private_dir_refuses_repo(self):
        with self.assertRaises(bench.BenchError):
            bench.private_dir(bench.REPO / "tools" / "out")

    def test_private_dir_mode(self):
        p = bench.private_dir(ROOT / "priv")
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700)
        bench.write_jsonl(p / "x.jsonl", [{"a": 1}])
        self.assertEqual(stat.S_IMODE((p / "x.jsonl").stat().st_mode), 0o600)
        self.assertEqual(bench.read_jsonl(p / "x.jsonl"), [{"a": 1}])

    def test_bad_jsonl_names_line(self):
        p = ROOT / "bad.jsonl"
        p.write_text('{"a": 1}\nnot json\n')
        with self.assertRaisesRegex(bench.BenchError, "bad.jsonl:2"):
            bench.read_jsonl(p)

    def test_allocate_spreads(self):
        import random

        picked = bench.allocate(
            {"a": list(range(2)), "b": list(range(50)), "c": []}, 10, random.Random(1)
        )
        groups = [g for g, _ in picked]
        self.assertEqual(len(picked), 10)
        self.assertEqual(groups.count("a"), 2)  # small group gives its share away
        self.assertEqual(groups.count("b"), 8)

    def test_cpu_counts_children(self):
        busy = "import time\nt = time.process_time()\nwhile time.process_time() - t < 0.5: pass\n"
        child = f"{sys.executable} -c '{busy}'; sleep 5"
        p = subprocess.Popen(["sh", "-c", child])  # the work runs in a grandchild
        try:
            deadline = time.monotonic() + 5
            while bench.cpu_seconds(p.pid) < 0.4 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(bench.cpu_seconds(p.pid), 0.4)
        finally:
            p.kill()
            p.wait()

    def test_padded(self):
        self.assertEqual(
            bench.padded(b"\1\0", 0.001), b"\0\0" * 16 + b"\1\0" + b"\0\0" * 16
        )


FAKE = textwrap.dedent(
    """
    import sys
    out, inp = sys.stdout, sys.stdin.buffer
    out.write("READY fake\\n"); out.flush()
    while True:
        h = inp.readline()
        if not h:
            break
        n = int(h)
        inp.read(n)
        out.write("noise line\\n")
        out.write("TEXT samples %d\\n" % (n // 2)); out.flush()
    """
)


@unittest.skipUnless(
    HAVE_RUSTC, "rustc not found: the wake rule is built from the listener"
)
class EndToEnd(unittest.TestCase):
    """sample, decode with a fake recogniser, then silver and score on hand-written text."""

    @classmethod
    def setUpClass(cls):
        cls.data = ROOT / "data"
        vs = cls.data / "voice-samples"
        index = [
            ("1-command.wav", "command", "Pause the songs.", 1.0),
            ("2-command.wav", "command", "turn off the lamp", 2.0),
            ("3-wake.wav", "wake", "Iris, what time is it?", 2.0),
            ("4-wake.wav", "wake", "It is", 1.2),
        ]
        for name, _, _, secs in index:
            silent_wav(vs / name, secs)
        (vs / "index.jsonl").write_text(
            "".join(
                json.dumps({"file": n, "kind": k, "text": t}) + "\n"
                for n, k, t, _ in index
            )
        )
        silent_wav(cls.data / "wake-misses" / "5-miss.wav", 1.5)
        silent_wav(cls.data / "voiceprint" / "free-seg" / "clips" / "6.wav", 3.0)
        cls.out = ROOT / "out"
        rc, cls.sample_out = quiet(
            bench.main, ["sample", "--out", str(cls.out), "--data", str(cls.data)]
        )
        assert rc == 0, cls.sample_out
        cls.rows = bench.read_jsonl(cls.out / "manifest.jsonl")

    def test_sample(self):
        strata = sorted(r["stratum"] for r in self.rows)
        # "turn off the lamp" is a local intent since the lamp commands landed
        want = [
            "command-mid-intent",
            "command-short-intent",
            "miss",
            "take-free",
            "wake-name",
            "wake-weak",
        ]
        self.assertEqual(strata, want)
        self.assertEqual(len({r["id"] for r in self.rows}), len(self.rows))

    def test_decode_protocol(self):
        fake = ROOT / "fake.py"
        fake.write_text(FAKE)
        rc, out = quiet(
            bench.main,
            [
                "decode",
                "--out",
                str(self.out),
                "--name",
                "fake",
                "--pad",
                "0.5",
                "--nice",
                "0",
                "--",
                sys.executable,
                "-I",
                str(fake),
            ],
        )
        self.assertEqual(rc, 0, out)
        hyps = {h["id"]: h for h in bench.read_jsonl(self.out / "hyp" / "fake.jsonl")}
        for r in self.rows:
            want = round(r["secs"] * 16000) + 2 * 8000
            self.assertEqual(hyps[r["id"]]["text"], f"samples {want}")
            self.assertGreaterEqual(hyps[r["id"]]["secs"], 0)
        meta = bench.read_jsonl(self.out / "hyp" / "fake.meta.jsonl")[0]
        self.assertEqual(meta["ready"], "READY fake")

    def test_wake_rule_is_the_listeners(self):
        exe = bench.build_wake_rule(self.out / ".build")
        got = bench.wake_rule(
            exe,
            [
                "Iris, what time is it?",
                "It is",
                "pause the songs",
                "so basically Iris is great",
                "Friday, stop",
            ],
        )
        self.assertEqual(got[0], (True, "name", "what time is it?"))
        self.assertEqual(got[1], (True, "weak", ""))
        self.assertEqual(got[2], (False, "", ""))
        self.assertEqual(got[3][:2], (True, "name"))  # the name anywhere wakes
        self.assertEqual(got[4], (True, "name", "stop"))

    def test_intent_uses_the_command_after_the_wake(self):
        exe = bench.build_wake_rule(self.out / ".build")
        match = bench.load_matcher(bench.DEFAULT_INTENTS)
        text = "It is, pause the music."  # a slow "Iris": only the wake rule strips it
        wake = bench.wake_rule(exe, [text])[0]
        self.assertIsNone(match(text))
        self.assertEqual(match(bench.command_text(text, wake)).name, "pause")

    def write_hyps(self, name, texts):
        rows = [
            {
                "id": r["id"],
                "text": texts.get(r["rel"].split("/")[-1], ""),
                "secs": 0.1,
                "cpu": 0.1,
            }
            for r in self.rows
        ]
        (self.out / "hyp").mkdir(mode=0o700, exist_ok=True)
        bench.write_jsonl(self.out / "hyp" / f"{name}.jsonl", rows)

    TRUTH = MappingProxyType(
        {
            "1-command.wav": "Pause the songs.",
            "2-command.wav": "Turn off the lamp.",
            "3-wake.wav": "Iris, what time is it?",
            "4-wake.wav": "Iris.",
            "5-miss.wav": "Iris.",
            "6.wav": "",
        }
    )
    BAD = MappingProxyType(
        {
            "1-command.wav": "Or the songs.",  # loses the pause intent
            "2-command.wav": "Turn off the land.",  # loses a command word
            "3-wake.wav": "What time is it?",  # misses the wake, so the intent is lost
            "4-wake.wav": "It is",  # a weak wake still wakes
            "5-miss.wav": "",
            "6.wav": "Thank you.",  # invented on silence
        }
    )

    def score(self, *extra):
        for name in ("ref1", "ref2", "good"):
            self.write_hyps(name, self.TRUTH)
        self.write_hyps("bad", self.BAD)
        args = ["score", "--out", str(self.out), "--committee", "ref1,ref2"]
        rc, out = quiet(bench.main, args + list(extra))
        self.assertEqual(rc, 0, out)
        return json.loads((self.out / "score.json").read_text())["report"], out

    def test_score(self):
        rep, out = self.score("--candidates", "good,bad")
        good, bad = rep["good"]["all"], rep["bad"]["all"]
        self.assertEqual(good["wer"], 0.0)
        self.assertEqual((good["intent_ref"], good["intent_acc"]), (3, 1.0))
        self.assertEqual((good["wake_ref"], good["wake_recall"]), (3, 1.0))
        self.assertEqual(bad["intent_acc"], 0.0)
        self.assertEqual(bad["wake_recall"], 1 / 3)
        self.assertEqual((bad["lost"], bad["invented"]), (1, 1))
        self.assertLess(bad["kw_recall"], good["kw_recall"])
        self.assertEqual(bad["false_wakes"], 0)
        self.assertIn("[wake]", out)

    def test_disputed_label_is_no_intent_evidence(self):
        self.write_hyps("d1", {"1-command.wav": "Pause the songs."})
        self.write_hyps("d2", {"1-command.wav": "position songs"})
        self.write_hyps("d3", {"1-command.wav": "was all"})
        self.write_hyps("cand", {"1-command.wav": "or the songs"})
        args = ["score", "--out", str(self.out), "--committee", "d1,d2,d3"]
        rc, out = quiet(bench.main, args + ["--candidates", "cand"])
        self.assertEqual(rc, 0, out)
        rep = json.loads((self.out / "score.json").read_text())["report"]["cand"][
            "command"
        ]
        self.assertEqual(rep["intent_ref"], 0)

    def test_confirmed_label_overrides_silver(self):
        ids = {r["rel"].split("/")[-1]: r["id"] for r in self.rows}
        labels = ROOT / "confirmed.jsonl"
        bench.write_jsonl(labels, [{"id": ids["6.wav"], "label": "thank you"}])
        rep, _ = self.score("--candidates", "bad", "--labels", str(labels))
        self.assertEqual(rep["bad"]["all"]["invented"], 0)

    def test_confirm(self):
        self.write_hyps("x", {"1-command.wav": "pause the songs"})
        self.write_hyps("y", {"1-command.wav": "position songs"})
        rc, out = quiet(
            bench.main, ["confirm", "--out", str(self.out), "--hyps", "x,y", "-n", "2"]
        )
        self.assertEqual(rc, 0, out)
        rows = bench.read_jsonl(self.out / "confirm.jsonl")
        self.assertEqual(len(rows), 2)
        self.assertTrue(
            rows[0]["rel"].endswith("1-command.wav")
        )  # the disputed one first
        self.assertIsNone(rows[0]["label"])


class Cli(unittest.TestCase):
    def test_missing_hyp_is_one_line_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = bench.main(
                ["silver", "--out", str(ROOT / "empty"), "--committee", "nope"]
            )
        self.assertEqual(rc, 2)
        self.assertIn("no hypothesis file", err.getvalue())


if __name__ == "__main__":
    if not HAVE_RUSTC:
        print("SKIP wake-rule tests: rustc not found", file=sys.stderr)
    os.environ.pop("HOTWORDS_FILE", None)
    unittest.main(verbosity=1)
