#!/usr/bin/env python3
"""Tests for tools/asr-finetune/{augment,farfield,lora}.py. The augmentation tests need numpy and
are skipped without it; the WAVs are generated tones and the transcripts hand-written.

    python3 -I tools/asr-finetune/test_farfield.py
"""

import json
import math
import pathlib
import struct
import sys
import tempfile
import unittest
import wave

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

try:
    import numpy as np
except ImportError:  # the augmentation is numpy only
    np = None

import farfield


def tone(path, secs, level_db=-20.0, rate=16000):
    amp = 10 ** (level_db / 20) * math.sqrt(2) * 32767
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(
            b"".join(
                struct.pack("<h", int(amp * math.sin(2 * math.pi * 220 * i / rate)))
                for i in range(int(secs * rate))
            )
        )


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


class HeldOut(unittest.TestCase):
    def test_stable_and_roughly_the_share(self):
        ids = [f"corpus-{i}" for i in range(2000)]
        first = [farfield.held_out(i, 0.1) for i in ids]
        self.assertEqual(first, [farfield.held_out(i, 0.1) for i in ids])
        self.assertTrue(150 < sum(first) < 250)


class Agreed(unittest.TestCase):
    def test_keeps_only_clips_both_recognisers_agree_on(self):
        with tempfile.TemporaryDirectory() as t:
            work = pathlib.Path(t)
            rows = [{"id": k} for k in ("same", "differ", "empty", "short", "close")]
            jsonl(work / "manifest.jsonl", rows)
            jsonl(work / "hyp/a.jsonl", [
                {"id": "same", "text": "Turn the lamp off."},
                {"id": "differ", "text": "play some music now please"},
                {"id": "empty", "text": ""},
                {"id": "short", "text": "Okay."},
                {"id": "close", "text": "set a timer for ten minutes please now"},
            ])  # fmt: skip
            jsonl(work / "hyp/b.jsonl", [
                {"id": "same", "text": "turn the lamp off"},
                {"id": "differ", "text": "what is the weather today in the city"},
                {"id": "empty", "text": "hello there"},
                {"id": "short", "text": "okay"},
                {"id": "close", "text": "set a timer for ten minutes please"},
            ])  # fmt: skip
            kept, stats = farfield.agreed(work, "a", "b", 0.2, 2)
            self.assertEqual([r["id"] for r, _ in kept], ["same", "close"])
            self.assertEqual(
                kept[0][1], "Turn the lamp off."
            )  # the label keeps its own spelling
            self.assertEqual(stats, {"empty": 1, "short": 1, "disagree": 1})


@unittest.skipIf(np is None, "numpy not installed")
class Augment(unittest.TestCase):
    def test_level_and_length(self):
        import augment

        rng = np.random.default_rng(3)
        x = (rng.standard_normal(32000) * 0.1).astype(np.float32)
        for _ in range(5):
            y = augment.far_field(x, rng, [], level=(-45.0, -30.0))
            self.assertEqual(len(y), len(x))
            self.assertTrue(-46.0 <= augment.rms_db(y) <= -29.0, augment.rms_db(y))

    def test_noise_is_added_and_reverb_spreads_energy(self):
        import augment

        rng = np.random.default_rng(4)
        x = np.zeros(16000, dtype=np.float32)
        x[100] = 0.5
        rir = augment.synthetic_rir(rng, 0.5, 0.0)
        y = augment.reverb(x, rir)
        self.assertGreater(
            np.count_nonzero(np.abs(y) > 1e-4), 1000
        )  # the click rings on
        z = np.full(8000, 0.01, dtype=np.float32)
        silent = augment.far_field(
            np.zeros(16000, dtype=np.float32) + 1e-4,
            rng,
            [z],
            level=(-60, -60),
            noise_gain=(1, 1),
            p_reverb=0,
        )
        self.assertGreater(
            augment.rms_db(silent), -45.0
        )  # the bank's noise (-40 dBFS) shows

    def test_wav_round_trip(self):
        import augment

        with tempfile.TemporaryDirectory() as t:
            p = pathlib.Path(t) / "a.wav"
            tone(p, 0.5, -20)
            x = augment.read_wav(p)
            self.assertAlmostEqual(augment.rms_db(x), -20.0, delta=0.3)
            augment.write_wav(p, x)
            self.assertEqual(len(augment.read_wav(p)), len(x))


class Lora(unittest.TestCase):
    def test_delta_is_scaled_product(self):
        try:
            import torch
        except ImportError:
            self.skipTest("torch not installed")
        import lora

        a, b = torch.ones(2, 3), torch.ones(4, 2)
        d = lora.delta(
            {"layers.0.x.linear_q.A": a, "layers.0.x.linear_q.B": b}, alpha=4.0
        )
        self.assertEqual(list(d), ["encoder.layers.0.x.linear_q.weight"])
        self.assertTrue(
            torch.equal(
                d["encoder.layers.0.x.linear_q.weight"], torch.full((4, 3), 4.0)
            )
        )  # (b @ a) * 4 / 2

    def test_wrapped_layer_starts_as_the_base(self):
        try:
            import torch
        except ImportError:
            self.skipTest("torch not installed")
        import lora

        class Block(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.linear1 = torch.nn.Linear(6, 6)

        class Enc(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.layers = torch.nn.ModuleList([Block(), Block()])

        enc = Enc()
        x = torch.randn(3, 6)
        before = enc.layers[1].linear1(x)
        names = lora.wrap(enc, 1)
        self.assertEqual(names, ["layers.1.linear1"])
        self.assertTrue(torch.allclose(enc.layers[1].linear1(x), before))  # B is zero
        lora.enable(enc, False)
        enc.layers[1].linear1.B.data.fill_(1.0)
        self.assertTrue(
            torch.allclose(enc.layers[1].linear1(x), before)
        )  # switched off


if __name__ == "__main__":
    unittest.main()
