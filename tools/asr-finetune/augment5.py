#!/usr/bin/env python3
"""Augmentation for toplayers.py: worker processes that return float32 clips.

Variant 0 of a clip is the clip as recorded. The others change speed and level, add measured room
responses to clean speech, and mix in noise from the stage's `noise.jsonl` (files of music, television
and room sound). Clips recorded across the room already (`far` true) get no second room.
"""

import collections
import json
import pathlib
import random
from concurrent.futures import ProcessPoolExecutor

SR = 16000
_G = {}


def _paths(listing):
    return [json.loads(x)["path"] for x in listing.read_text().splitlines()]


def _init(stage):
    stage = pathlib.Path(stage)
    _G["noise"] = _paths(stage / "noise.jsonl")
    _G["rir"] = _paths(stage / "rir.jsonl")


def read(path):
    import soundfile as sf

    x, sr = sf.read(path, dtype="float32", always_2d=True)
    if sr != SR:
        raise ValueError(f"{path}: {sr} Hz")
    return x[:, 0]


def render(row, v):
    """Variant `v` of a clip; the same (id, v) always gives the same audio."""
    import numpy as np

    x = read(row["path"])
    if row.get("pad"):
        x = np.pad(x, int(row["pad"] * SR))
    if v == 0:
        return x
    rng = random.Random(f"{row['id']}/{v}")
    if rng.random() < 0.5:
        s = rng.uniform(0.92, 1.08)
        x = np.interp(np.arange(0, len(x) - 1, s), np.arange(len(x)), x).astype(
            "float32"
        )
    if not row.get("far") and rng.random() < 0.8 and _G["rir"]:
        h = read(rng.choice(_G["rir"]))
        h = h[int(np.argmax(np.abs(h))) :][: SR // 2]
        size = 1 << (len(x) + len(h) - 1).bit_length()
        x = np.fft.irfft(np.fft.rfft(x, size) * np.fft.rfft(h, size), size)[
            : len(x)
        ].astype("float32")
    power = float(np.sqrt(np.mean(x**2)) + 1e-9)
    level = (
        rng.uniform(-44, -24)
        if not row.get("far")
        else 20 * np.log10(power) + rng.uniform(-6, 6)
    )
    x = x * (10 ** (level / 20) / power)
    if rng.random() < 0.7 and _G["noise"]:
        z = read(rng.choice(_G["noise"]))
        z = np.tile(z, len(x) // max(1, len(z)) + 2)
        o = rng.randrange(len(z) - len(x))
        z = z[o : o + len(x)]
        snr = rng.uniform(3, 25)
        x = x + z * (
            10 ** ((level - snr) / 20) / (float(np.sqrt(np.mean(z**2))) + 1e-9)
        )
    return np.clip(x, -1, 1).astype("float32")


def _batch(jobs):
    return [render(r, v) for r, v in jobs]


def batches(stage, todo, workers, ahead=24):
    """The rendered batches of `todo` in order, never more than `ahead` waiting in memory."""
    with ProcessPoolExecutor(workers, initializer=_init, initargs=(str(stage),)) as ex:
        futures = collections.deque()
        for b in todo:
            futures.append(ex.submit(_batch, b))
            if len(futures) >= ahead:
                yield futures.popleft().result()
        for f in futures:
            yield f.result()
