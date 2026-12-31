"""Tests of the pure parts of build.py. Run: uv run --with numpy==2.3.5 python -m unittest
discover -s tools/voiceprint"""

import importlib.util
import tempfile
import unittest
from pathlib import Path

try:
    import numpy as np
except ImportError:  # the plain test run has no numpy
    np = None

if np is not None:
    spec = importlib.util.spec_from_file_location(
        "build", Path(__file__).with_name("build.py")
    )
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)


@unittest.skipIf(np is None, "needs numpy")
class BuildTest(unittest.TestCase):
    def test_calibration_keeps_the_share_at_the_mark_and_the_owners_median(self):
        ref_neg, ref_pos = np.linspace(-0.2, 0.2, 201), np.array([0.5, 0.6, 0.7])
        new_neg, new_pos = ref_neg**3 * 20, ref_pos * 2 + 0.3
        scale, offset = build.calibration((ref_neg, new_neg), (ref_pos, new_pos), 0.12)
        self.assertAlmostEqual(scale * np.median(new_pos) + offset, 0.6)
        mapped = scale * new_neg + offset
        self.assertEqual(int((mapped >= 0.12).sum()), int((ref_neg >= 0.12).sum()))

    def test_calibration_uses_one_percent_when_nothing_reaches_the_mark(self):
        neg = np.linspace(-0.2, 0.1, 200)
        pos = np.array([0.6])
        scale, offset = build.calibration((neg, neg), (pos, pos), 0.12)
        self.assertAlmostEqual(scale, 1.0)
        self.assertAlmostEqual(offset, 0.0)

    def test_calibration_refuses_takes_that_score_like_the_cohort(self):
        neg = np.linspace(0, 1, 200)
        with self.assertRaises(SystemExit):
            build.calibration((neg, neg), (np.array([0.9]), np.array([0.1])), 0.12)

    def test_a_margin_lowers_every_score(self):
        self.assertEqual(
            build.set_text(0.5, 0.1, 0.25),
            "model model.onnx\nscale 0.500000\noffset -0.150000\n",
        )
        self.assertEqual(build.margin("0.2"), 0.2)
        for bad in ("-0.1", "nan", "2"):
            with self.assertRaises(build.argparse.ArgumentTypeError):
                build.margin(bad)

    def test_a_far_copy_keeps_the_length_and_is_quieter(self):
        rng = np.random.default_rng(0)
        audio = rng.standard_normal(build.SR).astype("float32") * 0.1
        out = build.far(audio, rng, None)
        self.assertEqual(len(out), len(audio))
        self.assertLess(build.rms(out), build.rms(audio) / 2)

    def test_a_wav_is_written_once_and_private(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "a.wav"
            build.write_wav(path, np.array([0.0, 0.5, -1.0], "float32"))
            np.testing.assert_allclose(build.read_wav(path), [0.0, 0.5, -1.0])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                build.write_wav(path, np.zeros(1, "float32"))

    def test_an_existing_folder_is_never_written_into(self):
        with tempfile.TemporaryDirectory() as d:
            argv = ["--model", "m", "--enroll", d, "--cohort", d, "--calibrate-pos", d]
            argv += ["--like", "m", d, "c", "--out", d]
            with self.assertRaisesRegex(SystemExit, "exists"):
                build.main(argv)


if __name__ == "__main__":
    unittest.main()
