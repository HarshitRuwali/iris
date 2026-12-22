#!/usr/bin/env python3
"""Tests for the labels (stage5.py), the risk (toplayers.py) and the training mode (ft.py). Hand-written
transcripts; the mode test needs torch and is skipped without it.

    python3 -I tools/asr-finetune/test_ft5.py
"""

import json
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import ft
import stage5
import toplayers

try:
    import torch
except ImportError:
    torch = None


class Risk(unittest.TestCase):
    def test_counts_words_not_letters(self):
        self.assertAlmostEqual(
            toplayers.risk("turn on the lamp", "turn on the ramp"), 0.25
        )

    def test_right_text_costs_nothing(self):
        self.assertEqual(toplayers.risk("Hey, Iris.", "hey iris"), 0)

    def test_a_wrong_name_costs_more_than_a_wrong_word(self):
        self.assertGreater(
            toplayers.risk("yeah it is", "Iris it is"),
            toplayers.risk("yeah it is", "yes it is"),
        )

    def test_a_missed_name_costs_more_than_a_missed_word(self):
        self.assertGreater(
            toplayers.risk("Iris stop", "stop"), toplayers.risk("please stop", "stop")
        )

    def test_lost_speech_costs_more_than_all_words_wrong(self):
        self.assertGreater(
            toplayers.risk("it was fine", ""), toplayers.risk("it was fine", "a b c")
        )

    def test_unknown_words_cost_only_the_name(self):
        self.assertEqual(toplayers.risk(None, "anything at all"), 0)
        self.assertGreater(toplayers.risk(None, "Iris, anything"), 0)

    def test_silence(self):
        self.assertEqual(toplayers.risk("", ""), 0)
        self.assertGreater(toplayers.risk("", "you"), 0)
        self.assertGreater(toplayers.risk("", "Iris"), toplayers.risk("", "you"))


class Boost(unittest.TestCase):
    def test_follows_the_name(self):
        hot, state, seen = toplayers.Hotwords([[34, 949, 15]]), (), []
        for tok in (7, 34, 949, 15, 34, 34, 949, 7, 949):
            state = hot.follow(state, tok)
            seen.append(len(state))
        self.assertEqual(seen, [0, 1, 2, 0, 1, 1, 2, 0, 0])

    def test_every_phrase_starts_at_the_root_and_only_there(self):
        hot = toplayers.Hotwords([[34, 949, 15], [5, 6], [9]])
        self.assertEqual(sorted(hot.next[()]), [5, 9, 34])
        self.assertEqual(hot.next[(34,)], [949])
        self.assertEqual(hot.follow((34,), 5), (5,))
        self.assertEqual(hot.follow((), 9), ())


class NameSpots(unittest.TestCase):
    def test_only_full_spellings_and_never_the_first_token(self):
        name = [34, 949, 15]
        self.assertEqual(
            toplayers.name_spots([7, 34, 949, 15, 34, 949, 2], name),
            [(2, 949), (3, 15)],
        )
        self.assertEqual(toplayers.name_spots([34, 8], name), [])
        self.assertEqual(len(toplayers.name_spots([*name, *name], name)), 4)


class Relabel(unittest.TestCase):
    def test_labels_come_from_the_stage_and_missing_clips_go(self):
        cache = {
            "meta": [{"id": i, "v": 0, "text": "old", "kind": "pos"} for i in "abc"],
            "x": [1, 2, 3],
        }
        with tempfile.TemporaryDirectory() as d:
            rows = [
                {"id": "c", "text": "new", "kind": "speech"},
                {"id": "a", "text": None, "kind": "hard"},
            ]
            (pathlib.Path(d) / "train.jsonl").write_text(
                "\n".join(map(json.dumps, rows))
            )
            toplayers.relabel(cache, d, ["train"])
        self.assertEqual(
            [(r["id"], r["text"], r["kind"]) for r in cache["meta"]],
            [("a", None, "hard"), ("c", "new", "speech")],
        )
        self.assertEqual(cache["x"], [1, 3])


