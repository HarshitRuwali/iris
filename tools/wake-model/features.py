#!/usr/bin/env python3
"""Audio features for the personal wake-word heads: openWakeWord's frozen front end.

Two ONNX models (Apache-2.0, from the openWakeWord project): `melspectrogram.onnx` turns audio into
32-band mel frames (10 ms apart) and `embedding_model.onnx` turns each 76 frames (0.76 s) into a
96-number embedding, one every 8 frames (80 ms). A head then reads the last 16 embeddings (1.96 s).

    features.py build --batch DIR --audio DIR --models DIR [--workers N] [--seed S]

reads `DIR/manifest.jsonl` (one json per clip: `id`, `file` relative to the audio folder, `label`, `fold`,
`vp`, `source`, `variants`, `bg` (clip may serve as background)), applies the augmentations, and
writes `DIR/feat-fold<k>.npz` per fold (`-1` is the held-out partition). It needs numpy,
onnxruntime and, for flac, soundfile (the GPU host environment has them).
"""

from __future__ import annotations

import argparse
import json
import sys
import wave
from pathlib import Path

import numpy as np

SR = 16000
MEL_WIN = 76  # mel frames per embedding
EMB_STEP = 8  # mel frames between embeddings (80 ms)
EMB_DIM = 96
CHUNK = 1280  # samples per embedding step (80 ms)
MEL_CONTEXT = (
    480  # samples of history the streaming mel call needs besides the new chunk
)
HEAD_WIN = 16  # embeddings a head reads
PAD_FRONT_S = 1.2
PAD_BACK_S = 0.6
NOISE_FLOOR = 0.0015  # about -56 dBFS, the pad that stands in for the room's quiet


def read_audio(path: str | Path) -> np.ndarray:
    """Float32 mono audio at 16 kHz in [-1, 1] from a wav (standard library) or a flac."""
    p = str(path)
    if p.endswith(".wav"):
        with wave.open(p) as w:
            if w.getframerate() != SR or w.getnchannels() != 1 or w.getsampwidth() != 2:
                raise ValueError(f"{p}: expected 16 kHz mono 16-bit")
            raw = w.readframes(w.getnframes())
        return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    import soundfile as sf

    x, sr = sf.read(p, dtype="float32", always_2d=False)
    if sr != SR or x.ndim != 1:
        raise ValueError(f"{p}: expected 16 kHz mono")
    return x


class Embedder:
    """The mel and embedding ONNX models on one CPU thread."""

    def __init__(self, models_dir: str | Path, threads: int = 1):
        import onnxruntime as ort

        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        so.log_severity_level = 3
        d = Path(models_dir)
        prov = ["CPUExecutionProvider"]
        self.mel = ort.InferenceSession(
            str(d / "melspectrogram.onnx"), so, providers=prov
        )
        self.emb = ort.InferenceSession(
            str(d / "embedding_model.onnx"), so, providers=prov
        )

    def mel_frames(self, x: np.ndarray) -> np.ndarray:
        """(frames, 32) mel features of float audio in [-1, 1], scaled as the embedding expects."""
        out = self.mel.run(None, {"input": (x * 32768.0)[None].astype(np.float32)})[0]
        return out.reshape(out.shape[-2], out.shape[-1]) / 10.0 + 2.0

    def embed(self, spec: np.ndarray, batch: int = 256) -> np.ndarray:
        """(n, 96) embeddings of a (frames, 32) mel spectrogram, one per 8 frames."""
        n = (spec.shape[0] - MEL_WIN) // EMB_STEP + 1
        if n <= 0:
            return np.zeros((0, EMB_DIM), np.float32)
        idx = np.arange(n)[:, None] * EMB_STEP + np.arange(MEL_WIN)[None]
        out = []
        for i in range(0, n, batch):
            b = spec[idx[i : i + batch]][..., None].astype(np.float32)
            out.append(self.emb.run(None, {"input_1": b})[0].reshape(-1, EMB_DIM))
        return np.concatenate(out)

    def clip(self, x: np.ndarray, rng: np.random.Generator | None = None) -> np.ndarray:
        """Embeddings of a clip with the room's quiet in front and behind it, so a word at the
        edge of the clip has the same context as one in a continuous stream."""
        gen = rng or np.random.default_rng(0)
        front = gen.normal(0, NOISE_FLOOR, int(PAD_FRONT_S * SR)).astype(np.float32)
        back = gen.normal(0, NOISE_FLOOR, int(PAD_BACK_S * SR)).astype(np.float32)
        return self.embed(self.mel_frames(np.concatenate([front, x, back])))


