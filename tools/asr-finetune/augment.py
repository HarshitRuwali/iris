#!/usr/bin/env python3
"""Far-field copies of near-field clips, for fine-tuning the recogniser on room audio.

  python3 -I tools/asr-finetune/augment.py render IN.jsonl --noise NOISE_DIR --stage STAGE
                       --part train [--variants 3] [--seed 1] [--level -45,-28] [--noise-gain 0.3,1.0]

IN.jsonl is a NeMo manifest (`audio_filepath` absolute, `duration`, `text`, optional `script`).
Each clip is written `--variants` times under `<stage>/<part>/audio/` and listed in
`<stage>/<part>/manifest.jsonl` (paths relative to the stage, `text` unchanged). A copy is made
the way the desk microphone hears a person across the room:

  1. reverberation (75 % of copies): a synthetic impulse response, a direct path plus an
     exponentially decaying noise tail (RT60 0.2 to 0.7 s, direct-to-reverberant ratio -2 to 8 dB);
  2. a drop to a whole-clip level drawn from --level dBFS (the room clips of the bench sit at
     about -47 to -26 dBFS, the near-field takes at about -26);
  3. room noise from NOISE_DIR (WAV clips cut from steady, quiet stretches of the room log by
     noise_bank.py) added at its recorded level times a gain from --noise-gain, so the signal-to-noise ratio follows the level drop.

Needs numpy. Private voice data: stages stay on the training host and are deleted afterwards.
"""

import argparse
import json
import os
import pathlib
import wave

SR = 16000


def read_wav(path):
    import numpy as np

    with wave.open(str(path)) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SR, 1, 2):
            raise ValueError(f"{path}: need 16 kHz mono 16-bit")
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def write_wav(path, x):
    import numpy as np

    pcm = np.clip(np.round(x * 32768.0), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    os.chmod(path, 0o600)


def rms_db(x):
    import numpy as np

    return (
        20 * float(np.log10(np.sqrt(np.mean(np.square(x))) + 1e-9))
        if len(x)
        else -120.0
    )


def synthetic_rir(rng, rt60, drr_db):
    """Direct path at sample 0 plus a noise tail decaying 60 dB in `rt60` seconds, starting 5 ms
    later, scaled so that direct energy over tail energy is `drr_db` dB."""
    import numpy as np

    n = int(rt60 * SR)
    t = np.arange(n) / SR
    tail = rng.standard_normal(n) * np.exp(-6.91 * t / rt60)
    tail[: int(0.005 * SR)] = 0.0
    tail *= 10 ** (-drr_db / 20) / (np.sqrt(np.sum(tail**2)) + 1e-12)
    rir = tail.astype(np.float32)
    rir[0] = 1.0
    return rir


def reverb(x, rir):
    """`x` convolved with `rir`, cut to the length of `x`."""
    import numpy as np

    n = len(x) + len(rir) - 1
    size = 1 << (n - 1).bit_length()
    y = np.fft.irfft(np.fft.rfft(x, size) * np.fft.rfft(rir, size), size)[: len(x)]
    return y.astype(np.float32)


def far_field(
    x, rng, noise_bank, level=(-45.0, -28.0), noise_gain=(0.3, 1.0), p_reverb=0.75
):
    """One far-field copy of `x` (float32 in [-1, 1], 16 kHz): reverb, level drop, room noise."""
    import numpy as np

    y = x
    if rng.random() < p_reverb:
        y = reverb(y, synthetic_rir(rng, rng.uniform(0.2, 0.7), rng.uniform(-2, 8)))
    y = y * 10 ** ((rng.uniform(*level) - rms_db(y)) / 20)
    if noise_bank:
        z = noise_bank[rng.integers(len(noise_bank))]
        z = np.tile(z, len(y) // len(z) + 2)
        off = int(rng.integers(len(z) - len(y)))
        y = y + z[off : off + len(y)] * rng.uniform(*noise_gain)
    return np.clip(y, -1.0, 1.0).astype(np.float32)


def render(a):
    import numpy as np

    rows = [
        json.loads(x)
        for x in pathlib.Path(a.input).read_text().splitlines()
        if x.strip()
    ]
    bank = (
        [read_wav(p) for p in sorted(pathlib.Path(a.noise).glob("*.wav"))]
        if a.noise
        else []
    )
    level = tuple(float(v) for v in a.level.split(","))
    gain = tuple(float(v) for v in a.noise_gain.split(","))
    rng = np.random.default_rng(a.seed)
    stage = pathlib.Path(a.stage)
    audio = stage / a.part / "audio"
    audio.mkdir(parents=True, exist_ok=True, mode=0o700)
    out = []
    for r in rows:
        x = read_wav(r["audio_filepath"])
        stem = pathlib.Path(r["audio_filepath"]).stem
        for k in range(a.variants):
            name = f"{stem}-v{k}.wav"
            write_wav(audio / name, far_field(x, rng, bank, level, gain))
            row = dict(r)
            row["audio_filepath"] = f"{a.part}/audio/{name}"
            out.append(row)
    path = stage / a.part / "manifest.jsonl"
    with open(path, "a") as f:
        f.write("".join(json.dumps(r) + "\n" for r in out))
    os.chmod(path, 0o600)
    print(f"augment.py: {len(out)} copies of {len(rows)} clips in {stage / a.part}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render", help="write far-field copies of a manifest's clips")
    r.add_argument("input")
    r.add_argument("--noise", default="", help="directory of room noise WAV clips")
    r.add_argument("--stage", required=True)
    r.add_argument("--part", default="train")
    r.add_argument("--variants", type=int, default=3)
    r.add_argument("--seed", type=int, default=1)
    r.add_argument("--level", default="-45,-28", help="whole-clip level range, dBFS")
    r.add_argument("--noise-gain", default="0.3,1.0")
    a = ap.parse_args(argv)
    render(a)


if __name__ == "__main__":
    main()
