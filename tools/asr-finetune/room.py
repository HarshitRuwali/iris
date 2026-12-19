#!/usr/bin/env python3
"""Room clips for fine-tuning: everyday audio the model must keep handling as it does today.

  python3 -I tools/asr-finetune/room.py pick  <work dir> [--data DIR] [--train N] [--dev N]
                                              [--seed S]
  python3 -I tools/asr-bench/bench.py decode --out <work dir> --name live --model <live model> \\
          --env HOTWORDS_FILE=... --env HOTWORDS_SCORE=... --env BPE_VOCAB=...
  python3 -I tools/asr-finetune/room.py stage <work dir> <stage dir> --hyp live [--max-empty F]

A fine-tune on reading takes alone learns the takes' habits: in the first one most lines began
with "Iris", and the tuned model wrote the name on TV and on noise (85 false wakes on the bench
against the live model's 17). Room clips mixed into training hold the model to the live
model's own output on everyday audio (self-distillation): the label of a room clip is what the
live recogniser writes for it, empty included.

`pick` chooses saved captures (`voice-samples/*.wav`, and `debug-empty/*.wav`, captures the
live listener returned nothing for, mostly TV and noise) that the speech bench does not use
(`eval/asr-bench/manifest.jsonl`), seeded, half from each pool, 0.3 to 25 s long. It writes a
bench-format `manifest.jsonl` (with `split`: `room` to train on, `room-dev` held out for
choosing settings) and `root.txt` into the work directory, so `bench.py decode` can label them.

`stage` adds the labelled `room` clips to `<stage>/train/manifest.jsonl` (script `room`, so
they never join the `dev` part), with empty labels capped at --max-empty of them (default 0.1:
an empty label is often speech the live model missed, and a run with half of them empty
learned to drop speech), and writes `<stage>/room-dev/manifest.jsonl`, copying each clip
beside its manifest as prep.py does. Private voice data: the work and stage directories stay
under the data directory or on the training host, never in a repo, the vault or a hosted
service.
"""

import argparse
import json
import os
import pathlib
import random
import shutil
import sys
import wave

POOLS = ("voice-samples", "debug-empty")
MIN_S, MAX_S = 0.3, 25.0


def read_jsonl(path):
    return [
        json.loads(x) for x in pathlib.Path(path).read_text().splitlines() if x.strip()
    ]


def write_jsonl(path, rows):
    path = pathlib.Path(path)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    os.chmod(path, 0o600)


def private_dir(path):
    path = pathlib.Path(path).expanduser()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def seconds(path):
    """Length of a 16 kHz mono 16-bit WAV, or None for anything else."""
    try:
        with wave.open(str(path)) as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
                return None
            return w.getnframes() / w.getframerate()
    except (wave.Error, EOFError, OSError):
        return None


def candidates(data, pool, used):
    """(rel, secs) of the pool's clips the bench does not use, of usable length, sorted."""
    out = []
    for p in sorted((data / pool).glob("*.wav")):
        rel = f"{pool}/{p.name}"
        if rel in used:
            continue
        s = seconds(p)
        if s is not None and MIN_S <= s <= MAX_S:
            out.append((rel, s))
    return out


def pick(data, n_train, n_dev, seed):
    """Rows for the work manifest: n_train + n_dev clips, split evenly over the pools."""
    used = {r["rel"] for r in read_jsonl(data / "eval/asr-bench/manifest.jsonl")}
    rng = random.Random(seed)
    rows = []
    for i, pool in enumerate(POOLS):
        share_t = n_train // len(POOLS) + (i < n_train % len(POOLS))
        share_d = n_dev // len(POOLS) + (i < n_dev % len(POOLS))
        found = candidates(data, pool, used)
        if len(found) < share_t + share_d:
            raise SystemExit(
                f"room.py: {pool} has {len(found)} usable clips, need {share_t + share_d}"
            )
        chosen = rng.sample(found, share_t + share_d)
        for k, (rel, s) in enumerate(chosen):
            split = "room" if k < share_t else "room-dev"
            rows.append({"id": f"room-{pool}-{pathlib.Path(rel).stem}", "rel": rel, "secs": round(s, 3),
                         "source": pool, "split": split})  # fmt: skip
    return rows