class Mix(unittest.TestCase):
    def test_a_kind_without_clips_stops_the_run(self):
        groups = {"speech": [1], "pos": [2]}
        self.assertEqual(
            toplayers.mix_of("speech=5,pos=2,hard=0", groups),
            {"speech": 5.0, "pos": 2.0},
        )
        with self.assertRaises(SystemExit):
            toplayers.mix_of("speech=5,other=4", groups)


class Goal(unittest.TestCase):
    ROW = "wer=10 name=40/50 false=2/500 lost=5/300 invent=10/200"

    def row(self, **change):
        r = dict(x.split("=") for x in self.ROW.split())
        return {**r, "wer": 10.0, **change}

    def test_every_column_counts_the_right_way(self):
        now = toplayers.goal(self.row())
        for better in (
            {"wer": 9.0},
            {"name": "41/50"},
            {"false": "1/500"},
            {"lost": "4/300"},
            {"invent": "9/200"},
        ):
            self.assertLess(toplayers.goal(self.row(**better)), now, better)

    def test_calling_everything_the_name_does_not_pay(self):
        self.assertGreater(
            toplayers.goal(self.row(name="50/50", false="30/500")),
            toplayers.goal(self.row()),
        )


class Cells(unittest.TestCase):
    def test_every_item_once_within_the_limit(self):
        frames = [10, 200, 50, 90, 5, 120]
        hyps = [[1] * k for k in (3, 40, 0, 20, 1, 9)]
        groups = list(toplayers.by_cells([0, 1, 2, 3, 5], frames, hyps, 4000))
        self.assertEqual(sorted(j for g in groups for j in g), [0, 1, 2, 3, 5])
        for g in groups:
            cells = (
                len(g) * max(frames[j] for j in g) * max(len(hyps[j]) + 1 for j in g)
            )
            self.assertTrue(cells <= 4000 or len(g) == 1, g)
        self.assertGreater(len(groups), 1)


class Vote(unittest.TestCase):
    def test_takes_the_middle_text(self):
        text, who = stage5.vote({"base": "turn on the lamp", "v3": "turn on the lamp", "whisper": "turn on the lamp now",
                                 "canary": "turn off the ramp"})  # fmt: skip
        self.assertEqual((text, who), ("turn on the lamp", "base"))

    def test_one_family_alone_is_not_enough(self):
        self.assertEqual(
            stage5.vote(
                {"base": "a b c", "v3": "a b c", "whisper": "x y z", "canary": "q r s"}
            ),
            (None, None),
        )

    def test_silent_when_nobody_heard_speech(self):
        self.assertEqual(
            stage5.vote({"base": "", "v3": "", "whisper": "you", "canary": ""})[0], ""
        )

    def test_a_long_text_from_one_system_is_not_silence(self):
        self.assertIsNone(
            stage5.vote(
                {"base": "we should go home", "v3": "", "whisper": "", "canary": ""}
            )[0]
        )

    def test_two_systems_are_too_few_for_silence(self):
        self.assertIsNone(stage5.vote({"v3": "", "whisper": ""})[0])


