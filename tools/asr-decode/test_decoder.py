"""Model-free tests for the decoding engine: python3 -I tools/asr-decode/test_decoder.py
(needs numpy; the beam search itself is covered by running the bench with a real model)."""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

if importlib.util.find_spec("numpy") is None:  # the plain-python CI job may lack numpy
    print("skipped: numpy is not installed (run with `uv run --with numpy`)")
    sys.exit(0)

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decoder as d

PIECES = [
    "<unk>",
    "▁",
    "▁l",
    "amp",
    "▁lamp",
    "a",
    "m",
    "p",
    "l",
    "▁on",
    "o",
    "n",
    ",",
    "▁L",
    "am",
]


def vocab():
    tmp = tempfile.mkdtemp()
    path = Path(tmp) / "tokens.txt"
    padded = PIECES + [f"x{i}" for i in range(d.BLANK - len(PIECES))]
    path.write_text(
        "".join(f"{p} {i}\n" for i, p in enumerate(padded)) + f"<blk> {d.BLANK}\n"
    )
    return d.Vocab(str(path))


class VocabTests(unittest.TestCase):
    def test_bpe_follows_merge_order(self):
        v = vocab()
        # lowest ids merge first: "l"+"amp" is not reachable, "▁"+"l" then "amp" is
        self.assertEqual([v.pieces[i] for i in v.encode_word("lamp")], ["▁lamp"])

    def test_unknown_character_is_none(self):
        self.assertIsNone(vocab().encode_word("lampé"))

    def test_fold_and_neutral(self):
        v = vocab()
        self.assertEqual(int(v.fold[v.id["▁L"]]), v.id["▁l"])
        self.assertTrue(v.neutral[v.id[","]])
        self.assertFalse(v.neutral[v.id["amp"]])

    def test_text_roundtrip(self):
        v = vocab()
        self.assertEqual(v.text(v.encode("lamp on")), "lamp on")


class BiasTests(unittest.TestCase):
    def test_match_earns_credit_and_keeps_it(self):
        v = vocab()
        g = d.BiasGraph(v, {"lamp": 2.0})
        toks = v.encode("lamp")
        state, total = 0, 0.0
        for t in toks:
            state, delta = g.step(state, t)
            total += delta
        self.assertAlmostEqual(total, 2.0 * len(toks))
        self.assertEqual(state, 0)

    def test_broken_match_refunds(self):
        v = vocab()
        g = d.BiasGraph(v, {"lamp on": 2.0})
        first = v.encode("lamp on")[0]
        state, got = g.step(0, first)
        self.assertGreater(got, 0)
        state, back = g.step(state, v.id["a"])
        self.assertAlmostEqual(got + back, 0.0)

    def test_parse_words(self):
        self.assertEqual(
            d.parse_words("iris:4, lamp :1.5,party", 3.0),
            {"iris": 4.0, "lamp": 1.5, "party": 3.0},
        )


class LmTests(unittest.TestCase):
    def test_distribution_normalises_and_prefers_seen(self):
        sents = [(1.0, [5, 6, 7])] * 5 + [(1.0, [5, 6, 8])]
        lm = d.NgramLM.build(sents, 3)
        p = np.exp(lm.vector((5, 6)))
        self.assertAlmostEqual(float(p.sum()), 1.0, places=3)
        self.assertGreater(p[7], p[8])
        self.assertGreater(p[8], p[9])
        self.assertGreater(p[9], 0.0)  # an unseen token keeps the backed-off mass

    def test_end_mark_scored(self):
        lm = d.NgramLM.build([(1.0, [5, 6])] * 4, 3)
        self.assertGreater(
            lm.vector((5, 6))[d.NgramLM.EOS], lm.vector((6, 5))[d.NgramLM.EOS]
        )


class FeatureTests(unittest.TestCase):
    def test_shape_and_normalisation(self):
        f = d.Features()(
            np.random.default_rng(0).normal(0, 0.1, 16000).astype(np.float32)
        )
        self.assertEqual(f.shape, (101, 128))
        self.assertTrue(np.allclose(f.mean(axis=0), 0, atol=1e-3))

    def test_empty_and_tiny_input(self):
        self.assertEqual(d.Features()(np.zeros(100, dtype=np.float32)).shape[1], 128)


if __name__ == "__main__":
    unittest.main()
