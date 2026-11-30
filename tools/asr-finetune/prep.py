#!/usr/bin/env python3
"""Stage the fine-tuning and evaluation sets for the speech model, as NeMo manifests.

  python3 -I tools/asr-finetune/prep.py <stage dir> [--lang en|all] [--data DIR]

Reads, from the data directory (default ~/.local/share/iris):
  train/<script>/takes/*/manifest.jsonl  training clips (tools/reading/cut_lines.py)
  eval/read-v1/takes/*/manifest.jsonl    the held-out reading take: evaluation only
  eval/asr-bench/{manifest,silver}.jsonl everyday clips with consensus labels (agree, close)

Writes <stage dir>/{train,read-v1,bench}/manifest.jsonl with audio paths relative to the stage
dir and the clips beside them, so the folder can be copied to the training host as it is.
A clip is used for training only when every script line in it has the requested language
(`lang` in the script; lines without one count as `en`). Training text is the script text
with numbers spelled out, as the model writes them. Private voice data: never into a repo,
the vault or an external service.
"""

import argparse
import json
import os
import pathlib
import re
import shutil
import sys

ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
TENS = [
    "_",
    "_",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
]
SPOKEN = {"T3": "T three", "A5000": "A five thousand"}


def under_thousand(n):
    """English words for 0 < n < 1000."""
    parts = []
    if n >= 100:
        parts.append(ONES[n // 100] + " hundred")
        n %= 100
    if n >= 20:
        parts.append(TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10]))
    elif n:
        parts.append(ONES[n])
    return " ".join(parts)


def words_for(n):
    """English words for 0 <= n < 1,000,000."""
    if n == 0:
        return ONES[0]
    high, low = divmod(n, 1000)
    parts = [under_thousand(high) + " thousand"] if high else []
    if low:
        parts.append(under_thousand(low))
    return " ".join(parts)


def spoken(text):
    """Script text as the model writes it: known tokens and numbers spelled out."""
    for k, v in SPOKEN.items():
        text = re.sub(rf"\b{re.escape(k)}\b", v, text)
    return re.sub(r"\b\d{1,6}\b", lambda m: words_for(int(m.group())), text)


def read_jsonl(path):
    return [
        json.loads(x) for x in pathlib.Path(path).read_text().splitlines() if x.strip()
    ]


def stage_clip(src, dest_dir, name):
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = dest_dir / name
    shutil.copyfile(src, dest)
    os.chmod(dest, 0o600)
    return dest


def write_manifest(stage, part, rows):
    out = stage / part / "manifest.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    os.chmod(out, 0o600)
    secs = sum(r["duration"] for r in rows)
    print(f"{part}: {len(rows)} clips, {secs / 60:.1f} min")


def take_rows(stage, part, script, man, lang):
    """Rows for the clips of one take whose lines all have language `lang` (or any, `all`)."""
    langs = {d["id"]: d.get("lang", "en") for d in read_jsonl(script)}
    rows = []
    for r in read_jsonl(man):
        clip_langs = {langs.get(i, "en") for i in r["lines"]}
        if lang != "all" and clip_langs != {lang}:
            continue
        name = f"{script.parent.name}-{man.parent.name}-{pathlib.Path(r['audio_filepath']).name}"
        stage_clip(r["audio_filepath"], stage / part / "audio", name)
        rows.append({"audio_filepath": f"{part}/audio/{name}", "duration": r["duration"],
                     "text": spoken(r["text"]), "lang": sorted(clip_langs),
                     "script": script.parent.name, "lines": r["lines"]})  # fmt: skip
    return rows


def reading_rows(stage, part, root, lang):
    """Rows for every clip of every take of every script folder under `root`."""
    rows = []
    for script in sorted(root.glob("*/script.jsonl")):
        for man in sorted(script.parent.glob("takes/*/manifest.jsonl")):
            rows += take_rows(stage, part, script, man, lang)
    return rows


def bench_rows(stage, data):
    bench = data / "eval/asr-bench"
    silver = {d["id"]: d for d in read_jsonl(bench / "silver.jsonl")}
    rows = []
    for m in read_jsonl(bench / "manifest.jsonl"):
        s = silver.get(m["id"])
        if not s or s["tier"] not in ("agree", "close") or not s["label"].strip():
            continue
        name = f"{m['id']}.wav"
        stage_clip(data / m["rel"], stage / "bench" / "audio", name)
        rows.append({"audio_filepath": f"bench/audio/{name}", "duration": m["secs"], "text": s["label"],
                     "source": m["source"], "tier": s["tier"]})  # fmt: skip
    return rows


def main():
    ap = argparse.ArgumentParser(
        description="Stage fine-tuning and evaluation manifests."
    )
    ap.add_argument("stage")
    ap.add_argument("--lang", default="en", help="training language: en, hi-en or all")
    ap.add_argument("--data", default=str(pathlib.Path.home() / ".local/share/iris"))
    a = ap.parse_args()
    data = pathlib.Path(a.data)
    stage = pathlib.Path(a.stage)
    if stage.exists():
        sys.exit(f"{stage} exists; give a new folder")
    stage.mkdir(parents=True, mode=0o700)
    write_manifest(stage, "train", reading_rows(stage, "train", data / "train", a.lang))
    write_manifest(stage, "read-v1", held_out_rows(stage, data))
    write_manifest(stage, "bench", bench_rows(stage, data))


def held_out_rows(stage, data):
    """The read-v1 clips, every language, for evaluation only."""
    script = data / "eval/read-v1/script.jsonl"
    rows = []
    for man in sorted(script.parent.glob("takes/*/manifest.jsonl")):
        rows += take_rows(stage, "read-v1", script, man, "all")
    return rows


if __name__ == "__main__":
    main()
