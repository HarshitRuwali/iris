#!/usr/bin/env python3
"""Tests of the pure parts of tools/wake-model: label rules, the split, the metrics, the subsets.

Standard library only; run as `python3 -I tools/wake-model/test_wakelib.py`.
"""

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import benchlib as bl
import wakelib as wl


def facts(**kw):
    base = {"source": "voice-samples-wake", "audio_s": 2.0}
    base.update(kw)
    return wl.Facts(**base)


class Clock(unittest.TestCase):
    def test_day_and_block_use_the_local_offset(self):
        # 2026-12-13 20:00 UTC is 01:30 on the 14th at +5:30
        ms = 1797192000000
        self.assertEqual(wl.day_of(ms), "2026-12-14")
        self.assertEqual(wl.day_of(ms, 0.0), "2026-12-13")
        self.assertEqual(wl.block_of(ms), "2026-12-14T00")
        self.assertEqual(wl.block_of(ms + 3 * 3600 * 1000), "2026-12-14T03")


class Transcripts(unittest.TestCase):
    def test_name(self):
        self.assertTrue(wl.says_name("Iris, play some music"))
        self.assertTrue(wl.says_name("iris's lamp"))
        self.assertFalse(wl.says_name("We ordered Irish coffee"))
        self.assertFalse(wl.says_name(""))

    def test_soundalike_is_loose_only_for_short_transcripts(self):
        self.assertTrue(wl.says_soundalike("Iris."))
        self.assertTrue(wl.says_soundalike("Irish"))
        self.assertTrue(wl.says_soundalike("Eris."))
        self.assertFalse(
            wl.says_soundalike("Irish coffee after dinner was way too sweet")
        )
        self.assertFalse(wl.says_soundalike("play some music"))


class Labels(unittest.TestCase):
    def test_her_own_voice_is_never_used(self):
        self.assertEqual(
            wl.label(facts(speaking=True, text="Iris")), (wl.SKIP, "iris-own-voice")
        )

    def test_guided_clip_keeps_its_session_label(self):
        self.assertEqual(wl.label(facts(guided="positive"))[0], wl.POS)
        self.assertEqual(wl.label(facts(guided="negative"))[0], wl.NEG_HIS)

    def test_name_wake_in_his_voice_is_positive(self):
        self.assertEqual(
            wl.label(facts(text="Iris, what time is it", vp=0.4)),
            (wl.POS, "name-wake-his-voice"),
        )

    def test_busy_room_name_wake_with_a_low_score_is_still_positive(self):
        # the film evening: his wakes score -0.18 to 0.35
        got = wl.label(
            facts(source="room", route="wake", text="Iris chill something", vp=-0.18)
        )
        self.assertEqual(got, (wl.POS, "name-wake-low-score"))

    def test_name_wake_far_below_the_floor_is_left_out_not_a_negative(self):
        got = wl.label(facts(text="Iris", vp=-0.4))
        self.assertEqual(got, (wl.SKIP, "name-wake-doubtful-voice"))

    def test_long_name_wake_with_a_low_score_is_left_out(self):
        got = wl.label(
            facts(text="Iris and some long sentence", vp=0.05 - 0.1, audio_s=10.6)
        )
        self.assertEqual(got[0], wl.SKIP)

    def test_name_in_the_middle_of_a_sentence_is_not_a_wake_label(self):
        got = wl.label(
            facts(
                source="room",
                route="wake",
                text="Ask Iris to stop",
                name_at="mid",
                vp=0.5,
            )
        )
        self.assertEqual(got, (wl.SKIP, "name-mid-sentence"))

    def test_weak_wake_needs_the_teacher_or_a_short_clear_voice(self):
        self.assertEqual(wl.label(facts(text="It is", vp=0.3))[0], wl.POS)
        self.assertEqual(
            wl.label(facts(text="Here it is, or another one of the thing", vp=0.3))[0],
            wl.SKIP,
        )
        self.assertEqual(
            wl.label(facts(text="Brown", teacher="Iris.", vp=-0.1))[0],
            wl.POS,
        )
        self.assertEqual(wl.label(facts(text="Brown", vp=-0.1))[0], wl.SKIP)

    def test_missed_try_needs_two_signs(self):
        miss = facts(source="wake-misses", text="", audio_s=1.8)
        self.assertEqual(
            wl.label(wl.Facts(**{**miss.__dict__, "teacher": "Iris", "vp": 0.1}))[0],
            wl.POS,
        )
        self.assertEqual(wl.label(wl.Facts(**{**miss.__dict__, "vp": 0.5}))[0], wl.POS)
        self.assertEqual(wl.label(wl.Facts(**{**miss.__dict__, "vp": 0.2}))[0], wl.SKIP)
        self.assertEqual(
            wl.label(wl.Facts(**{**miss.__dict__, "teacher": "Iris", "vp": None}))[0],
            wl.SKIP,
        )

    def test_a_clip_that_may_be_a_missed_try_is_never_a_negative(self):
        got = wl.label(
            facts(
                source="room", route="ignored", near_wake=True, text="I think", vp=0.0
            )
        )
        self.assertEqual(got[0], wl.SKIP)

    def test_plain_clips_are_negatives_by_voice(self):
        self.assertEqual(
            wl.label(facts(source="room", route="ignored", text="hello", vp=0.3))[0],
            wl.NEG_HIS,
        )
        self.assertEqual(
            wl.label(facts(source="room", route="ignored", text="hello", vp=-0.1))[0],
            wl.NEG_OTHER,
        )
        self.assertEqual(
            wl.label(facts(source="room", route="ignored", text="hello", vp=None))[0],
            wl.NEG_OTHER,
        )

    def test_his_own_source_without_the_name_is_his_negative(self):
        got = wl.label(facts(source="corpus", his_context=True, text="", vp=0.7))
        self.assertEqual(got, (wl.NEG_HIS, "his-voice-source"))

    def test_the_name_in_dialogue_by_another_voice_is_a_tv_name(self):
        got = wl.label(
            facts(
                source="room",
                route="ignored",
                teacher="Iris, come here.",
                vp=-0.2,
                audio_s=6.0,
            )
        )
        self.assertEqual(got, (wl.TV_NAME, "name-heard-dialogue-other-voice"))
        got = wl.label(
            facts(source="room", route="ignored", teacher="Iris.", vp=-0.2, audio_s=1.0)
        )
        self.assertEqual(got[0], wl.SKIP)

    def test_every_label_is_one_of_the_known_labels(self):
        for vp in (None, -0.5, -0.1, 0.0, 0.2, 0.9):
            for src in ("room", "voice-samples-wake", "wake-misses", "corpus"):
                for text in ("", "Iris", "It is", "play music"):
                    lab, why = wl.label(
                        facts(source=src, text=text, vp=vp, route="ignored")
                    )
                    self.assertIn(lab, wl.LABELS)
                    self.assertTrue(why)


