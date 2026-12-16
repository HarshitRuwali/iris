"""Run: python3 -I tools/voice-eval/test_repairs_report.py (from the repo root).

Checks repairs_report.py on a fixture store written here by hand (invented words, tiny silent
WAV files). Nothing is read from the real store and nothing is sent anywhere.
"""

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import repairs_report as rr


def wav(path, seconds=1.5):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))


ROWS = [
    {
        "heard_ms": 1,
        "wav": "1.wav",
        "heard": "necks song",
        "understood": "next song",
        "label_text": "next song",
        "intent": "next",
        "how": "acted",
        "outcome": "ran",
        "music": "playing",
        "label_ok": True,
    },
    {
        "heard_ms": 2,
        "wav": "2.wav",
        "heard": "lamb of",
        "understood": "turn the lamp off",
        "intent": "lamp_off",
        "how": "ask",
        "outcome": "refused",
        "music": "none",
        "label_ok": False,
    },
    {
        "heard_ms": 3,
        "wav": "3.wav",
        "heard": "send a name up for 5 minutes",
        "understood": "set a timer for 5 minutes",
        "label_text": "set a timer for 5 minutes",
        "intent": "timer_set",
        "how": "repair",
        "outcome": "ran",
        "music": "none",
        "label_ok": True,
    },
    {
        "heard_ms": 4,
        "wav": "4.wav",
        "heard": "pause us",
        "understood": "pause",
        "label_text": "pause",
        "intent": "pause",
        "how": "do",
        "outcome": "ran",
        "music": "playing",
        "label_ok": True,
    },
    {
        "heard_ms": 4,
        "amend": True,
        "outcome": "corrected",
        "label_ok": False,
        "by": "undo",
    },
    {
        "heard_ms": 5,
        "wav": "missing.wav",
        "heard": "x y",
        "understood": "next song",
        "label_text": "next song",
        "intent": "next",
        "how": "alias",
        "outcome": "ran",
        "music": "none",
        "label_ok": True,
    },
]


PARAPHRASE = {
    "heard_ms": 6,
    "wav": "6.wav",
    "heard": "brighter the lump",
    "understood": "make the lamp brighter",
    "label_text": "",
    "intent": "lamp_brighter",
    "how": "do",
    "outcome": "ran",
    "music": "none",
    "label_ok": True,  # even a record marked ok is not exported without a label_text
}


class Report(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="repairs-report-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / rr.FILE).write_text(
            "\n".join(json.dumps(r) for r in ROWS + [PARAPHRASE]) + "\nnot json\n[1]\n"
        )
        for n in (1, 2, 3, 4, 6):
            wav(self.dir / f"{n}.wav")

    def test_amendments_are_folded_and_bad_lines_skipped(self):
        records = rr.read_records(self.dir)
        self.assertEqual([r["heard_ms"] for r in records], [1, 2, 3, 4, 5, 6])
        fixed = {r["heard_ms"]: r for r in records}[4]
        self.assertEqual((fixed["outcome"], fixed["label_ok"]), ("corrected", False))

    def test_counts_and_share(self):
        text = rr.report(rr.read_records(self.dir))
        self.assertIn("repairs: 6", text)
        self.assertRegex(text, r"acted\s+1")
        self.assertRegex(text, r"corrected\s+1")
        self.assertRegex(text, r"ran\s+4")
        self.assertRegex(text, r"timer_set\s+1")
        self.assertIn("label_ok: 4 of 6 (67%)", text)
        self.assertIn("label_ok: 0 of 0 (n/a)", rr.report([]))

    def test_the_export_holds_only_label_ok_pairs_with_audio(self):
        rows, skipped = rr.manifest_rows(rr.read_records(self.dir), self.dir)
        self.assertEqual(skipped, 1, "a label_ok record with no recording is counted")
        self.assertNotIn("make the lamp brighter", [r["text"] for r in rows])
        self.assertEqual(
            [r["text"] for r in rows],
            ["next song", "set a timer for five minutes"],
            "numbers are spelled out as the training manifests do",
        )
        for row in rows:
            self.assertEqual(set(row), {"audio_filepath", "duration", "text"})
            self.assertTrue(Path(row["audio_filepath"]).is_absolute())
            self.assertAlmostEqual(row["duration"], 1.5, places=2)

    def test_main_writes_a_private_manifest_and_changes_nothing_else(self):
        out = self.dir / "manifest.jsonl"
        before = sorted(p.name for p in self.dir.iterdir())
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(rr.main(["--dir", str(self.dir), "--export", str(out)]), 0)
        self.assertIn("exported 2 pairs", buf.getvalue())
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o600")
        self.assertEqual(len(out.read_text().splitlines()), 2)
        after = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(after, sorted(before + ["manifest.jsonl"]))

    def test_an_absent_store_is_an_empty_report(self):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(rr.main(["--dir", str(self.dir / "none")]), 0)
        self.assertIn("repairs: 0", buf.getvalue())

    def test_no_em_dash(self):
        for name in ("repairs_report.py", "test_repairs_report.py"):
            self.assertNotIn(chr(0x2014), (Path(__file__).parent / name).read_text())


if __name__ == "__main__":
    unittest.main()
