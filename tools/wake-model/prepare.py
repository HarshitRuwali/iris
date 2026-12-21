#!/usr/bin/env python3
"""Stages clips for the GPU host. Standard library only; needs the `flac` command.

    prepare.py flac     [--work DIR]    FLAC copies of every clip under WORK/audio/ (lossless, niced)
    prepare.py teach    [--work DIR]    WORK/batch-teach/manifest.jsonl: every clip the teacher should hear
    prepare.py features [--work DIR]    WORK/batch-features/manifest.jsonl: every labelled clip, with
                                        the number of augmented variants each gets

The audio folder is what `gpu.py --audio` copies to the GPU host. The manifest `file` is the clip's
path inside it. Nothing here leaves the machine by itself.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wakelib as wl
from dataset import DATA_DEFAULT, WORK_NAME, read_jsonl, write_jsonl

#: Augmented variants per clip (variant 0 is the clip as recorded). A positive is rare, so it
#: gets the most; a name said by a TV is the hardest negative for the speaker-aware head.
VARIANTS = {
    wl.POS: 20,
    wl.TV_NAME: 10,
    wl.NEG_HIS: 5,
    wl.NEG_OTHER: 4,
}
#: Labels that never reach the features step.
HELD_OUT_VARIANTS = 1  # the held-out reading take is scored as recorded


def audio_name(clip_id: str) -> str:
    """A file name for a clip id: the id is unique, but may hold characters a path should not."""
    h = hashlib.sha1(clip_id.encode(), usedforsecurity=False).hexdigest()[:10]
    return f"{h}.flac"


def cmd_flac(work: Path) -> int:
    out = work / "audio"
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)
    clips = read_jsonl(work / "clips.jsonl")
    done = 0
    for c in clips:
        dst = out / audio_name(c["id"])
        if dst.exists():
            continue
        tmp = dst.with_suffix(".part.flac")
        subprocess.run(
            ["flac", "-s", "-f", "--best", "-o", str(tmp), c["path"]], check=True
        )
        os.chmod(tmp, 0o600)
        tmp.replace(dst)
        done += 1
    print(f"flac: {done} encoded, {len(clips)} clips in total", file=sys.stderr)
    return 0


def cmd_teach(work: Path) -> int:
    clips = read_jsonl(work / "clips.jsonl")
    rows = [
        {"id": c["id"], "file": audio_name(c["id"])}
        for c in clips
        if not c["speaking"] and c["source"] != "read-v1"
    ]
    batch = work / "batch-teach"
    batch.mkdir(exist_ok=True)
    write_jsonl(batch / "manifest.jsonl", rows)
    print(f"teach: {len(rows)} clips", file=sys.stderr)
    return 0


def cmd_features(work: Path) -> int:
    rows = []
    for c in read_jsonl(work / "manifest.jsonl"):
        if c["label"] == wl.SKIP:
            continue
        held = c["partition"] == "heldout"
        n = HELD_OUT_VARIANTS if held else VARIANTS.get(c["label"], 1)
        rows.append(
            {
                "id": c["id"],
                "file": audio_name(c["id"]),
                "label": c["label"],
                "fold": c["fold"],
                "vp": c["vp"],
                "source": c["source"],
                "group": c["group"],
                "audio_s": c["audio_s"],
                "variants": n,
                # backgrounds for the mix: other voices and the room, never the owner's own calls
                "bg": c["label"] == wl.NEG_OTHER and not held and c["audio_s"] >= 1.5,
            }
        )
    batch = work / "batch-features"
    batch.mkdir(exist_ok=True)
    write_jsonl(batch / "manifest.jsonl", rows)
    total = sum(r["variants"] for r in rows)
    print(f"features: {len(rows)} clips, {total} variants", file=sys.stderr)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=["flac", "teach", "features"])
    ap.add_argument("--work", type=Path, default=DATA_DEFAULT / WORK_NAME)
    a = ap.parse_args(argv)
    return {"flac": cmd_flac, "teach": cmd_teach, "features": cmd_features}[a.step](
        a.work
    )


if __name__ == "__main__":
    sys.exit(main())
