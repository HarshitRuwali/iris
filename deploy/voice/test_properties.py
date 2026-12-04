"""Properties of the take segmentation in record-wake-session.py.

Run: python3 -I deploy/voice/test_properties.py (prop.py explains the seed).
Synthetic audio only (sine bursts over uniform noise, 8 kHz, built here): no playback, no mic.
"""

import importlib.util
import math
import pathlib
import random
import struct
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall

spec = importlib.util.spec_from_file_location(
    "record_wake_session", HERE / "record-wake-session.py"
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

RATE = 8000
LOUD = 0.3  # speech amplitude, 0..1 of full scale
QUIET = 0.002  # room noise amplitude


def audio(parts, floor_amp, seed=1):
    """16-bit PCM of (seconds, speech amplitude) parts over uniform noise of `floor_amp`."""
    rng = random.Random(seed)
    out, t = [], 0
    for seconds, amp in parts:
        for _ in range(int(seconds * RATE)):
            x = rng.uniform(-floor_amp, floor_amp) + amp * math.sin(
                2 * math.pi * 220 * t / RATE
            )
            out.append(int(max(-1.0, min(1.0, x)) * 32767))
            t += 1
    return struct.pack(f"<{len(out)}h", *out)


def gen_take(rng):
    """Bursts and pauses; half the takes are steady talk, pauses under a fifth of the frames."""
    if rng.random() < 0.5:
        count = rng.randrange(4, 7)
        return {
            "lengths": [round(rng.uniform(1.5, 2.0), 2) for _ in range(count)],
            "pauses": [0.4] * (count - 1),
            "lead": 0.1,
            "noise": rng.choice((QUIET, 0.004)),
        }
    count = rng.randrange(2, 6)
    lengths = [round(rng.uniform(0.4, 1.6), 2) for _ in range(count)]
    pauses = [round(rng.choice((0.4, 0.45, 0.6, 1.0)), 2) for _ in range(count - 1)]
    return {
        "lengths": lengths,
        "pauses": pauses,
        "lead": round(rng.uniform(0.1, 0.5), 2),
        "noise": rng.choice((QUIET, 0.004, 0.008)),
    }


def parts_of(take):
    parts = [(take["lead"], 0)]
    for i, length in enumerate(take["lengths"]):
        parts.append((length, LOUD))
        if i < len(take["pauses"]):
            parts.append((take["pauses"][i], 0))
    return [*parts, (take["lead"], 0)]


def check_bursts(take):
    pcm = audio(parts_of(take), take["noise"])
    quiet = audio([(1.5, 0)], take["noise"], seed=2)
    levels = m.frame_levels(pcm, RATE)
    with_quiet = m.speech_threshold(levels, m.frame_levels(quiet, RATE))
    assert with_quiet <= m.speech_threshold(levels), (
        "the quiet lead-in raised the threshold"
    )
    bursts = m.find_bursts(levels, with_quiet)
    assert len(bursts) == len(take["lengths"]), (
        f"{len(bursts)} bursts found, {len(take['lengths'])} spoken"
    )
    t = take["lead"]
    for (start, end), length, pause in zip(
        bursts, take["lengths"], take["pauses"] + [0]
    ):
        assert abs(start - t) < 0.08 and abs(end - (t + length)) < 0.08, (
            start,
            end,
            t,
            length,
        )
        t += length + pause
    assert m.segment_take(pcm, RATE, False, b"") == m.segment_take(pcm, RATE, False), (
        "an empty lead-in must change nothing"
    )
    clips = m.segment_take(pcm, RATE, False, quiet)
    assert len(clips) == len(take["lengths"])


class SegmentationTest(unittest.TestCase):
    def test_every_spoken_burst_is_found_whatever_the_share_of_pauses_when_the_room_is_known(
        self,
    ):
        """For every burst and pause layout, steady talk included: one clip per burst, at its place."""
        forall(gen_take, check_bursts, cases=25)


if __name__ == "__main__":
    unittest.main()
