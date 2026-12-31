#!/usr/bin/env python3
"""Tests of the scorecard on made-up journal lines."""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scorecard

HOST = "host iris[1]: "


def lines(*rows):
    return "\n".join(f"{t:.6f} {HOST}{m}" for t, m in rows)


class Live(unittest.TestCase):
    def setUp(self):
        listen = lines(
            (0, "t=1.0 WAKE a=1"), (5, "t=6.0 SHADOW name WAKE"), (90, "t=9.0 WAKE a=1")
        )
        relay = lines(
            (
                0,
                "voiceprint: wake score -0.10 busy room: dropped, not his voice reason=busy",
            ),
            (15, "voiceprint: wake score 0.30 busy room: his voice reason=busy"),
            (
                100,
                "voiceprint: wake score 0.01 busy room: dropped, not his voice reason=busy",
            ),
            (
                110,
                "voiceprint: follow score 0.01 busy room: dropped, not his voice reason=busy",
            ),
            (150, "voiceprint: wake score 0.30 busy room: his voice reason=busy"),
            (200, "ignored after a bare wake: said not caught"),
            (300, "latency: local first_audio=0.40 path=local listen=1.2"),
            (4000, "fast: keepalive failed: OSError"),
        )
        self.m = scorecard.live(listen, relay, 1)

    def test_shadow_lines_are_not_wakes(self):
        self.assertEqual(self.m["wakes a day"], 2)

    def test_only_wakes_count_as_refused(self):
        self.assertEqual(self.m["wakes refused %"], 50.0)

    def test_a_retry_counts_only_within_the_window(self):
        self.assertEqual(self.m["refused, tried again %"], 50.0)

    def test_a_broken_hour_is_a_share_of_the_hours_seen(self):
        self.assertEqual(self.m["fast tier error hours %"], 50.0)

    def test_first_sound_per_path(self):
        self.assertEqual(self.m["first sound local p50 s"], 0.4)

    def test_nothing_measured_is_not_a_zero(self):
        empty = scorecard.live("", "", 1)
        self.assertIsNone(empty["wakes refused %"])
        self.assertIsNone(empty["not caught a day"])
        self.assertIn(" -", scorecard.render({"wakes refused %": None}))


class Bench(unittest.TestCase):
    def test_lost_speech_is_a_share_of_the_clips_with_speech(self):
        got = scorecard.bench({"all": {"wer": 0.3, "lost": 20, "clips": 400, "silent_refs": 100,
                                       "false_wakes": 4, "nowake_ref": 400, "wake_recall": 0.95}})  # fmt: skip
        self.assertEqual(got["bench lost speech %"], 6.7)
        self.assertEqual(got["bench false wakes %"], 1.0)

    def test_the_verdict_follows_the_direction(self):
        self.assertEqual(scorecard.verdict("bench wake recall %", 98), "ok")
        self.assertEqual(scorecard.verdict("bench wake recall %", 90), "MISS")
        self.assertEqual(scorecard.verdict("bench false wakes %", 4), "MISS")


if __name__ == "__main__":
    unittest.main()
