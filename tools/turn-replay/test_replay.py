"""Run: python3 -I tools/turn-replay/test_replay.py (from the repo root).

turn-replay's pure parts: pauses from VAD flags, the grouping of captures into requests, and
what a setting does to a request (cut, early, timers), on hand-made captures. Collection and
latency need the model and real audio and are not run here.
"""

import importlib.util
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("replay", HERE / "replay.py")
replay = importlib.util.module_from_spec(spec)
sys.modules["replay"] = replay
spec.loader.exec_module(replay)

T, F = True, False


def run(start, length, final, **p):
    return {
        "start": start,
        "len": length,
        "final": final,
        "p": {str(k): v for k, v in p.items()},
    }


def cap(ts, runs, dur=3.0, first=5, tail=6):
    return {
        "ts": ts,
        "kind": "command",
        "dur": dur,
        "first": first,
        "tail": tail,
        "runs": runs,
    }


class Pauses(unittest.TestCase):
    def test_runs_after_the_first_speech_only(self):
        flags = [F, F, T, T, F, F, F, T, F, F]
        self.assertEqual(replay.quiet_runs(flags), [(4, 3, False), (8, 2, True)])

    def test_no_speech_no_pauses(self):
        self.assertEqual(replay.quiet_runs([F] * 5), [])
        self.assertIsNone(replay.first_speech([F] * 5))
        self.assertEqual(replay.first_speech([F, F, T]), 2)

    def test_a_capture_that_ends_in_speech_has_no_final_run(self):
        self.assertEqual(replay.quiet_runs([T, F, T]), [(1, 1, False)])


class Chains(unittest.TestCase):
    def test_a_capture_that_follows_within_the_join_time_joins(self):
        a = cap(10_000, [])
        # B written 2.0 s after A, 3.0 s long, speech at 0.5 s: gap = 2 - 3 + 0.5 + 0.6 = 0.1 s
        b = cap(12_000, [], dur=3.0, first=5)
        self.assertEqual(len(replay.request_chains([a, b], 1.6)), 1)

    def test_a_later_capture_is_a_new_request(self):
        a = cap(10_000, [])
        b = cap(30_000, [], dur=3.0, first=5)
        self.assertEqual(len(replay.request_chains([a, b], 1.6)), 2)


class Judging(unittest.TestCase):
    ARGS = (3, 0.9, 0.6, 0.6)

    def test_a_finished_turn_closes_early_and_saves_the_timers_it_skips(self):
        c = [cap(0, [run(20, 6, True, **{"3": 0.97})])]
        v = replay.judge_request(c, *self.ARGS)
        self.assertEqual(v["outcome"], "early")
        self.assertAlmostEqual(v["saving"], 0.6 - 0.3 + 0.6)

    def test_an_unfinished_turn_keeps_the_timers(self):
        c = [cap(0, [run(20, 6, True, **{"3": 0.4})])]
        self.assertEqual(
            replay.judge_request(c, *self.ARGS), {"outcome": "timers", "saving": 0.0}
        )

    def test_a_confident_pause_in_the_middle_of_a_request_is_a_cut(self):
        c = [cap(0, [run(8, 4, False, **{"3": 0.95}), run(20, 6, True, **{"3": 0.97})])]
        self.assertEqual(replay.judge_request(c, *self.ARGS)["outcome"], "cut")

    def test_a_pause_shorter_than_the_check_is_never_a_cut(self):
        c = [cap(0, [run(8, 2, False, **{"2": 0.99}), run(20, 6, True, **{"3": 0.97})])]
        self.assertEqual(replay.judge_request(c, *self.ARGS)["outcome"], "early")

    def test_the_end_of_a_non_last_capture_is_a_cut_when_the_request_goes_on(self):
        first = cap(0, [run(20, 6, True, **{"3": 0.95})])
        second = cap(2_000, [run(10, 6, True, **{"3": 0.2})])
        self.assertEqual(
            replay.judge_request([first, second], *self.ARGS)["outcome"], "cut"
        )

    def test_the_threshold_is_inclusive(self):
        c = [cap(0, [run(20, 6, True, **{"3": 0.9})])]
        self.assertEqual(replay.judge_request(c, *self.ARGS)["outcome"], "early")


class Summary(unittest.TestCase):
    def test_rates_and_median_saving_count_every_request(self):
        early = [cap(0, [run(20, 6, True, **{"3": 0.97})])]
        timers = [cap(0, [run(20, 6, True, **{"3": 0.1})])]
        cut = [
            cap(0, [run(5, 4, False, **{"3": 0.99}), run(20, 6, True, **{"3": 0.99})])
        ]
        s = replay.summarise([early, early, timers, cut], 3, 0.9, 0.6, 0.6)
        self.assertEqual((s["requests"], s["early"], s["cut"]), (4, 2, 1))
        self.assertAlmostEqual(s["cut_rate"], 0.25)
        # savings among the three requests that were not cut: 0.9, 0.9, 0
        self.assertAlmostEqual(s["saving_median"], 0.9)
        self.assertAlmostEqual(s["saving_median_when_early"], 0.9)

    def test_an_empty_set_is_all_zeros(self):
        s = replay.summarise([], 3, 0.9, 0.6, 0.6)
        self.assertEqual(
            (s["requests"], s["cut_rate"], s["saving_median"]), (0, 0.0, 0.0)
        )

    def test_the_quantile_is_by_nearest_rank(self):
        self.assertEqual(replay.pctl([1, 2, 3, 4, 5], 0.5), 3)
        self.assertEqual(replay.pctl([1, 2, 3, 4, 5], 0.9), 5)
        self.assertEqual(replay.pctl([], 0.9), 0.0)


if __name__ == "__main__":
    unittest.main()
