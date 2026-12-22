#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy==2.3.5", "sherpa-onnx==1.13.8"]
# ///
"""Builds a voiceprint set for `iris-corpus --serve` (env `VOICEPRINT_SET`) in a new folder.

    uv run tools/voiceprint/build.py --model M.onnx --enroll DIR --cohort DIR [DIR ...]
        --calibrate-pos DIR [DIR ...] --like MODEL ENROLL MEAN [--margin N] --out SET

It reads the owner's takes and writes only under `--out`, which must not exist yet: the live
voiceprint, its cohort mean and the settings are never touched. The set holds

- `enroll/near`: the takes of `--enroll`, as they are,
- `enroll/far` and `enroll/busy`: copies with a synthetic room, distance and level, and in
  `busy` also sound from `--cohort` mixed in, so that a far or noisy call has a voiceprint
  recorded like it,
- `cohort-mean.txt`: the mean embedding of the `--cohort` audio (the room without the owner:
  TV, other voices),
- `set.txt`: the model and the linear map (`scale`, `offset`) that puts its scores on the scale
  of the voiceprint in `--like`.

The map keeps two things as they are under `--like`: the share of the cohort that scores at or
above `--mark` (the gate's `IRIS_VOICEPRINT_MIN`), and the median score of the owner's
`--calibrate-pos` takes. Give takes that are not in `--enroll`, or the median flatters the set.
It holds for the cohort it was fitted on, not for every room or day: compare both scorers on other
audio. `--margin` lowers every score of the set by that much, which makes every threshold that
reads the score (the gate's, the stricter one while away, presence's) stricter by the same amount.
"""

from __future__ import annotations

import argparse
import os
import random
import shutil
import sys
import wave
from pathlib import Path

import numpy as np

SR = 16000
#: A cohort file shorter than this says too little about a voice to take part.
MIN_S = 1.0


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SR, 1, 2):
            raise ValueError(f"{path}: not 16 kHz mono 16-bit")
        return (
            np.frombuffer(w.readframes(w.getnframes()), "<i2").astype("float32") / 32768
        )


def write_wav(path: Path, audio: np.ndarray) -> None:
    pcm = (np.clip(audio, -1, 32767 / 32768) * 32768).astype("<i2")
    with path.open("xb") as f, wave.open(f, "wb") as w:
        os.fchmod(f.fileno(), 0o600)
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


def wavs(dirs: list[Path]) -> list[Path]:
    out = sorted(p for d in dirs for p in Path(d).rglob("*.wav"))
    if not out:
        raise SystemExit(f"no .wav files under {', '.join(map(str, dirs))}")
    return out


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x**2)) + 1e-9)


def far(
    audio: np.ndarray, rng: np.random.Generator, noise: list[np.ndarray] | None
) -> np.ndarray:
    """`audio` as a far microphone hears it: reverb, less treble, lower level, and either the
    microphone's hiss or (with `noise`) other sound 0 to 10 dB below it."""
    rt60 = rng.uniform(0.35, 0.7)
    t = np.arange(int(rt60 * SR)) / SR
    h = rng.standard_normal(len(t)) * np.exp(-6.9 * t / rt60)
    h[: int(0.004 * SR)] = 0
    h *= np.sqrt(2.0 / max(float(np.sum(h**2)), 1e-9))
    h[0] = 1.0
    n = len(audio) + len(h)
    spectrum = np.fft.rfft(audio, n) * np.fft.rfft(h, n)
    # a first-order low pass at 5 kHz
    spectrum /= np.sqrt(1 + (np.fft.rfftfreq(n, 1 / SR) / 5000) ** 2)
    y = np.fft.irfft(spectrum, n)[: len(audio)]
    y *= rms(audio) * 10 ** (-rng.uniform(8, 14) / 20) / rms(y)
    if noise is None:
        y += rng.standard_normal(len(y)) * 10 ** (-65 / 20)
    else:
        mix = np.zeros(0, "float32")
        while len(mix) < len(y):
            mix = np.concatenate([mix, noise[rng.integers(len(noise))]])
        y += (
            mix[: len(y)]
            * rms(y)
            / rms(mix[: len(y)])
            * 10 ** (-rng.uniform(0, 10) / 20)
        )
    return y.astype("float32")


def unit(v: np.ndarray) -> np.ndarray:
    return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-9)


def set_text(scale: float, offset: float, margin: float) -> str:
    """What `set.txt` says; `margin` lowers every score."""
    return f"model model.onnx\nscale {scale:.6f}\noffset {offset - margin:.6f}\n"


def margin(text: str) -> float:
    """The `--margin` argument: a number from 0 to 1."""
    value = float(text)
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("must be from 0 to 1")
    return value