class OwnClip(unittest.TestCase):
    def setUp(self):
        self.row = {
            "id": "x",
            "secs": 2.0,
            "label": "neg_other",
            "live": "Iris is on",
            "whisper": "it is on",
        }

    def test_the_untuned_model_does_not_vote_on_dev(self):
        hyps = {
            "base": {"x": "it is on"},
            "v3": {"x": "a b c"},
            "canary": {"x": "d e f"},
        }
        self.assertEqual(stage5.own_clip(self.row, "train", hyps, 0.34)[0], "hard")
        why, row, _ = stage5.own_clip(self.row, "dev", hyps, 0.34)
        self.assertEqual(
            (why, row["text"], row["kind"]), ("no-agreement", None, "hard")
        )

    def test_a_doubtful_call_nobody_else_heard_is_no_call(self):
        row = {
            **self.row,
            "label": "pos",
            "reason": "name-wake-low-score",
            "live": "Iris.",
        }
        hyps = {"base": {"x": "Iris"}, "v3": {"x": "it is"}, "canary": {"x": "yes"}}
        for part in ("train", "dev"):
            why, kept, _ = stage5.own_clip(row, part, hyps, 0.34)
            self.assertEqual(
                (why, kept["kind"], kept["text"]), ("doubtful-call", "hard", None)
            )
        hyps["v3"]["x"] = "Irish."
        self.assertEqual(
            stage5.own_clip(row, "train", hyps, 0.34), ("doubtful-call", None, None)
        )
        hyps["v3"]["x"] = "Iris."
        self.assertEqual(stage5.own_clip(row, "train", hyps, 0.34)[0], "pos")

    def test_a_name_only_one_family_heard_is_dropped(self):
        row = {**self.row, "whisper": "Boris is on"}
        hyps = {
            "base": {"x": "Iris is on"},
            "v3": {"x": "Iris is on"},
            "canary": {"x": "is on"},
        }
        self.assertEqual(
            stage5.own_clip(row, "train", hyps, 0.34), ("no-agreement", None, None)
        )


class Labels(unittest.TestCase):
    def test_restyle_keeps_the_human_words(self):
        got = stage5.restyle(
            "SO I THINK IT'S THE REMOTE CONTROL", "So, I think it's a remote control"
        )
        self.assertEqual(got, "So, I think it's the remote control.")

    def test_guided_file_name_is_the_text(self):
        row = {
            "reason": "guided-positive",
            "path": "/x/018-positive-desk-hey-iris.wav",
            "live": "Hey",
        }
        self.assertEqual(stage5.call_text(row), "Hey Iris.")
        self.assertEqual(
            stage5.call_text({**row, "path": "/x/012-positive-desk-iris.wav"}), "Iris."
        )

    def test_doubtful_call_with_the_name_late_is_dropped(self):
        row = {
            "reason": "name-wake-low-score",
            "path": "a.wav",
            "live": "Could I possibly want Iris?",
        }
        self.assertIsNone(stage5.call_text(row))
        self.assertEqual(
            stage5.call_text({**row, "live": "Iris, pause."}), "Iris, pause."
        )


@unittest.skipIf(torch is None, "needs torch")
class BatchNorm(unittest.TestCase):
    """A model in training mode must normalise as the exported one does."""

    def model(self):
        torch.manual_seed(0)
        m = torch.nn.Sequential(
            torch.nn.Conv1d(3, 3, 1), torch.nn.BatchNorm1d(3), torch.nn.Dropout(0.5)
        )
        m[1].running_mean += 2
        return m

    def test_training_mode_changes_the_output_without_the_pin(self):
        m, x = self.model(), torch.randn(4, 3, 9)
        want = m.eval()[:2](x)
        self.assertFalse(torch.allclose(m.train()[:2](x), want))

    def test_pinned_layers_keep_the_exported_behaviour(self):
        m, x = self.model(), torch.randn(4, 3, 9)
        want = m.eval()[:2](x)
        self.assertEqual(ft.pin_batchnorm(m), 1)
        mean = m[1].running_mean.clone()
        for _ in range(2):  # the loops call train() again before every step
            m.train()
            self.assertTrue(torch.allclose(m[:2](x), want))
        self.assertTrue(torch.equal(m[1].running_mean, mean))
        self.assertTrue(m[2].training)

    def test_both_training_commands_pin(self):
        text = (HERE / "ft.py").read_text()
        for name in ("prepare_training", "cmd_lora"):
            body = text.split(f"def {name}(")[1].split("\ndef ")[0]
            self.assertLess(
                body.index("pin_batchnorm(m)"), body.index("m.train()"), name
            )


if __name__ == "__main__":
    unittest.main()
