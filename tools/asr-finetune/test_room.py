#!/usr/bin/env python3
"""Tests for tools/asr-finetune/room.py and choose.py. Standard library only; the WAVs are
generated silence and the transcripts hand-written.

    python3 -I tools/asr-finetune/test_room.py
"""

import json
import pathlib
import shutil
import sys
import tempfile
import unittest
import wave

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import choose
import room


def wav(path, secs, rate=16000):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * int(secs * rate))


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


class Data:
    """A data directory: 6 clips per pool, one of them used by the bench, one too short."""

    def __init__(self, root):
        self.root = pathlib.Path(root)
        for pool in room.POOLS:
            for i in range(6):
                wav(self.root / pool / f"c{i}.wav", 0.1 if i == 5 else 1.0 + i)
        jsonl(
            self.root / "eval/asr-bench/manifest.jsonl",
            [{"rel": "voice-samples/c0.wav", "id": "x"}],
        )


class PickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="room-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = Data(self.tmp)

    def test_bench_clips_and_short_clips_are_never_picked(self):
        rows = room.pick(self.data.root, 6, 2, 1)
        rels = {r["rel"] for r in rows}
        self.assertNotIn("voice-samples/c0.wav", rels)
        self.assertFalse(any(r.endswith("c5.wav") for r in rels))

    def test_the_split_is_even_over_the_pools_and_held_out_apart(self):
        rows = room.pick(self.data.root, 6, 2, 1)
        for pool in room.POOLS:
            mine = [r for r in rows if r["source"] == pool]
            self.assertEqual(sum(r["split"] == "room" for r in mine), 3)
            self.assertEqual(sum(r["split"] == "room-dev" for r in mine), 1)
        self.assertEqual(len({r["rel"] for r in rows}), len(rows))

    def test_the_pick_is_seeded(self):
        self.assertEqual(
            room.pick(self.data.root, 4, 2, 7), room.pick(self.data.root, 4, 2, 7)
        )

    def test_a_pool_too_small_is_refused(self):
        with self.assertRaises(SystemExit):
            room.pick(self.data.root, 20, 2, 1)

    def test_other_audio_formats_are_skipped(self):
        wav(self.data.root / "voice-samples" / "c9.wav", 2.0, rate=8000)
        rows = room.pick(self.data.root, 8, 0, 1)
        self.assertNotIn("voice-samples/c9.wav", {r["rel"] for r in rows})


class StageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="room-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        base = pathlib.Path(self.tmp)
        self.data = Data(base / "data")
        self.work = base / "work"
        self.stage = base / "stage"
        rows = room.pick(self.data.root, 4, 2, 1)
        jsonl(self.work / "manifest.jsonl", rows)
        jsonl(
            self.work / "hyp/live.jsonl",
            [
                {"id": r["id"], "text": "" if i % 2 else "turn it up"}
                for i, r in enumerate(rows)
            ],
        )
        reading = [
            {
                "audio_filepath": "train/audio/a.wav",
                "duration": 1.0,
                "text": "Iris, turn on the lamp.",
                "script": "read-t1",
            }
        ]
        jsonl(self.stage / "train/manifest.jsonl", reading)

    def manifest(self, part):
        return [
            json.loads(x)
            for x in (self.stage / part / "manifest.jsonl").read_text().splitlines()
        ]

    def test_room_clips_join_training_and_the_held_out_ones_do_not(self):
        counts = room.stage_rows(self.work, self.data.root, self.stage, "live")
        self.assertEqual(counts, {"room": 4, "room-dev": 2})
        train = self.manifest("train")
        self.assertEqual(sum(r["script"] == "room" for r in train), 4)
        self.assertEqual(train[0]["script"], "read-t1")
        dev = self.manifest("room-dev")
        self.assertEqual(len(dev), 2)
        for r in train[1:] + dev:
            self.assertTrue((self.stage / r["audio_filepath"]).is_file())

    def test_empty_labels_are_kept(self):
        room.stage_rows(self.work, self.data.root, self.stage, "live")
        texts = [
            r["text"]
            for r in self.manifest("train") + self.manifest("room-dev")
            if r["script"] == "room"
        ]
        self.assertIn("", texts)

    def test_staging_twice_does_not_duplicate_room_clips(self):
        room.stage_rows(self.work, self.data.root, self.stage, "live")
        room.stage_rows(self.work, self.data.root, self.stage, "live")
        self.assertEqual(sum(r["script"] == "room" for r in self.manifest("train")), 4)

    def test_empty_labels_are_capped_in_training_only(self):
        counts = room.stage_rows(self.work, self.data.root, self.stage, "live", 0.1)
        train = [r for r in self.manifest("train") if r["script"] == "room"]
        self.assertTrue(train)
        self.assertTrue(all(r["text"] for r in train))
        self.assertEqual(counts["room-dev"], 2)

    def test_a_cap_of_one_half_keeps_as_many_empty_as_full(self):
        labels = {"a": "x", "b": "y", "c": "", "d": "", "e": ""}
        rows = [{"id": k} for k in labels]
        kept = room.cap_empty(rows, labels, 0.5)
        self.assertEqual([r["id"] for r in kept], ["a", "b", "c", "d"])

    def test_a_missing_label_is_refused(self):
        jsonl(self.work / "hyp/live.jsonl", [])
        with self.assertRaises(SystemExit):
            room.stage_rows(self.work, self.data.root, self.stage, "live")