class Stream:
    """The same features computed as audio arrives, 1280 samples (80 ms) at a time.

    Each `push` costs one mel call over the last 1760 samples and one embedding call; the
    result equals the offline embeddings of the same audio (checked in the tests)."""

    def __init__(self, embedder: Embedder):
        self.e = embedder
        self.audio = np.zeros(CHUNK + MEL_CONTEXT, np.float32)
        self.mel = np.zeros((MEL_WIN, 32), np.float32)

    def push(self, chunk: np.ndarray) -> np.ndarray | None:
        """Add 1280 samples; returns the newest embedding (96,) once the buffer is full."""
        if len(chunk) != CHUNK:
            raise ValueError("push takes exactly 1280 samples")
        self.audio = np.concatenate([self.audio[CHUNK:], chunk.astype(np.float32)])
        frames = self.e.mel_frames(self.audio)  # 8 new frames
        self.mel = np.concatenate([self.mel[EMB_STEP:], frames])
        return self.e.embed(self.mel)[0]


# --- augmentation ----------------------------------------------------------------------------


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)) + 1e-12))


def active_rms(x: np.ndarray, frame: int = 320) -> float:
    """RMS over the loudest half of the frames: speech level, not the pauses."""
    n = len(x) // frame
    if n < 2:
        return rms(x)
    e = np.sqrt(np.mean(np.square(x[: n * frame].reshape(n, frame)), axis=1) + 1e-12)
    top = np.sort(e)[n // 2 :]
    return float(np.sqrt(np.mean(np.square(top))))


def gain(x: np.ndarray, db: float) -> np.ndarray:
    return x * (10 ** (db / 20))


def speed(x: np.ndarray, factor: float) -> np.ndarray:
    """Resample by `factor` (above 1 is faster and higher), linear interpolation."""
    n = max(2, int(len(x) / factor))
    return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(
        np.float32
    )


def reverb(
    x: np.ndarray, rng: np.random.Generator, rt60: float, wet_db: float
) -> np.ndarray:
    """A synthetic room: the direct sound plus decaying noise as the reverberant tail."""
    n = int(min(0.8, rt60) * SR)
    t = np.arange(n) / SR
    tail = rng.normal(0, 1, n) * np.exp(-6.9 * t / rt60)
    tail *= 10 ** (wet_db / 20) / (np.sqrt(np.sum(tail**2)) + 1e-9)
    rir = np.concatenate([[1.0], tail]).astype(np.float32)
    size = 1 << int(np.ceil(np.log2(len(x) + len(rir))))
    y = np.fft.irfft(np.fft.rfft(x, size) * np.fft.rfft(rir, size), size)[: len(x)]
    return y.astype(np.float32)


def lowpass(x: np.ndarray, cutoff_hz: float) -> np.ndarray:
    """One-pole low-pass: the dull sound of a voice across the room."""
    a = float(np.exp(-2 * np.pi * cutoff_hz / SR))
    size = 1 << int(np.ceil(np.log2(len(x) * 2)))
    w = np.exp(-1j * 2 * np.pi * np.arange(size // 2 + 1) / size)
    h = (1 - a) / (1 - a * w)
    return np.fft.irfft(np.fft.rfft(x, size) * h, size)[: len(x)].astype(np.float32)


def mix(
    x: np.ndarray, bg: np.ndarray, snr_db: float, rng: np.random.Generator
) -> np.ndarray:
    """`bg` (looped, random start) under `x` at `snr_db` speech to background level."""
    if len(bg) < 2:
        return x
    reps = int(np.ceil(len(x) / len(bg))) + 1
    tiled = np.tile(bg, reps)
    start = int(rng.integers(0, len(bg)))
    seg = tiled[start : start + len(x)]
    target = active_rms(x) / (10 ** (snr_db / 20))
    seg = seg * (target / (active_rms(seg) + 1e-9))
    return x + seg


def pink_noise(n: int, rng: np.random.Generator) -> np.ndarray:
    spec = np.fft.rfft(rng.normal(0, 1, n))
    f = np.arange(len(spec)).astype(np.float64)
    f[0] = 1
    return np.fft.irfft(spec / np.sqrt(f), n).astype(np.float32)


def augment(
    x: np.ndarray, rng: np.random.Generator, bgs: list[np.ndarray]
) -> np.ndarray:
    """One random variant of a clip: speed, room, distance, a background (speech from the TV or
    room when the pool has some, else noise) at 0 to 20 dB, then level. The mix is the same
    for positives and negatives, so the head cannot learn that noise means the name."""
    y = speed(x, float(rng.uniform(0.9, 1.1))) if rng.random() < 0.5 else x
    if rng.random() < 0.6:
        y = reverb(y, rng, float(rng.uniform(0.15, 0.7)), float(rng.uniform(-14, -4)))
    if rng.random() < 0.3:
        y = lowpass(y, float(rng.uniform(2500, 6000)))
    r = rng.random()
    if bgs and r < 0.65:
        y = mix(y, bgs[int(rng.integers(len(bgs)))], float(rng.uniform(-3, 20)), rng)
    elif r < 0.9:
        kind = (
            pink_noise(len(y), rng) if rng.random() < 0.5 else rng.normal(0, 1, len(y))
        )
        y = mix(y, kind.astype(np.float32), float(rng.uniform(5, 30)), rng)
    y = gain(y, float(rng.uniform(-14, 6)))
    return np.clip(y, -1.0, 1.0).astype(np.float32)


# --- the build -------------------------------------------------------------------------------

_STATE: dict = {}


def _init(models_dir: str, bg_paths: dict[int, list[str]]) -> None:
    _STATE["e"] = Embedder(models_dir)
    # backgrounds are read lazily and cached per worker
    _STATE["bg_paths"] = bg_paths
    _STATE["bg"] = {}


def _bgs(fold: int, rng: np.random.Generator, k: int = 6) -> list[np.ndarray]:
    paths = _STATE["bg_paths"].get(fold, [])
    if not paths:
        return []
    out = []
    for i in rng.integers(0, len(paths), k):
        p = paths[int(i)]
        if p not in _STATE["bg"]:
            _STATE["bg"][p] = read_audio(p)
        out.append(_STATE["bg"][p])
    return out


def _one(job: tuple) -> tuple:
    audio, row, seed = job
    rng = np.random.default_rng(seed)
    x = read_audio(Path(audio) / row["file"])
    outs = []
    n = int(row.get("variants", 1))
    for v in range(n):
        y = x if v == 0 else augment(x, rng, _bgs(row["fold"], rng))
        outs.append((v, _STATE["e"].clip(y, rng).astype(np.float16)))
    return row, outs


def run_build(batch: Path, audio: Path, models: Path, workers: int, seed: int) -> None:
    from multiprocessing import get_context

    rows = [
        json.loads(line) for line in (batch / "manifest.jsonl").read_text().splitlines()
    ]
    bg_paths: dict[int, list[str]] = {}
    for r in rows:
        if r.get("bg"):
            bg_paths.setdefault(r["fold"], []).append(str(audio / r["file"]))
    jobs = [(str(audio), r, seed * 1_000_003 + i) for i, r in enumerate(rows)]
    folds: dict[int, dict] = {}
    ctx = get_context("fork")
    with ctx.Pool(workers, initializer=_init, initargs=(str(models), bg_paths)) as pool:
        for n, (row, outs) in enumerate(pool.imap(_one, jobs, chunksize=4)):
            f = folds.setdefault(row["fold"], {"emb": [], "meta": []})
            for v, e in outs:
                f["emb"].append(e)
                f["meta"].append(
                    {
                        "id": row["id"],
                        "variant": v,
                        "label": row["label"],
                        "source": row["source"],
                        "vp": row.get("vp"),
                        "group": row.get("group", ""),
                        "audio_s": row.get("audio_s", 0.0),
                        "n": int(e.shape[0]),
                    }
                )
            if n % 500 == 0:
                print(f"features: {n}/{len(rows)}", file=sys.stderr, flush=True)
    for k, f in folds.items():
        emb = (
            np.concatenate(f["emb"]) if f["emb"] else np.zeros((0, EMB_DIM), np.float16)
        )
        np.savez(
            batch / f"feat-fold{k}.npz",
            emb=emb,
            meta=np.array([json.dumps(m) for m in f["meta"]]),
        )
        print(
            f"features: fold {k}: {len(f['meta'])} clips, {emb.shape[0]} embeddings",
            file=sys.stderr,
        )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=["build"])
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument(
        "--audio", type=Path, required=True, help="folder the manifest's files are in"
    )
    ap.add_argument("--models", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)
    run_build(a.batch, a.audio, a.models, a.workers, a.seed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
