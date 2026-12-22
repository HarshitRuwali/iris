#!/usr/bin/env python3
"""Synthetic calls and near misses for the name, spoken by the Kokoro voices.

  syn.py <kokoro dir> <out dir> [--calls 1200] [--misses 1200] [--jobs 6]

A call is the name, alone or before a request; a near miss is a sentence with a word that sounds like
the name but is not it. Both kinds in equal number teach the difference instead of a habit of writing
the name. Writes 16 kHz WAV files and `syn.jsonl` (path, text, kind `syn` or `near`).
"""

import argparse
import json
import pathlib
import random
import wave
from concurrent.futures import ProcessPoolExecutor

ASKS = """turn on the lamp|turn off the lamp|make the lamp warm|dim the lamp|brighter|set the lamp to blue
pause|pause the music|play some music|next song|previous song|stop|resume|volume up|volume down|set the volume to forty
what time is it|what's the weather|will it rain today|set a timer for ten minutes|set a timer for five minutes|cancel the timer
how long is left|good morning|good night|what's on my calendar|remind me to call the bank tomorrow|add milk to my list
do I have any mail|play my playlist|play something calm|who is playing|like this song|never mind|thank you|are you there
what's the capital of France|tell me a joke|how far is the moon|read my messages|start the work timer|call me at six
open the project|what did I miss|is the server up|check the build|how much is a hundred dollars in rupees""".replace(
    "\n", "|"
).split("|")
CALLS = [
    "Iris.",
    "Iris?",
    "Hey Iris.",
    "Iris, {}.",
    "Iris, {}.",
    "Iris, {}.",
    "Hey Iris, {}.",
    "Iris {}.",
    "Okay Iris, {}.",
]
MISSES = """Yeah, it is.|It is.|Is it this?|Yes, it is.|There is.|Here it is.|I guess.|I was there.|I was going to say that.
The virus spread quickly.|It's a computer virus.|The price is too high.|Prices are going up.|He tries his best.
Ira's car is outside.|My eyes are tired.|The iron is hot.|Irish weather is wet.|She is Irish.|A crisis is coming.
We went to Paris.|Boris called again.|The arrest was on the news.|Let it rest.|The highest one.|I risk it.|It's a risk.
The ires of the crowd.|Our rice is ready.|The rise is steady.|High rise buildings.|That is right.|The iPhone is here.
Is this right?|I rest my case.|Osiris was a god.|The papyrus is old.|Buyers are waiting.|Fires are spreading.|The wires are loose.
Tires are expensive.|What is this?|Either is fine.|Harris won.|The series is over.|Serious people.|Various things.""".replace(
    "\n", "|"
).split("|")


def make(job):
    import numpy as np
    import sherpa_onnx as so

    _, d, out, items = job
    d = pathlib.Path(d)
    model = d / (
        "model.int8.onnx" if (d / "model.int8.onnx").exists() else "model.onnx"
    )
    kok = so.OfflineTtsKokoroModelConfig(model=str(model), voices=str(d / "voices.bin"), tokens=str(d / "tokens.txt"),
                                         data_dir=str(d / "espeak-ng-data"), lexicon=str(d / "lexicon-us-en.txt"))  # fmt: skip
    tts = so.OfflineTts(
        so.OfflineTtsConfig(model=so.OfflineTtsModelConfig(kokoro=kok, num_threads=1))
    )
    rows = []
    for i, text, kind, voice, speed in items:
        a = tts.generate(text, sid=voice % tts.num_speakers, speed=speed)
        x = np.asarray(a.samples, dtype=np.float32)
        t = np.arange(0, len(x) - 1, a.sample_rate / 16000)
        x = np.interp(t, np.arange(len(x)), x)
        x = np.concatenate([np.zeros(4800), x, np.zeros(4800)])
        p = pathlib.Path(out) / f"syn{i:05d}.wav"
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
        rows.append(
            {
                "id": f"syn{i:05d}",
                "path": str(p),
                "secs": round(len(x) / 16000, 2),
                "text": text,
                "kind": kind,
                "voice": voice,
            }
        )
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("model")
    ap.add_argument("out")
    ap.add_argument("--calls", type=int, default=1200)
    ap.add_argument("--misses", type=int, default=1200)
    ap.add_argument("--jobs", type=int, default=6)
    a = ap.parse_args()
    rng = random.Random(5)
    items = []
    for i in range(a.calls + a.misses):
        call = i < a.calls
        text = (
            rng.choice(CALLS).format(rng.choice(ASKS)) if call else rng.choice(MISSES)
        )
        items.append(
            (
                i,
                text,
                "syn" if call else "near",
                rng.randrange(53),
                rng.uniform(0.85, 1.35),
            )
        )
    pathlib.Path(a.out).mkdir(parents=True, exist_ok=True)
    rng.shuffle(items)
    with ProcessPoolExecutor(a.jobs) as ex:
        rows = [
            r
            for part in ex.map(
                make, [(k, a.model, a.out, items[k :: a.jobs]) for k in range(a.jobs)]
            )
            for r in part
        ]
    (pathlib.Path(a.out) / "syn.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows)
    )
    print(len(rows), "clips", round(sum(r["secs"] for r in rows) / 60, 1), "min")


if __name__ == "__main__":
    main()
