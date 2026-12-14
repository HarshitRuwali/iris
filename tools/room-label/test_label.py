#!/usr/bin/env python3
"""Tests for tools/room-label (label.py picker, teach.py agreement). Standard library only.

python3 -I tools/room-label/test_label.py
"""

import json
import shutil
import sys
import tempfile
import unittest
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(1, str(HERE.parent))
import label
import teach


def make_wav(path, seconds):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))


class Base(unittest.TestCase):
    def tmp(self):
        d = Path(tempfile.mkdtemp(prefix="room-label-test-"))
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def clip(
        self, room, ms, seconds, text="hello", wav=True, day="2026-12-01", **extra
    ):
        folder = room / day
        folder.mkdir(exist_ok=True)
        (folder / f"{ms}.json").write_text(
            json.dumps({"text": text, "audio_s": seconds, "wav": f"{ms}.wav", **extra})
        )
        if wav:
            make_wav(folder / f"{ms}.wav", min(seconds, 1))


class PickTest(Base):
    def setUp(self):
        self.room, self.labels = self.tmp(), self.tmp() / "labels.jsonl"

    def ids(self, **kw):
        return [c["id"] for c in label.pick(self.room, self.labels, **kw)]

    def test_min_length(self):
        self.clip(self.room, "1001", 0.39)
        self.clip(self.room, "1002", 0.4)
        self.assertEqual(self.ids(), ["1002"])

    def test_skips_done(self):
        self.clip(self.room, "1001", 2)
        self.clip(self.room, "1002", 2)
        self.labels.write_text(json.dumps({"id": "1001"}) + "\n{torn")
        self.assertEqual(self.ids(), ["1002"])

    def test_missing_wav_skipped(self):
        self.clip(self.room, "1001", 2, wav=False)
        self.assertEqual(self.ids(), [])

    def test_hours_cap_keeps_order(self):
        for ms in ("1001", "1002", "1003"):
            self.clip(self.room, ms, 1800)
        self.assertEqual(self.ids(max_hours=1.0), ["1001", "1002"])
        self.assertEqual(self.ids(max_hours=1.0, max_clips=1), ["1001"])

    def test_oldest_first_numeric(self):
        self.clip(self.room, "999", 2)
        self.clip(self.room, "1000", 2)
        self.assertEqual(self.ids(), ["999", "1000"])

    def test_walks_day_directories_oldest_day_first(self):
        self.clip(self.room, "2000", 2, day="2026-12-02")
        self.clip(self.room, "3000", 2, day="2026-12-01")
        (self.room / "notes").mkdir()
        (self.room / "9999.json").write_text("{}")  # a flat file is not a day
        self.assertEqual(self.ids(), ["3000", "2000"])

    def test_speaking_clips_are_not_training_data(self):
        self.clip(self.room, "1001", 2, speaking=True)
        self.clip(self.room, "1002", 2, speaking=False)
        self.clip(self.room, "1003", 2)
        self.assertEqual(self.ids(), ["1002", "1003"])

    def test_done_ids_are_not_parsed(self):
        self.clip(self.room, "1001", 2)
        (self.room / "2026-12-01" / "1001.json").write_text("{torn")
        self.labels.write_text(json.dumps({"id": "1001"}) + "\n")
        self.assertEqual(self.ids(), [])
        self.labels.write_text("")
        self.assertEqual(self.ids(), [])  # not done, torn json: skipped, no crash

    def test_non_ascii_digit_stems_skipped(self):
        self.clip(self.room, "\u0663\u0664", 2)
        self.assertEqual(self.ids(), [])

    def test_skip_file(self):
        self.clip(self.room, "1001", 2)
        self.clip(self.room, "1002", 2)
        skip = self.tmp() / "skip.txt"
        self.assertEqual(label.load_skip(skip), set())
        skip.write_text("# note\n1001  # bad\n\n")
        self.assertEqual(self.ids(skip=label.load_skip(skip)), ["1002"])
        self.assertEqual(label.add_skip(skip, ["1001", "1002"]), 1)
        self.assertEqual(label.load_skip(skip), {"1001", "1002"})
        self.assertEqual(label.add_skip(skip, ["1002"]), 0)

    def test_wav_dir_mode(self):
        d = self.tmp()
        make_wav(d / "5-wake.wav", 1.0)
        make_wav(d / "6-wake.wav", 0.2)
        (d / "index.jsonl").write_text(
            json.dumps({"file": "5-wake.wav", "text": "Iris"}) + "\n"
        )
        got = label.pick(None, self.labels, wav_dir=d)
        self.assertEqual([(c["id"], c["live"]) for c in got], [("5-wake", "Iris")])

    def test_stage_manifest(self):
        self.clip(self.room, "1001", 2, text="turn it off")
        dest = self.tmp()
        label.stage(label.pick(self.room, self.labels), dest)
        row = json.loads((dest / "manifest.jsonl").read_text())
        self.assertEqual(row, {"id": "1001", "wav": "1001.wav", "live": "turn it off"})
        self.assertTrue((dest / "1001.wav").exists())

    def test_append_dedupes_and_filters(self):
        lines = [json.dumps({"id": i}) for i in ("1", "2", "9")]
        self.assertEqual(label.append_labels(self.labels, lines, {"1", "2"}), 2)
        self.assertEqual(label.append_labels(self.labels, lines, {"1", "2"}), 0)
        self.assertEqual(label.done_ids(self.labels), {"1", "2"})