class Split(unittest.TestCase):
    def test_folds_are_balanced_and_never_split_a_group(self):
        weights = {
            f"day{i}": float(w) for i, w in enumerate([50, 40, 30, 30, 20, 10, 5, 5])
        }
        got = wl.assign_folds(weights, 4)
        self.assertEqual(set(got), set(weights))
        load = [0.0] * 4
        for g, f in got.items():
            load[f] += weights[g]
        self.assertLessEqual(max(load) - min(load), 25)
        self.assertEqual(got, wl.assign_folds(weights, 4))  # deterministic

    def test_leak_check_names_a_group_in_two_folds(self):
        self.assertEqual(wl.split_leaks({0: {"a", "b"}, 1: {"c"}}), set())
        self.assertEqual(wl.split_leaks({0: {"a", "b"}, 1: {"b"}}), {"b"})

    def test_needs_two_folds(self):
        with self.assertRaises(ValueError):
            wl.assign_folds({"a": 1.0}, 1)


class Metrics(unittest.TestCase):
    def test_recall(self):
        self.assertEqual(wl.recall([0.9, 0.8, 0.2, 0.1], 0.5), 0.5)
        self.assertTrue(math.isnan(wl.recall([], 0.5)))

    def test_false_accepts_with_a_refractory_period(self):
        self.assertEqual(wl.false_accepts([0.9, 0.9, 0.1], 0.5), 2)
        self.assertEqual(
            wl.false_accepts([0.9, 0.9, 0.9], 0.5, gap_s=2.0, times=[0.0, 1.0, 5.0]), 2
        )

    def test_threshold_for_rate_is_exact(self):
        neg = [0.9, 0.7, 0.5, 0.3, 0.1]
        # 1 allowed false accept in 5 clips: the threshold lies between 0.7 and 0.9
        th = wl.threshold_for_rate(neg, hours=1.0, max_per_hour=1.0)
        self.assertEqual(sum(s >= th for s in neg), 1)
        th0 = wl.threshold_for_rate(neg, hours=1.0, max_per_hour=0.0)
        self.assertEqual(sum(s >= th0 for s in neg), 0)
        th3 = wl.threshold_for_rate(neg, hours=3.0, max_per_hour=1.0)
        self.assertEqual(sum(s >= th3 for s in neg), 3)
        self.assertEqual(wl.threshold_for_rate(neg, hours=10.0, max_per_hour=1.0), 0.0)

    def test_rate_never_exceeds_the_allowance(self):
        import random

        rng = random.Random(3)
        for _ in range(200):
            neg = [rng.random() for _ in range(rng.randint(1, 60))]
            hours = rng.uniform(0.2, 5)
            rate = rng.choice([0.0, 0.25, 1.0, 3.0])
            th = wl.threshold_for_rate(neg, hours, rate)
            self.assertLessEqual(
                sum(s >= th for s in neg), math.floor(rate * hours + 1e-9)
            )

    def test_wilson_interval_contains_the_estimate(self):
        lo, hi = wl.rate_confidence(8, 10)
        self.assertLess(lo, 0.8)
        self.assertGreater(hi, 0.8)
        self.assertTrue(math.isnan(wl.rate_confidence(0, 0)[0]))
        self.assertEqual(wl.rate_confidence(10, 10)[1], 1.0)