def calibration(neg: tuple, pos: tuple, mark: float) -> tuple[float, float]:
    """(scale, offset) that maps the new scores onto the reference's: the cohort score that as
    many cohort clips reach as reach `mark` under the reference (never fewer than 1 % of them)
    goes to that reference score, and the owner's median to his reference median. `neg` and
    `pos` are pairs (reference scores, new scores)."""
    ref, new = (np.sort(n)[::-1] for n in neg)
    above, least = int((ref >= mark).sum()), max(len(ref) // 100, 1)
    k = min(max(above, least), len(ref) - 1)
    # the threshold that exactly k clips reach lies between the k-th score and the next
    new_t = float(new[k - 1] + new[k]) / 2
    ref_t = mark if above >= least else float(ref[k - 1] + ref[k]) / 2
    ref_m, new_m = (float(np.median(p)) for p in pos)
    if new_m <= new_t or ref_m <= ref_t:
        raise SystemExit(
            "the owner's takes do not score above the cohort: nothing to calibrate"
        )
    scale = (ref_m - ref_t) / (new_m - new_t)
    return scale, ref_t - scale * new_t


class Model:
    def __init__(self, path: Path):
        import sherpa_onnx as so

        config = so.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=1)
        if not config.validate():
            raise SystemExit(f"cannot use the model {path}")
        self.ex = so.SpeakerEmbeddingExtractor(config)

    def embed(self, audio: np.ndarray) -> np.ndarray | None:
        s = self.ex.create_stream()
        s.accept_waveform(SR, audio)
        s.input_finished()
        if not self.ex.is_ready(s):
            return None
        return unit(np.array(self.ex.compute(s), "float32"))

    def embed_all(self, clips: list[np.ndarray]) -> np.ndarray:
        out = [e for e in map(self.embed, clips) if e is not None]
        if not out:
            raise SystemExit("no clip is long enough to embed")
        return np.stack(out)


def scores(
    model: Model, mean: np.ndarray, groups: list[list[np.ndarray]], clips: list
) -> np.ndarray:
    prints = np.stack([unit(unit(model.embed_all(g) - mean).sum(0)) for g in groups])
    return (unit(model.embed_all(clips) - mean) @ prints.T).max(1)


def write_set_and_print(args: argparse.Namespace) -> None:
    out = args.out.resolve()
    if out.exists():
        raise SystemExit(f"{out} exists: give a new folder")
    takes = wavs([args.enroll])
    cohort = [a for a in map(read_wav, wavs(args.cohort)) if len(a) >= MIN_S * SR]
    random.Random(args.seed).shuffle(cohort)
    if len(cohort) < 200:
        raise SystemExit(
            f"the cohort has {len(cohort)} clips of {MIN_S} s or more, needs 200"
        )
    cohort = cohort[: args.cohort_max]
    # a third each: the mean, the noise mixed into the busy copies, the calibration negatives
    third = len(cohort) // 3
    for_mean, for_noise, for_cal = (
        cohort[:third],
        cohort[third : 2 * third],
        cohort[2 * third :],
    )
    pos = [read_wav(p) for p in wavs(args.calibrate_pos)]

    model = Model(args.model)
    mean = model.embed_all(for_mean).mean(0)

    os.umask(0o077)
    rng = np.random.default_rng(args.seed)
    groups = {
        "near": [read_wav(p) for p in takes],
        "far": [],
        "busy": [],
    }
    groups["far"] = [far(a, rng, None) for a in groups["near"]]
    groups["busy"] = [far(a, rng, for_noise) for a in groups["near"]]
    for name, clips in groups.items():
        folder = out / "enroll" / name
        folder.mkdir(parents=True)
        for i, clip in enumerate(clips):
            write_wav(folder / f"{i:04d}.wav", clip)
    (out / "cohort-mean.txt").write_text("".join(f"{x:.10f}\n" for x in mean))
    shutil.copyfile(args.model, out / "model.onnx")

    ref = Model(Path(args.like[0]))
    ref_mean = np.array(Path(args.like[2]).read_text().split(), "float32")
    ref_groups = [[read_wav(p) for p in wavs([Path(args.like[1])])]]
    both = [(ref, ref_mean, ref_groups), (model, mean, list(groups.values()))]
    neg = tuple(scores(*b, for_cal) for b in both)
    own = tuple(scores(*b, pos) for b in both)
    scale, offset = calibration(neg, own, args.mark)
    (out / "set.txt").write_text(set_text(scale, offset, args.margin))
    print(
        f"{out}: {len(takes)} takes, {len(for_mean)} cohort clips in the mean, "
        f"{len(for_cal)} to calibrate on, {len(pos)} positive takes, "
        f"scale {scale:.3f} offset {offset:.3f} margin {args.margin:.3f}"
    )


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--model", type=Path, required=True, help="speaker model for the set"
    )
    p.add_argument(
        "--enroll", type=Path, required=True, help="folder of the owner's takes"
    )
    p.add_argument(
        "--cohort", type=Path, nargs="+", required=True, help="audio without the owner"
    )
    p.add_argument(
        "--calibrate-pos",
        type=Path,
        nargs="+",
        required=True,
        help="other takes of the owner",
    )
    p.add_argument(
        "--like",
        nargs=3,
        required=True,
        metavar=("MODEL", "ENROLL", "MEAN"),
        help="the voiceprint whose score scale to keep (the live one)",
    )
    p.add_argument(
        "--mark", type=float, default=0.12, help="the score the gate drops below"
    )
    p.add_argument(
        "--margin", type=margin, default=0.0, help="lower every score by this much"
    )
    p.add_argument("--out", type=Path, required=True, help="new folder for the set")
    p.add_argument(
        "--cohort-max", type=int, default=1800, help="most cohort clips to read"
    )
    p.add_argument("--seed", type=int, default=1)
    write_set_and_print(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