def result(dev, bench, room_pairs=None):
    r = {"dev": {"wer": {"all": dev}}, "bench": {"wer": {"all": bench}}}
    if room_pairs is not None:
        r["room-dev"] = {"per": [{"ref": ref, "hyp": hyp} for ref, hyp in room_pairs]}
    return r


QUIET = [("turn it up", "turn it up"), ("", ""), ("", ""), ("play music", "play music")]


class ChooseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="room-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run = pathlib.Path(self.tmp)

    def write(self, name, r):
        (self.run / f"{name}.json").write_text(json.dumps(r))

    def test_the_lowest_dev_wer_within_limits_wins(self):
        self.write("base", result(20.0, 16.0, QUIET))
        self.write("a", result(12.0, 16.2, QUIET))
        self.write("b", result(14.0, 16.0, QUIET))
        self.assertEqual(choose.choose(self.run), "a")

    def test_a_config_that_writes_the_name_on_noise_is_refused(self):
        self.write("base", result(20.0, 16.0, QUIET))
        noisy = [("", "iris iris iris")] * 3 + QUIET
        self.write("a", result(10.0, 16.0, noisy))
        self.write("b", result(15.0, 16.0, QUIET + [("", "")] * 3))
        self.assertEqual(choose.choose(self.run), "b")

    def test_text_on_empty_clips_beyond_the_slack_is_refused(self):
        self.write("base", result(20.0, 16.0, QUIET))
        self.write("a", result(10.0, 16.0, QUIET + [("", "okay")] * 3))
        self.assertEqual(choose.choose(self.run), "none")

    def test_the_slack_itself_is_allowed(self):
        self.write("base", result(20.0, 16.0, QUIET))
        self.write("a", result(10.0, 16.0, QUIET + [("", "iris")] * choose.ROOM_SLACK))
        self.assertEqual(choose.choose(self.run), "a")

    def test_a_bench_regression_is_refused(self):
        self.write("base", result(20.0, 16.0, QUIET))
        self.write("a", result(10.0, 16.6, QUIET))
        self.assertEqual(choose.choose(self.run), "none")

    def test_no_gain_on_dev_is_no_choice(self):
        self.write("base", result(20.0, 16.0, QUIET))
        self.write("a", result(20.0, 16.0, QUIET))
        self.assertEqual(choose.choose(self.run), "none")

    def test_scores_without_room_clips_use_the_old_rule(self):
        self.write("base", result(20.0, 16.0))
        self.write("a", result(12.0, 16.0))
        self.assertEqual(choose.choose(self.run), "a")


if __name__ == "__main__":
    unittest.main()
