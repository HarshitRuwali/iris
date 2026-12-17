#!/usr/bin/env python3
"""Stage a conservative far-field fine-tune set from the owner's own near-field speech.

  python3 -I tools/asr-finetune/farfield.py <stage dir> --data DIR --corpus WORK --label HYP
          --check HYP --noise NOISE_DIR [--room ROOMSTAGE] [--variants 3] [--max-empty 0.1]

Inputs (all private, on the training host):
  --corpus WORK   a bench work directory (bench.py) whose manifest.jsonl lists the speech corpus
                  clips (iris-corpus: the owner's voice only) and whose hyp/ holds two decodes
  --label HYP     hypothesis name used as the training text: the recogniser's own decode of the
                  clean clip (no hotwords), so the tuned model keeps its spelling and punctuation
  --check HYP     a second recogniser (another model family); a clip is used only when the two
                  agree to within --max-wer words error rate, which drops both models' mistakes
  --noise DIR     room noise WAV windows (noise_bank.py); each becomes an empty-label clip, twice,
                  at two levels, and the number of empty clips is capped at --max-empty of the set
  --room STAGE    optional earlier room.py stage: its training room clips (labels from the live
                  recogniser, empty ones capped) and its room-dev part (held out) are copied

Writes <stage>/{train,corpus-dev,room-dev}/manifest.jsonl with audio beside them. The corpus clips
are rendered far-field by augment.py (reverberation, level drop to about -45 to -28 dBFS, room
noise); a tenth of the clips, chosen by a hash of the clip id, are held out as `corpus-dev`
(rendered once, same recipe) so training can be watched on speech it has not seen.
"""

import argparse
import hashlib
import json
import os
import pathlib
import random
import shutil
import sys

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.extend(str(d) for d in (_HERE.parent, _HERE))
import augment
import textmetrics


def read_jsonl(path):
    return [
        json.loads(x) for x in pathlib.Path(path).read_text().splitlines() if x.strip()
    ]


def write_jsonl(path, rows):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    os.chmod(path, 0o600)


