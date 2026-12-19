#!/usr/bin/env python3
"""Teacher transcripts for the room clips, run on the GPU host inside the NeMo container.

    teach.py check --batch DIR            validate the manifest and the clips (no GPU, no models)
    teach.py fetch                        download both teacher models into $HF_HOME (no GPU)
    teach.py run   --batch DIR --teacher canary|whisper --out F   one teacher's text per clip (GPU)
    teach.py merge --batch DIR --out F    join DIR/canary.jsonl and DIR/whisper.jsonl (no GPU)

Each teacher runs in its own process so the first one's GPU memory is gone before the second
loads. `DIR/manifest.jsonl` has one line per clip: {"id", "wav", "live"} (`wav` is relative to DIR,
`live` is the live recogniser's transcript). `merge` writes one line per clip to F:

    {"id", "canary", "whisper", "live", "agree", "wer_between", "secs"}

`agree` is true when the two teachers wrote the same words after `textmetrics.normalize`
(lower case, punctuation and apostrophes dropped, small numbers spelled out). `wer_between`
is the word error rate of whisper against canary (0.0 when both are empty). `secs` is the
clip's length in seconds. Each `run` prints its model load and run seconds as one JSON line.

`check` lists every bad clip (unreadable, wrong format, empty) in `DIR/bad.json` as
{"bad": [ids]}, so the caller can leave those out next time.

Any unreadable clip or model failure ends the call with a non-zero exit and no output file:
the caller (run-gpu.sh) restores the GPU's owner either way. torch, nemo and transformers
are imported only inside the functions that need them, so the helpers import anywhere.
"""

import argparse
import json
import sys
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(1, str(HERE.parent))
import textmetrics

CANARY = "nvidia/canary-1b-v2"
CANARY_FILE = "canary-1b-v2.nemo"
WHISPER = "openai/whisper-large-v3"
RATE = 16000


def agreement(canary, whisper):
    """(agree, wer_between) of two transcripts: whether their normalised words are equal, and
    the word error rate of `whisper` against `canary` as the reference."""
    a, b = textmetrics.normalize(canary), textmetrics.normalize(whisper)
    errors, n = textmetrics.word_errors(a, b)
    if n == 0:
        return not b, 0.0 if not b else 1.0
    return a == b, round(errors / n, 4)


