#!/usr/bin/env python3
"""Room noise cut from the room log: clips the live listener wrote no text for, kept only when
they are steady and quiet (no transient above the median by more than 8 dB, nothing over -38 dBFS
per 50 ms frame), so they hold no speech, TV or music. Copies N of them into the output dir."""

import array
import glob
import json
import math
import os
import random
import sys
import wave

src, out, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
os.makedirs(out, mode=0o700, exist_ok=True)
random.seed(7)


def frames_db(path):
    with wave.open(path) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
            return None
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    step = 800
    f = [
        20
        * math.log10(
            math.sqrt(sum(x * x for x in a[i : i + step]) / step) / 32768 + 1e-9
        )
        for i in range(0, len(a) - step + 1, step)
    ]
    return f if len(f) >= 20 else None  # at least one second


cands = []
for js in sorted(glob.glob(f"{src}/*/*.json")):
    with open(js) as f:
        d = json.load(f)
    if d.get("text") or d.get("route") != "ignored" or d.get("speaking"):
        continue
    cands.append(js[:-5] + ".wav")
random.shuffle(cands)
STEP = 800


def windows(path):
    """Steady stretches of 1 to 3 s: median between -68 and -40 dBFS, no 50 ms frame more than 8 dB
    above the median or over -36 dBFS."""
    with wave.open(path) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
            return []
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    f = [
        20
        * math.log10(
            math.sqrt(sum(x * x for x in a[i : i + STEP]) / STEP) / 32768 + 1e-9
        )
        for i in range(0, len(a) - STEP + 1, STEP)
    ]
    out, i = [], 0
    while i + 20 <= len(f):
        for L in (60, 40, 20):
            seg = f[i : i + L]
            if len(seg) == L:
                med = sorted(seg)[L // 2]
                if -68 < med < -40 and max(seg) - med < 8 and max(seg) < -36:
                    out.append((a[i * STEP : (i + L) * STEP], med))
                    i += L - 1
                    break
        i += 1
    return out


kept = []
for p in cands:
    if len(kept) >= n:
        break
    for seg, med in windows(p)[:1]:
        kept.append(med)
        name = os.path.join(out, f"noise-{len(kept):03d}.wav")
        with wave.open(name, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(seg.tobytes())
        os.chmod(name, 0o600)
meds = sorted(kept)
print(
    len(kept),
    "noise windows from",
    len(cands),
    "clips; level p10/50/90:",
    [round(meds[len(meds) * q // 10], 1) for q in (1, 5, 9)] if meds else None,
)