def held_out(clip_id, share):
    """Whether a clip id falls in the held-out share (stable across runs)."""
    return (
        int(hashlib.sha256(clip_id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF < share
    )


def agreed(work, label, check, max_wer, min_words):
    """(manifest row, label text) of the clips both recognisers wrote, within max_wer of each other."""
    texts = {
        n: {r["id"]: r["text"] for r in read_jsonl(work / "hyp" / f"{n}.jsonl")}
        for n in (label, check)
    }
    out, stats = [], {"empty": 0, "short": 0, "disagree": 0}
    for r in read_jsonl(work / "manifest.jsonl"):
        a, b = texts[label].get(r["id"], ""), texts[check].get(r["id"], "")
        na, nb = textmetrics.normalize(a), textmetrics.normalize(b)
        if not na or not nb:
            stats["empty"] += 1
        elif len(na) < min_words:
            stats["short"] += 1
        else:
            e, n = textmetrics.word_errors(nb, na)
            if e / max(n, 1) > max_wer:
                stats["disagree"] += 1
            else:
                out.append((r, a))
    return out, stats


def parse(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("stage")
    ap.add_argument(
        "--data",
        required=True,
        help="the data directory the corpus manifest paths are relative to",
    )
    ap.add_argument("--corpus", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--check", required=True)
    ap.add_argument("--noise", required=True)
    ap.add_argument("--room", default="")
    ap.add_argument("--variants", type=int, default=3)
    ap.add_argument("--max-wer", type=float, default=0.2)
    ap.add_argument("--min-words", type=int, default=2)
    ap.add_argument("--max-empty", type=float, default=0.1)
    ap.add_argument("--dev-share", type=float, default=0.1)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument(
        "--level", default="-45,-28", help="far-field whole-clip level range, dBFS"
    )
    ap.add_argument("--noise-gain", default="0.3,1.0")
    ap.add_argument(
        "--clean",
        type=int,
        default=0,
        help="copies per training clip left as recorded (near field)",
    )
    return ap.parse_args(argv)


def render_corpus(a, kept, data, stage, bank, rng):
    """Far-field copies of the agreed corpus clips: {"train": rows, "corpus-dev": rows}."""
    level = tuple(float(v) for v in a.level.split(","))
    gain = tuple(float(v) for v in a.noise_gain.split(","))
    parts = {"train": [], "corpus-dev": []}
    for r, text in kept:
        part = "corpus-dev" if held_out(r["id"], a.dev_share) else "train"
        x = augment.read_wav(data / r["rel"])
        d = stage / part / "audio"
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        for k in range(1 if part == "corpus-dev" else a.variants + a.clean):
            name = f"{r['id']}-v{k}.wav"
            near = part == "train" and k >= a.variants
            far = x if near else augment.far_field(x, rng, bank, level, gain)
            augment.write_wav(d / name, far)
            parts[part].append({"audio_filepath": f"{part}/audio/{name}", "duration": r["secs"], "text": text,
                                "script": "corpus", "lang": ["en"]})  # fmt: skip
    return parts


def copy_room(room, stage):
    """The earlier room stage's training clips (rows returned) and its room-dev part."""
    rows = []
    for r in json.loads((room / "train-room.json").read_text()):
        dest = stage / "train" / "audio" / pathlib.Path(r["audio_filepath"]).name
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(room / r["audio_filepath"], dest)
        os.chmod(dest, 0o600)
        rows.append(dict(r, audio_filepath=f"train/audio/{dest.name}"))
    shutil.copytree(room / "room-dev", stage / "room-dev")
    return rows


def add_noise(a, train, stage):
    """Empty-label noise windows (two levels each) up to the cap on empty clips; room clips the
    live recogniser left empty count toward it."""
    import numpy as np

    n_empty = sum(1 for r in train if not r["text"].strip())
    allowed = int(a.max_empty * (len(train) - n_empty) / (1 - a.max_empty)) - n_empty
    files = sorted(pathlib.Path(a.noise).glob("*.wav"))
    random.Random(a.seed).shuffle(files)
    d = stage / "train" / "audio"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    added = 0
    for p in files:
        for k, gain_db in enumerate((0.0, 6.0)):
            if added >= allowed:
                return
            x = augment.read_wav(p)
            name = f"{p.stem}-g{k}.wav"
            augment.write_wav(d / name, np.clip(x * 10 ** (gain_db / 20), -1, 1))
            train.append({"audio_filepath": f"train/audio/{name}", "duration": round(len(x) / 16000, 3),
                          "text": "", "script": "noise", "lang": ["en"]})  # fmt: skip
            added += 1


def main(argv=None):
    a = parse(argv)
    import numpy as np

    data, work, stage = (
        pathlib.Path(a.data),
        pathlib.Path(a.corpus),
        pathlib.Path(a.stage),
    )
    if stage.exists():
        sys.exit(f"{stage} exists; give a new folder")
    stage.mkdir(parents=True, mode=0o700)
    kept, stats = agreed(work, a.label, a.check, a.max_wer, a.min_words)
    print(f"farfield.py: {len(kept)} corpus clips agreed, dropped {stats}")
    bank = [augment.read_wav(p) for p in sorted(pathlib.Path(a.noise).glob("*.wav"))]
    parts = render_corpus(a, kept, data, stage, bank, np.random.default_rng(a.seed))
    if a.room:
        parts["train"] += copy_room(pathlib.Path(a.room), stage)
    add_noise(a, parts["train"], stage)
    random.Random(a.seed).shuffle(parts["train"])
    for part, rows in parts.items():
        write_jsonl(stage / part / "manifest.jsonl", rows)
        empty = sum(1 for r in rows if not r["text"].strip())
        print(
            f"{part}: {len(rows)} clips, {sum(r['duration'] for r in rows) / 60:.1f} min, {empty} empty"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
