#!/usr/bin/env python3
"""Tests of the numpy parts of tools/wake-model: augmentation, the numpy head and the streaming front end.

They need numpy (and, for the streaming test, onnxruntime plus the two openWakeWord models named
by IRIS_TEST_WAKE_MODELS); without them each test skips, so the plain CI Python still passes.
Run with the environment of README "Local environment":
`IRIS_TEST_WAKE_MODELS=<dir> <venv>/bin/python -I tools/wake-model/test_features.py`.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import numpy as np
except ImportError:  # the CI interpreter has no numpy
    np = None

MODELS = os.environ.get("IRIS_TEST_WAKE_MODELS", "")


@unittest.skipIf(np is None, "numpy is not installed")
class Augment(unittest.TestCase):
    def setUp(self):
        import features as ft

        self.ft = ft
        self.rng = np.random.default_rng(1)
        t = np.arange(16000) / 16000
        self.tone = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)

    def test_mix_hits_the_requested_speech_to_background_level(self):
        bg = self.rng.normal(0, 0.1, 8000).astype(np.float32)
        for snr in (0.0, 10.0, 20.0):
            mixed = self.ft.mix(self.tone, bg, snr, self.rng)
            noise = mixed - self.tone
            got = 20 * np.log10(
                self.ft.active_rms(self.tone) / self.ft.active_rms(noise)
            )
            self.assertAlmostEqual(got, snr, delta=0.5)

    def test_speed_changes_the_length_by_the_factor(self):
        self.assertEqual(len(self.ft.speed(self.tone, 1.25)), int(16000 / 1.25))
        self.assertEqual(len(self.ft.speed(self.tone, 0.8)), int(16000 / 0.8))

    def test_reverb_and_lowpass_keep_length_and_stay_finite(self):
        y = self.ft.reverb(self.tone, self.rng, 0.5, -8.0)
        self.assertEqual(len(y), len(self.tone))
        self.assertTrue(np.isfinite(y).all())
        z = self.ft.lowpass(self.tone, 3000.0)
        self.assertEqual(len(z), len(self.tone))
        # a low tone passes a 3 kHz low-pass almost untouched
        self.assertGreater(self.ft.rms(z) / self.ft.rms(self.tone), 0.9)
        hi = (0.3 * np.sin(2 * np.pi * 7000 * np.arange(16000) / 16000)).astype(
            np.float32
        )
        self.assertLess(self.ft.rms(self.ft.lowpass(hi, 1000.0)) / self.ft.rms(hi), 0.3)

    def test_augment_is_deterministic_and_bounded(self):
        bgs = [self.rng.normal(0, 0.1, 16000).astype(np.float32)]
        a = self.ft.augment(self.tone, np.random.default_rng(5), bgs)
        b = self.ft.augment(self.tone, np.random.default_rng(5), bgs)
        np.testing.assert_array_equal(a, b)
        self.assertLessEqual(float(np.abs(a).max()), 1.0)


@unittest.skipIf(np is None, "numpy is not installed")
class NumpyHead(unittest.TestCase):
    def _weights(self, speaker):
        rng = np.random.default_rng(2)
        hidden = 8
        feat = hidden * 8 + (2 if speaker else 0)
        w = {
            "norm.weight": rng.normal(1, 0.1, 96),
            "norm.bias": rng.normal(0, 0.1, 96),
            "conv.0.weight": rng.normal(0, 0.1, (hidden, 96, 5)),
            "conv.0.bias": rng.normal(0, 0.1, hidden),
            "conv.2.weight": rng.normal(0, 0.1, (hidden, hidden, 5)),
            "conv.2.bias": rng.normal(0, 0.1, hidden),
            "fc.1.weight": rng.normal(0, 0.1, (hidden, feat)),
            "fc.1.bias": rng.normal(0, 0.1, hidden),
            "fc.3.weight": rng.normal(0, 0.1, (1, hidden)),
            "fc.3.bias": rng.normal(0, 0.1, 1),
        }
        return {k: v.astype(np.float32) for k, v in w.items()}

    def _reference(self, w, window, speaker, vp):
        """The same forward written with loops, the way the torch module reads."""
        x = window.astype(np.float64)
        x = (x - x.mean(-1, keepdims=True)) / np.sqrt(x.var(-1, keepdims=True) + 1e-5)
        x = x * w["norm.weight"] + w["norm.bias"]  # (16, 96)

        def conv(h, wt, b, stride):
            c_out, _c_in, k = wt.shape
            hp = np.pad(h, ((0, 0), (2, 2)))
            n = (hp.shape[1] - k) // stride + 1
            out = np.zeros((c_out, n))
            for o in range(c_out):
                for j in range(n):
                    out[o, j] = (
                        np.sum(hp[:, j * stride : j * stride + k] * wt[o]) + b[o]
                    )
            return np.maximum(out, 0)

        h = conv(x.T, w["conv.0.weight"], w["conv.0.bias"], 1)
        h = conv(h, w["conv.2.weight"], w["conv.2.bias"], 2)
        f = h.reshape(-1)
        if speaker:
            f = np.concatenate([f, [vp, vp * vp]])
        f = np.maximum(w["fc.1.weight"] @ f + w["fc.1.bias"], 0)
        return float((w["fc.3.weight"] @ f + w["fc.3.bias"])[0])

    def test_matches_a_loop_reference_for_both_heads(self):
        from heads_np import NumpyHead as Head

        for speaker in (False, True):
            w = self._weights(speaker)
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / "h.npz"
                np.savez(path, speaker=np.array(speaker), **w)
                head = Head(str(path))
            win = np.random.default_rng(4).normal(0, 1, (16, 96)).astype(np.float32)
            got = head.logit(win, 0.3)
            want = self._reference(w, win, speaker, 0.3)
            self.assertAlmostEqual(got, want, places=4)

    def test_the_speaker_head_reads_the_voiceprint_score(self):
        from heads_np import NumpyHead as Head

        w = self._weights(True)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "h.npz"
            np.savez(path, speaker=np.array(True), **w)
            head = Head(str(path))
        win = np.random.default_rng(4).normal(0, 1, (16, 96)).astype(np.float32)
        self.assertNotAlmostEqual(head.logit(win, 0.6), head.logit(win, -0.2), places=4)


@unittest.skipIf(np is None or not MODELS, "needs numpy and IRIS_TEST_WAKE_MODELS")
class Streaming(unittest.TestCase):
    def test_the_stream_equals_the_offline_embeddings(self):
        import features as ft

        emb = ft.Embedder(MODELS)
        rng = np.random.default_rng(9)
        x = (0.1 * rng.normal(0, 1, 16000 * 4)).astype(np.float32)
        x = x[: len(x) // ft.CHUNK * ft.CHUNK]
        spec = emb.mel_frames(x)
        # After chunk k the stream holds mel frames up to 8k+4 (its 1760-sample call lags the
        # offline frame grid by 3 frames), so its newest embedding covers frames 8k-71 .. 8k+4:
        # the offline embeddings of the spectrogram without its first frame, index k-9.
        offline = emb.embed(spec[1:])
        stream = ft.Stream(emb)
        got = [stream.push(x[i : i + ft.CHUNK]) for i in range(0, len(x), ft.CHUNK)]
        checked = 0
        for k in range(12, len(got)):
            if k - 9 >= len(offline):
                break
            self.assertLess(
                float(np.abs(got[k] - offline[k - 9]).max()), 1e-3, f"chunk {k}"
            )
            checked += 1
        self.assertGreater(checked, 20)


if __name__ == "__main__":
    unittest.main()