def cap_empty(rows, labels, share):
    """The training rows with empty labels limited to `share` of the result (first ones kept).
    An empty label is often speech the live recogniser missed, so many of them teach the model
    to drop speech: the first room run, about half empty, lost 71 clips of speech on the bench
    against the live model's 23."""
    full = [r for r in rows if labels[r["id"]].strip()]
    empty = [r for r in rows if not labels[r["id"]].strip()]
    allowed = int(share * len(full) / (1 - share)) if share < 1 else len(empty)
    keep = {r["id"] for r in full + empty[:allowed]}
    return [r for r in rows if r["id"] in keep]


def stage_rows(work, data, stage, hyp, max_empty=1.0):
    """Stage the labelled room clips; returns {split: count}. `max_empty` caps the share of
    empty labels among the training clips (the held-out clips are all kept)."""
    labels = {r["id"]: r["text"] for r in read_jsonl(work / "hyp" / f"{hyp}.jsonl")}
    rows = read_jsonl(work / "manifest.jsonl")
    for r in rows:
        if r["id"] not in labels:
            raise SystemExit(f"room.py: no label for {r['id']} in hyp/{hyp}.jsonl")
    train = cap_empty([r for r in rows if r["split"] == "room"], labels, max_empty)
    rows = train + [r for r in rows if r["split"] != "room"]
    parts = {"room": [], "room-dev": []}
    for r in rows:
        part = "train" if r["split"] == "room" else "room-dev"
        dest_dir = stage / part / "audio"
        dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = f"{r['id']}.wav"
        shutil.copyfile(data / r["rel"], dest_dir / name)
        os.chmod(dest_dir / name, 0o600)
        parts[r["split"]].append({"audio_filepath": f"{part}/audio/{name}", "duration": r["secs"],
                                  "text": labels[r["id"]], "script": "room", "lang": ["en"]})  # fmt: skip
    train = stage / "train" / "manifest.jsonl"
    kept = [x for x in read_jsonl(train) if x.get("script") != "room"]
    write_jsonl(train, kept + parts["room"])
    private_dir(stage / "room-dev")
    write_jsonl(stage / "room-dev" / "manifest.jsonl", parts["room-dev"])
    return {k: len(v) for k, v in parts.items()}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pick", help="choose room clips into a work directory")
    p.add_argument("work")
    p.add_argument("--data", default=str(pathlib.Path.home() / ".local/share/iris"))
    p.add_argument("--train", type=int, default=600)
    p.add_argument("--dev", type=int, default=240)
    p.add_argument("--seed", type=int, default=20261212)
    s = sub.add_parser("stage", help="add the labelled room clips to a prep.py stage")
    s.add_argument("work")
    s.add_argument("stage")
    s.add_argument("--data", default=str(pathlib.Path.home() / ".local/share/iris"))
    s.add_argument(
        "--hyp", required=True, help="hypothesis name under <work>/hyp to use as labels"
    )
    s.add_argument(
        "--max-empty",
        type=float,
        default=0.1,
        help="largest share of empty labels among the training room clips (default 0.1)",
    )
    a = ap.parse_args(argv)
    data = pathlib.Path(a.data).expanduser()
    work = private_dir(a.work)
    if a.cmd == "pick":
        rows = pick(data, a.train, a.dev, a.seed)
        write_jsonl(work / "manifest.jsonl", rows)
        (work / "root.txt").write_text(str(data) + "\n")
        mins = sum(r["secs"] for r in rows) / 60
        print(f"room.py: {len(rows)} clips, {mins:.1f} min, in {work}")
    else:
        counts = stage_rows(
            work, data, pathlib.Path(a.stage).expanduser(), a.hyp, a.max_empty
        )
        print(
            f"room.py: staged {counts['room']} training and {counts['room-dev']} held-out room clips"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
