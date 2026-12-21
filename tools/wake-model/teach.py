#!/usr/bin/env python3
"""Teacher transcripts for the wake-word labels. Runs on the GPU host inside the job container.

    teach.py --batch DIR --audio DIR --out FILE [--model openai/whisper-large-v3] [--batch-size 16]

`DIR/manifest.jsonl` lists clips (`id`, `file` relative to the audio folder). A strong recogniser writes what it
hears into `FILE` (one json line per clip: `id`, `text`). The text is used only to settle labels:
did a clip hold something like the name? It never reaches a hosted service: the model runs here.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load(path: Path):
    import soundfile as sf

    x, sr = sf.read(str(path), dtype="float32")
    if sr != 16000 or x.ndim != 1:
        raise ValueError(f"{path}: expected 16 kHz mono")
    return x


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument("--audio", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--model", default="openai/whisper-large-v3")
    ap.add_argument("--batch-size", type=int, default=16)
    a = ap.parse_args(argv)

    import torch
    from transformers import pipeline

    rows = [
        json.loads(line)
        for line in (a.batch / "manifest.jsonl").read_text().splitlines()
    ]
    done = set()
    if a.out.exists():
        done = {json.loads(line)["id"] for line in a.out.read_text().splitlines()}
    rows = [r for r in rows if r["id"] not in done]
    print(f"teach: {len(rows)} clips ({len(done)} done)", flush=True)
    asr = pipeline(
        "automatic-speech-recognition",
        model=a.model,
        torch_dtype=torch.float16,
        device="cuda:0",
    )
    # English, greedy: the teacher must not be steered towards the name.
    gen = {"language": "en", "task": "transcribe", "num_beams": 1, "do_sample": False}
    with a.out.open("a") as fh:
        for i in range(0, len(rows), 256):
            chunk = rows[i : i + 256]
            audio = [
                {"raw": load(a.audio / r["file"]), "sampling_rate": 16000}
                for r in chunk
            ]
            outs = asr(
                audio,
                batch_size=a.batch_size,
                generate_kwargs=gen,
                return_timestamps=False,
            )
            for r, o in zip(chunk, outs, strict=True):
                fh.write(json.dumps({"id": r["id"], "text": o["text"].strip()}) + "\n")
            fh.flush()
            print(f"teach: {i + len(chunk)}/{len(rows)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