def read_manifest(batch, bad=None):
    """The manifest's clips as dicts; raises ValueError on a bad line, a duplicate id or a
    clip that is missing, not 16 kHz mono 16-bit, or empty. With a list as `bad`, a bad clip
    is left out and its id appended instead."""
    clips, seen = [], set()
    path = Path(batch) / "manifest.jsonl"
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            c = json.loads(line)
            cid, wav = str(c["id"]), Path(batch) / c["wav"]
        except (ValueError, KeyError, TypeError) as e:
            raise ValueError(f"{path}:{n}: bad manifest line ({e})") from e
        if cid in seen:
            raise ValueError(f"{path}:{n}: duplicate id {cid}")
        seen.add(cid)
        try:
            with wave.open(str(wav)) as w:
                ok = (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (
                    RATE,
                    1,
                    2,
                )
                frames = w.getnframes()
        except (wave.Error, EOFError, OSError) as e:
            if bad is not None:
                bad.append(cid)
                continue
            raise ValueError(f"{wav}: unreadable clip ({e})") from e
        if not ok or frames == 0:
            if bad is not None:
                bad.append(cid)
                continue
            raise ValueError(f"{wav}: not 16 kHz mono s16 or empty")
        clips.append(
            {
                "id": cid,
                "wav": str(wav),
                "live": str(c.get("live", "")),
                "secs": round(frames / RATE, 3),
            }
        )
    if not clips and not bad:
        raise ValueError(f"{path}: no clips")
    return clips


def fetch():
    """Download both teachers into the Hugging Face cache; returns their revisions."""
    from huggingface_hub import hf_hub_download, snapshot_download

    canary = hf_hub_download(CANARY, CANARY_FILE)
    whisper = snapshot_download(
        WHISPER,
        allow_patterns=["*.json", "model.safetensors", "*.txt", "*.tiktoken"],
    )
    return {"canary": Path(canary).parent.name, "whisper": Path(whisper).name}


def run_canary(clips):
    """Canary-1b-v2 transcripts (English, with punctuation) in clip order, and load seconds."""
    import torch
    from huggingface_hub import hf_hub_download
    from nemo.collections.asr.models import ASRModel

    t0 = time.time()
    model = ASRModel.restore_from(
        hf_hub_download(CANARY, CANARY_FILE), map_location="cpu"
    )
    model = model.to("cuda").eval()
    load = time.time() - t0
    t0 = time.time()
    with torch.inference_mode():
        out = model.transcribe(
            [c["wav"] for c in clips],
            source_lang="en",
            target_lang="en",
            pnc="yes",
            batch_size=16,
            verbose=False,
        )
    run = time.time() - t0
    texts = [(h.text if hasattr(h, "text") else str(h)).strip() for h in out]
    del model
    torch.cuda.empty_cache()
    return texts, load, run


# Room clips are short (one utterance each), so whisper runs greedy with a token cap: with beam
# search and no cap, noise and TV clips sent it into repeat loops of hundreds of tokens and one
# night's batch held the GPU for hours.
WHISPER_MAX_NEW_TOKENS = 128


def run_whisper(clips):
    """Whisper large-v3 transcripts (English, fp16, greedy, at most WHISPER_MAX_NEW_TOKENS tokens
    per clip, no timestamps), load and run seconds."""
    import soundfile
    import torch
    from transformers import pipeline

    t0 = time.time()
    asr = pipeline(
        "automatic-speech-recognition",
        model=WHISPER,
        torch_dtype=torch.float16,
        device="cuda",
    )
    load = time.time() - t0
    t0 = time.time()
    audio = [
        {"raw": soundfile.read(c["wav"], dtype="float32")[0], "sampling_rate": RATE}
        for c in clips
    ]
    out = asr(
        audio,
        batch_size=16,
        return_timestamps=False,
        generate_kwargs={
            "language": "en",
            "task": "transcribe",
            "num_beams": 1,
            "max_new_tokens": WHISPER_MAX_NEW_TOKENS,
        },
    )
    run = time.time() - t0
    texts = [" ".join(o["text"].split()) for o in out]
    del asr
    torch.cuda.empty_cache()
    return texts, load, run


def write_atomic(path, text):
    """Write `text` to `path` through a .part file, so a dead job leaves no half file."""
    tmp = Path(str(path) + ".part")
    tmp.write_text(text)
    tmp.replace(path)


def merge(clips, canary, whisper, out):
    """Join the two teachers' texts (dicts id -> text) into the result lines at `out`;
    returns the number of clips on which they agree."""
    lines = []
    for c in clips:
        ca, wh = canary[c["id"]], whisper[c["id"]]
        agree, wer = agreement(ca, wh)
        lines.append(
            {
                "id": c["id"],
                "canary": ca,
                "whisper": wh,
                "live": c["live"],
                "agree": agree,
                "wer_between": wer,
                "secs": c["secs"],
            }
        )
    write_atomic(out, "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
    return sum(x["agree"] for x in lines)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("check", "run", "merge"):
        sub.add_parser(name).add_argument("--batch", required=True)
    sub.choices["run"].add_argument(
        "--teacher", choices=("canary", "whisper"), required=True
    )
    sub.choices["run"].add_argument("--out", required=True)
    sub.choices["merge"].add_argument("--out", required=True)
    sub.add_parser("fetch")
    a = p.parse_args(argv)
    if a.cmd == "fetch":
        print(json.dumps(fetch()))
        return 0
    if a.cmd == "check":
        bad = []
        clips = read_manifest(a.batch, bad)
        if bad:
            write_atomic(Path(a.batch) / "bad.json", json.dumps({"bad": bad}) + "\n")
            print(f"bad clips: {' '.join(bad)}", file=sys.stderr)
            return 1
        print(f"ok {len(clips)} clips {sum(c['secs'] for c in clips):.1f} s")
        return 0
    clips = read_manifest(a.batch)
    batch = Path(a.batch)
    if a.cmd == "run":
        texts, load, run = (run_canary if a.teacher == "canary" else run_whisper)(clips)
        write_atomic(
            Path(a.out),
            "".join(
                json.dumps({"id": c["id"], "text": t}, ensure_ascii=False) + "\n"
                for c, t in zip(clips, texts, strict=True)
            ),
        )
        print(
            json.dumps(
                {"teacher": a.teacher, "load_s": round(load, 1), "run_s": round(run, 1)}
            )
        )
        return 0
    texts = {}
    for t in ("canary", "whisper"):
        rows = (json.loads(x) for x in (batch / f"{t}.jsonl").read_text().splitlines())
        texts[t] = {r["id"]: r["text"] for r in rows}
    agree = merge(clips, texts["canary"], texts["whisper"], Path(a.out))
    print(
        json.dumps(
            {
                "clips": len(clips),
                "audio_s": round(sum(c["secs"] for c in clips), 1),
                "agree": agree,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