def clip(label=wl.POS, source="voice-samples-wake", score=0.9, vp=0.3, **kw):
    base = {
        "id": "x",
        "label": label,
        "source": source,
        "reason": "r",
        "score": score,
        "vp": vp,
        "audio_s": 3600.0,
        "rule_woke": source == "voice-samples-wake",
    }
    base.update(kw)
    return bl.Clip(**base)


class Bench(unittest.TestCase):
    def test_rule_woke_follows_the_logs(self):
        self.assertTrue(bl.rule_woke("voice-samples-wake", ""))
        self.assertTrue(bl.rule_woke("room", "wake"))
        self.assertTrue(bl.rule_woke("room", "bare"))
        self.assertFalse(bl.rule_woke("room", "ignored"))
        self.assertFalse(bl.rule_woke("wake-misses", ""))

    def test_positive_subsets(self):
        busy = clip(source="room", busy_n=3, text_has_name=False, rule_woke=False)
        self.assertEqual(
            set(bl.positive_subsets(busy)),
            {"all", "reason:r", "busy", "not_woken", "misheard"},
        )
        quiet = clip(source="room", busy_n=2, text_has_name=True, rule_woke=True)
        self.assertEqual(
            set(bl.positive_subsets(quiet)), {"all", "reason:r", "quiet", "caught"}
        )
        desk = clip(busy_n=None, text_has_name=True)
        self.assertIn("desk_samples", bl.positive_subsets(desk))
        film = clip(source="room", busy_n=0, local_hour=21.0, text_has_name=True)
        self.assertIn("film", bl.positive_subsets(film))
        late = clip(source="room", busy_n=0, local_hour=25.0, text_has_name=True)
        self.assertNotIn("film", bl.positive_subsets(late))

    def test_negative_subsets(self):
        self.assertEqual(
            bl.negative_subsets(clip(wl.NEG_OTHER, "room", local_hour=20.0)),
            ["room_all", "room_film"],
        )
        self.assertEqual(bl.negative_subsets(clip(wl.NEG_HIS, "corpus")), ["his_other"])
        self.assertEqual(
            bl.negative_subsets(clip(wl.NEG_OTHER, "voice-samples-command")),
            ["other_voices"],
        )

    def test_the_vp_gate_blocks_a_model_hit_below_the_bar_and_passes_no_score(self):
        c = clip(score=0.9, vp=0.05)
        self.assertTrue(bl.fires(c, "model", 0.5))
        self.assertFalse(bl.fires(c, "model+vp", 0.5))
        self.assertTrue(bl.fires(clip(score=0.9, vp=None), "model+vp", 0.5))
        with self.assertRaises(ValueError):
            bl.fires(c, "other", 0.5)

    def test_recall_and_false_accept_rows(self):
        clips = [clip(score=0.9), clip(score=0.2)]
        clips += [
            clip(wl.NEG_OTHER, "room", score=0.8, vp=-0.1, local_hour=15.0)
            for _ in range(3)
        ]
        clips += [
            clip(wl.NEG_OTHER, "room", score=0.1, vp=-0.1, local_hour=15.0)
            for _ in range(7)
        ]
        row = bl.recall_row(clips, "model", 0.5, "all")
        self.assertEqual((row["n"], row["hits"]), (2, 1))
        fa = bl.fa_row(clips, "model", 0.5, "room_all", wall_h=20.0)
        self.assertEqual((fa["n"], fa["hits"]), (10, 3))
        self.assertAlmostEqual(fa["per_audio_h"], 0.3)
        self.assertAlmostEqual(fa["per_wall_h"], 0.15)

    def test_threshold_at_rate_honours_the_allowance_with_the_gate(self):
        neg = [
            clip(wl.NEG_OTHER, "room", score=s, vp=v, local_hour=15.0)
            for s, v in [(0.9, 0.3), (0.8, -0.2), (0.7, -0.2), (0.2, 0.3)]
        ]
        # 4 audio hours; 1 false accept per hour allows 4: everything passes
        self.assertEqual(bl.threshold_at_rate(neg, "model", "room_all", 1.0), 0.0)
        # 0.25 per hour allows exactly 1: the model alone must clear 0.8
        th = bl.threshold_at_rate(neg, "model", "room_all", 0.25)
        self.assertEqual(sum(c.score >= th for c in neg), 1)
        # behind the gate only 0.9 and 0.2 count, so 0.25/h needs a threshold above 0.2
        th2 = bl.threshold_at_rate(neg, "model+vp", "room_all", 0.25)
        self.assertEqual(sum(bl.fires(c, "model+vp", th2) for c in neg), 1)


if __name__ == "__main__":
    unittest.main()
