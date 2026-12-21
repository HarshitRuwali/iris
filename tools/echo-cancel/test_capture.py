"""Tests for capture.py (standard library only) and, when NumPy and the LiveKit wheel are
importable, for the canceller in aec.py. Run: python3 -I tools/echo-cancel/test_capture.py"""

import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import capture

try:
    import aec
    import numpy as np
    import synth

    HAVE_AEC = True
    try:
        from livekit import rtc  # noqa: F401
    except ImportError:
        HAVE_AEC = False
except ImportError:
    HAVE_AEC = False


class FakeStream:
    """A Stream stand-in: yields `n` chunks of a constant, then ends."""

    def __init__(self, value, n):
        import queue

        self.q = queue.Queue()
        self.first_s = time.monotonic()
        for _ in range(n):
            self.q.put(
                int(value).to_bytes(2, "little", signed=True) * capture.CHUNK_FRAMES
            )
        self.q.put(None)
        self.closed = False

    def get(self, timeout):
        return self.q.get(timeout=timeout)

    def close(self):
        self.closed = True


def args(tmp, **kw):
    ns = capture.parser().parse_args([])
    ns.out = str(Path(tmp) / "cap")
    ns.pause_file = str(Path(tmp) / "paused")
    ns.poll_s = 0.01
    ns.cool_s = 0.01
    ns.grace_s = 0.05
    ns.min_s = 0.0
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def collector(self, playing, n=100, **kw):
        a = args(self.tmp, **kw)
        capture.private_dir(a.out)
        return capture.Collector(
            a,
            spawn_mic=lambda: FakeStream(1000, n),
            spawn_ref=lambda: FakeStream(-2000, n),
            playing=playing,
        )

    def test_interleave_puts_mic_left_and_reference_right(self):
        out = capture.interleave(b"\x01\x00\x02\x00", b"\x03\x00\x04\x00")
        self.assertEqual(out, b"\x01\x00\x03\x00\x02\x00\x04\x00")

    def test_stretch_writes_stereo_wav_and_sidecar_privately(self):
        c = self.collector(lambda: True)
        c.record_stretch()
        wavs = sorted(Path(c.a.out).glob("*-music.wav"))
        self.assertEqual(len(wavs), 1)
        with wave.open(str(wavs[0])) as w:
            self.assertEqual(
                (w.getnchannels(), w.getframerate(), w.getsampwidth()), (2, 16000, 2)
            )
            self.assertEqual(w.getnframes(), 100 * capture.CHUNK_FRAMES)
            first = w.readframes(1)
        self.assertEqual(int.from_bytes(first[:2], "little", signed=True), 1000)
        self.assertEqual(int.from_bytes(first[2:], "little", signed=True), -2000)
        meta = json.loads(wavs[0].with_suffix(".json").read_text())
        self.assertEqual(meta["frames"], 100 * capture.CHUNK_FRAMES)
        self.assertEqual(meta["channels"], ["mic", "reference"])
        self.assertEqual(stat.S_IMODE(wavs[0].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(Path(c.a.out).stat().st_mode), 0o700)

    def test_long_stretch_is_cut_into_segments(self):
        c = self.collector(lambda: True, n=100, segment_s=0.4)  # 20 chunks per segment
        c.record_stretch()
        frames = []
        for p in sorted(Path(c.a.out).glob("*-music.json")):
            frames.append(json.loads(p.read_text())["frames"])
        self.assertGreaterEqual(len(frames), 2)
        self.assertEqual(sum(frames), 100 * capture.CHUNK_FRAMES)

    def test_tiny_tail_segment_is_dropped(self):
        c = self.collector(
            lambda: True, n=22, segment_s=0.4, min_s=0.2
        )  # 20 chunks, then 2
        c.record_stretch()
        self.assertEqual(len(list(Path(c.a.out).glob("*-music.wav"))), 1)
        self.assertEqual(len(list(Path(c.a.out).glob("*-music.json"))), 1)

    def test_pause_file_stops_recording(self):
        c = self.collector(lambda: True)
        self.assertTrue(c.should_record())
        Path(c.a.pause_file).touch()
        self.assertFalse(c.should_record())
        c.record_stretch()  # a paused stretch closes at the first poll
        self.assertLess(
            sum(
                json.loads(p.read_text())["frames"]
                for p in Path(c.a.out).glob("*-music.json")
            ),
            100 * capture.CHUNK_FRAMES,
        )

    def test_no_music_no_recording(self):
        c = self.collector(lambda: False)
        self.assertFalse(c.should_record())
        self.assertEqual(list(Path(c.a.out).iterdir()), [])

    def test_stalled_stream_closes_the_segment(self):
        a = args(self.tmp)
        capture.private_dir(a.out)

        class Stalled(FakeStream):
            def get(self, timeout):
                import queue

                try:
                    return super().get(0.01)
                except queue.Empty:
                    return None

        c = capture.Collector(
            a,
            spawn_mic=lambda: FakeStream(1, 5),
            spawn_ref=lambda: Stalled(1, 0),
            playing=lambda: True,
        )
        c.record_stretch()  # the reference ends at once: nothing recorded, no hang
        self.assertEqual(list(Path(a.out).glob("*-music.wav")), [])

    def test_prune_by_age_and_size(self):
        out = Path(self.tmp) / "p"
        capture.private_dir(out)
        now = time.time()
        for name, age_days, size in (
            ("1-music.wav", 9, 10),
            ("2-music.wav", 3, 100),
            ("3-music.wav", 2, 100),
            ("4-music.wav", 1, 100),
        ):
            p = out / name
            p.write_bytes(b"x" * size)
            os.utime(p, (now - age_days * 86400, now - age_days * 86400))
        (out / "other.txt").write_text("keep")
        gone = capture.prune(str(out), 7, 10**9, now=now)  # age only
        self.assertEqual([Path(g).name for g in gone], ["1-music.wav"])
        gone = capture.prune(
            str(out), 7, 250, now=now
        )  # now the size cap: oldest first
        self.assertEqual([Path(g).name for g in gone], ["2-music.wav"])
        self.assertTrue((out / "other.txt").exists())
        self.assertTrue((out / "4-music.wav").exists())

    def test_prune_never_touches_the_open_segment(self):
        out = Path(self.tmp) / "q"
        capture.private_dir(out)
        p = out / "5-music.wav"
        p.write_bytes(b"x" * 500)
        os.utime(p, (0, 0))
        self.assertEqual(capture.prune(str(out), 7, 10, keep=(str(p),)), [])

    def test_commands_target_the_mic_and_the_sink_monitor(self):
        self.assertIn("--target", capture.mic_argv("mic-x"))
        m = capture.monitor_argv("sink-x")
        self.assertEqual(m[m.index("--target") + 1], "sink-x")
        self.assertIn("stream.capture.sink=true", m)
        for argv in (capture.mic_argv("a"), m):
            self.assertEqual(argv[argv.index("--rate") + 1], "16000")
            self.assertEqual(argv[argv.index("--channels") + 1], "1")


@unittest.skipUnless(
    HAVE_AEC, "numpy and livekit are not installed (run with uv, see aec.py)"
)
class AecTests(unittest.TestCase):
    def test_delay_estimate_finds_the_latency(self):
        ref = synth.music(12, 3)
        e = synth.echo(ref, 5, latency_ms=70.0)
        d = aec.estimate_delay_ms(e, ref)
        self.assertAlmostEqual(d, 74.0, delta=3.0)  # 70 ms latency + 4 ms direct path

    def test_shift_delays_and_advances(self):
        x = np.arange(1, 6, dtype=np.float32)
        self.assertEqual(aec.shift(x, 2).tolist(), [0, 0, 1, 2, 3])
        self.assertEqual(aec.shift(x, -2).tolist(), [3, 4, 5, 0, 0])

    def test_aligned_reference_leads_the_echo_by_the_lead(self):
        ref = synth.music(12, 3)
        e = synth.echo(ref, 5, latency_ms=70.0)
        a = aec.align_reference(ref, 74.0, lead_ms=20)
        self.assertAlmostEqual(aec.estimate_delay_ms(e, a), 20.0, delta=3.0)

    def test_echo_is_removed_and_speech_survives(self):
        ref = synth.music(14, 4)
        e = synth.echo(ref, 6)
        e *= 0.1 / synth.rms(e)
        _, info = aec.cancel(
            e
            + 0.001
            * np.random.default_rng(1).standard_normal(len(e)).astype(np.float32),
            ref,
        )
        self.assertGreater(info["erle_db"], 12.0)
        # a 1 kHz burst of speech-like level over the music comes through
        t = np.arange(16000) / 16000
        burst = (0.05 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
        mic = e.copy()
        mic[8 * 16000 : 9 * 16000] += burst
        y2, _ = aec.cancel(mic, ref)
        seg = y2[8 * 16000 + 4000 : 9 * 16000 - 4000]
        self.assertGreater(synth.rms(seg), 0.02)

    def test_second_backend_cancels_too(self):
        try:
            import aec_audio_processing  # noqa: F401
        except ImportError:
            self.skipTest("aec-audio-processing is not installed")
        ref = synth.music(14, 4)
        e = synth.echo(ref, 6)
        e *= 0.1 / synth.rms(e)
        _, info = aec.cancel(e, ref, backend="webrtc-apm")
        self.assertGreater(info["erle_db"], 12.0)

    def test_a_check_that_can_fail(self):
        # with the reference replaced by unrelated noise nothing can be cancelled
        ref = synth.music(14, 4)
        e = synth.echo(ref, 6)
        e *= 0.1 / synth.rms(e)
        wrong = (
            np.random.default_rng(9).standard_normal(len(e)).astype(np.float32) * 0.1
        )
        _, info = aec.cancel(e, wrong)
        self.assertLess(info["erle_db"], 6.0)


if __name__ == "__main__":
    unittest.main()