class FakeGpu:
    def __init__(self, bad_json=None, ssh_broken=False):
        self.calls, self.bad_json, self.ssh_broken = [], bad_json, ssh_broken

    def run(self, *args, check=True, timeout=120):
        self.calls.append(args)
        if self.ssh_broken and "-type" in args:
            raise label.subprocess.SubprocessError("ssh broke")
        out = self.bad_json if args[0] == "cat" and self.bad_json else ""
        rc = 0 if out else 1 if args[0] == "cat" else 0
        return label.subprocess.CompletedProcess(args, rc, out, "")


class RemoteTest(Base):
    def test_bad_ids_only_of_this_batch(self):
        gpu = FakeGpu(json.dumps({"bad": ["1", "7"]}))
        self.assertEqual(label.bad_ids(gpu, "/b", {"1", "2"}), ["1"])
        self.assertEqual(label.bad_ids(FakeGpu("not json"), "/b", {"1"}), [])
        self.assertEqual(label.bad_ids(FakeGpu(), "/b", {"1"}), [])

    def run_job(self, gpu, fail_in):
        real = (label._run_batch, label.log)
        label._run_batch = fail_in
        label.log = lambda m: None
        self.addCleanup(lambda: setattr(label, "_run_batch", real[0]))
        self.addCleanup(lambda: setattr(label, "log", real[1]))
        return label.remote_job(
            gpu, type("A", (), {"venv": None, "timeout": 1}), [], "n"
        )

    def test_remote_cleanup_runs_when_the_job_fails(self):
        gpu = FakeGpu()

        def boom(*a):
            raise label.Failure("GPU job failed")

        with self.assertRaises(label.Failure):
            self.run_job(gpu, boom)
        self.assertEqual(gpu.calls[-1][0], "find")
        self.assertIn("-delete", gpu.calls[-1])

    def test_cleanup_failure_does_not_mask_the_error(self):
        gpu = FakeGpu(ssh_broken=True)

        def boom(*a):
            raise label.Failure("the real cause")

        with self.assertRaises(label.Failure) as ctx:
            self.run_job(gpu, boom)
        self.assertIn("real cause", str(ctx.exception))

    def test_systemd_run_gets_a_long_stop_timeout_and_the_gpu_budget(self):
        gpu = FakeGpu()
        real = label.wait_status
        label.wait_status = lambda *a: {"state": "failed", "rc": 1}
        self.addCleanup(setattr, label, "wait_status", real)
        gpu.rsync = lambda *a, **k: None
        real_log = label.log
        label.log = lambda m: None
        self.addCleanup(setattr, label, "log", real_log)
        with self.assertRaises(label.Failure):
            label._run_batch(
                gpu,
                type("A", (), {"venv": None, "timeout": 1, "gpu_budget": 900}),
                [],
                "n",
                "/w",
                "/w/b",
                "u",
            )
        unit_call = next(c for c in gpu.calls if "systemd-run" in c)
        self.assertIn("--property=TimeoutStopSec=360", unit_call)
        self.assertIn("--setenv=GPU_BUDGET_S=900", unit_call)

    def test_defaults_keep_a_night_short(self):
        import inspect

        self.assertEqual(
            inspect.signature(label.pick).parameters["max_hours"].default, 1.0
        )
        src = inspect.getsource(label.main)
        self.assertIn('"--gpu-budget"', src)
        self.assertIn("default=1200", src)


class AgreeTest(unittest.TestCase):
    def test_same_words(self):
        self.assertEqual(
            teach.agreement("Turn on the lamp.", "turn on the lamp"), (True, 0.0)
        )

    def test_numbers_and_apostrophes(self):
        self.assertTrue(
            teach.agreement("Don't set 5 timers", "dont set five timers")[0]
        )

    def test_different(self):
        agree, wer = teach.agreement("turn on the lamp", "turn off the lamp")
        self.assertFalse(agree)
        self.assertEqual(wer, 0.25)

    def test_merge_joins_both_teachers(self):
        out = Path(tempfile.mkdtemp(prefix="room-label-test-"))
        self.addCleanup(shutil.rmtree, out, True)
        clips = [
            {"id": "1", "live": "x", "secs": 1.0},
            {"id": "2", "live": "y", "secs": 2.0},
        ]
        n = teach.merge(
            clips, {"1": "Hi.", "2": "a b"}, {"1": "hi", "2": "a c"}, out / "o.jsonl"
        )
        rows = [json.loads(x) for x in (out / "o.jsonl").read_text().splitlines()]
        self.assertEqual(
            (n, [r["agree"] for r in rows], rows[1]["wer_between"]),
            (1, [True, False], 0.5),
        )

    def test_check_lists_every_bad_clip(self):
        d = Path(tempfile.mkdtemp(prefix="room-label-test-"))
        self.addCleanup(shutil.rmtree, d, True)
        make_wav(d / "1.wav", 1)
        (d / "2.wav").write_bytes(b"junk")
        (d / "manifest.jsonl").write_text(
            "".join(json.dumps({"id": i, "wav": f"{i}.wav"}) + "\n" for i in "123")
        )
        self.assertEqual(teach.main(["check", "--batch", str(d)]), 1)
        self.assertEqual(json.loads((d / "bad.json").read_text()), {"bad": ["2", "3"]})
        (d / "manifest.jsonl").write_text(
            json.dumps({"id": "1", "wav": "1.wav"}) + "\n"
        )
        self.assertEqual(teach.main(["check", "--batch", str(d)]), 0)

    def test_empty(self):
        self.assertEqual(teach.agreement("", "..."), (True, 0.0))
        self.assertEqual(teach.agreement("", "thank you"), (False, 1.0))


if __name__ == "__main__":
    unittest.main()
