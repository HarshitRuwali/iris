#!/usr/bin/env python3
"""Offline benchmark of the wake-word heads against the current wake rule.

    bench.py table --work DIR --results DIR     recall and false accepts, as Markdown
    bench.py cost  --work DIR --results DIR     CPU per second of audio on this machine
    bench.py review --work DIR --results DIR    the clips to check by ear (stays in DIR)

`--work` is the dataset folder (`manifest.jsonl`), `--results` the folder `train.py` wrote
(`oof-<kind>.jsonl`, `heldout-<kind>.jsonl`, `<kind>.npz`). Needs numpy; `cost` also needs
onnxruntime and the two openWakeWord models in `WORK/models/`.

Every table row is measured on clips scored by a model that never saw the clip's day or session
(out-of-fold), apart from the reading take, scored by the final model.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import benchlib as bl
import wakelib as wl

FA_TARGETS = (
    1.0,
    0.25,
)  # false accepts per hour of room audio the operating points allow
KINDS = ("generic", "speaker")


def read_jsonl(path: Path) -> list[dict]:
    out = []
    for line in path.read_text().splitlines():
        with contextlib.suppress(ValueError):
            out.append(json.loads(line))
    return out


def busy_counts(manifest: dict[str, dict]) -> dict[str, int]:
    """Room log: for every clip, the number of other utterances with words in the 15 s before it
    that were not themselves wakes (the listener's `busy` count). Clips of the same log only."""
    room = sorted(
        (m for m in manifest.values() if m["source"] == "room"), key=lambda m: m["ms"]
    )
    out: dict[str, int] = {}
    lo = 0
    for i, m in enumerate(room):
        while room[lo]["ms"] < m["ms"] - 15000:
            lo += 1
        out[m["id"]] = sum(
            1
            for p in room[lo:i]
            if p["route"] in ("ignored", "heard")
            and p["text"].strip()
            and not p["speaking"]
        )
    return out


def local_hour(ms: int, offset_h: float = wl.DEFAULT_UTC_OFFSET_H) -> float:
    """Hours past local midnight of the room log's first day (the log starts in the afternoon, so
    a clip before 14:00 belongs to the next morning and counts 24 and up)."""
    import datetime

    t = datetime.datetime.fromtimestamp(
        ms / 1000, datetime.timezone(datetime.timedelta(hours=offset_h))
    )
    h = t.hour + t.minute / 60.0
    return h + 24.0 if h < 14.0 else h


def clips_for(work: Path, results: Path, kind: str, which: str) -> list[bl.Clip]:
    manifest = {r["id"]: r for r in read_jsonl(work / "manifest.jsonl")}
    busy = busy_counts(manifest)
    rows = read_jsonl(results / f"{which}-{kind}.jsonl")
    out = []
    for r in rows:
        m = manifest[r["id"]]
        out.append(
            bl.Clip(
                id=r["id"],
                label=r["label"],
                source=r["source"],
                reason=m["reason"],
                score=r["score"],
                vp=m["vp"],
                audio_s=m["audio_s"],
                rule_woke=bl.rule_woke(m["source"], m["route"]),
                busy_n=busy.get(r["id"]),
                local_hour=local_hour(m["ms"]) if m["source"] == "room" else math.nan,
                text_has_name=wl.says_name(m["text"]),
                fold=m["fold"],
            )
        )
    return out


def pct(x: float) -> str:
    return "n/a" if math.isnan(x) else f"{100 * x:.0f}%"


def ci(row: dict) -> str:
    return f"{row['hits']}/{row['n']} ({pct(row['recall'])}, {pct(row['lo'])} to {pct(row['hi'])})"


def room_wall_hours(clips: list[bl.Clip], film: bool) -> float:
    """Wall-clock hours the room log covers (or the film window), for a rate per hour of day."""
    hrs = [
        c.local_hour
        for c in clips
        if c.source == "room" and not math.isnan(c.local_hour)
    ]
    if not hrs:
        return math.nan
    return (bl.FILM_END_H - bl.FILM_START_H) if film else (max(hrs) - min(hrs))


RECALL_SETS = (
    "all",
    "desk_samples",
    "quiet",
    "busy",
    "caught",
    "not_woken",
    "misheard",
    "film",
)
FA_SETS = ("room_all", "room_film", "his_other", "other_voices")


def _op_point(clips: list[bl.Clip], det: str, target: float) -> list[str]:
    """The rows of one detector at the threshold that keeps room false accepts within `target`."""
    th = bl.threshold_at_rate(clips, det, "room_all", target)
    wall = {
        "room_all": room_wall_hours(clips, film=False),
        "room_film": room_wall_hours(clips, film=True),
    }
    lines = [
        f"**{det}, threshold {th:.3f} (room false accepts at most {target}/h of captured audio)**\n",
        "| set | n | result |",
        "|---|---|---|",
    ]
    for sub in RECALL_SETS:
        row = bl.recall_row(clips, det, th, sub)
        lines.append(f"| recall: {sub} | {row['n']} | {ci(row)} |")
    for sub in FA_SETS:
        r = bl.fa_row(clips, det, th, sub, wall.get(sub))
        wall_txt = (
            ""
            if r["per_wall_h"] != r["per_wall_h"]
            else f", {r['per_wall_h']:.2f}/h wall clock"
        )
        lines.append(
            f"| false accepts: {sub} | {r['n']} clips, {r['audio_h']:.2f} h | "
            f"{r['hits']} ({r['per_audio_h']:.2f}/h of audio{wall_txt}) |"
        )
    for reason in sorted({c.reason for c in clips if c.label == wl.POS}):
        row = bl.recall_row(clips, det, th, f"reason:{reason}")
        lines.append(f"| recall by label reason: {reason} | {row['n']} | {ci(row)} |")
    tv = bl.tv_name_row(clips, det, th)
    lines.append(
        f"| name said by others (probable) | {tv['n']} | fires on {tv['hits']} |"
    )
    lines.append("")
    return lines


def _heldout_line(work: Path, results: Path, kind: str, th: float) -> list[str]:
    if not (results / f"heldout-{kind}.jsonl").exists():
        return []
    held = clips_for(work, results, kind, "heldout")
    pos = [c for c in held if c.label == wl.POS]
    neg = [c for c in held if c.label in (wl.NEG_HIS, wl.NEG_OTHER)]
    text = (
        f"Reading take (held out, final model, threshold {th:.3f}): calls "
        f"{sum(c.score >= th for c in pos)}/{len(pos)}, talk lines firing "
        f"{sum(c.score >= th for c in neg)}/{len(neg)}\n"
    )
    return [text]


def _rule_section(clips: list[bl.Clip]) -> list[str]:
    pos = [c for c in clips if c.label == wl.POS]
    caught = sum(c.rule_woke for c in pos)
    neg = [c for c in clips if c.label in (wl.NEG_HIS, wl.NEG_OTHER) and c.rule_woke]
    text = (
        f"Calls known to be his: {len(pos)}; the rule woke on {caught} "
        f"({pct(caught / len(pos))}). The rest are calls it missed or heard as another word. "
        "Calls it missed with no repeat shortly after are not in the set, so this recall is an upper bound.\n"
    )
    return [
        "### current rule, as logged\n",
        text,
        f"Negative clips the rule woke on: {len(neg)}\n",
    ]


def table(work: Path, results: Path) -> str:
    lines: list[str] = []
    for kind in KINDS:
        if not (results / f"oof-{kind}.jsonl").exists():
            continue
        clips = clips_for(work, results, kind, "oof")
        lines.append(f"### {kind} head, out-of-fold\n")
        for target in FA_TARGETS:
            for det in ("model", "model+vp"):
                lines += _op_point(clips, det, target)
        th = bl.threshold_at_rate(clips, "model", "room_all", FA_TARGETS[0])
        lines += _heldout_line(work, results, kind, th)
    if (results / "oof-generic.jsonl").exists():
        lines += _rule_section(clips_for(work, results, KINDS[0], "oof"))
    return "\n".join(lines)


def cost(work: Path, results: Path, seconds: float = 120.0) -> str:
    sys.path.insert(0, str(HERE))
    from features import CHUNK, SR, Embedder, Stream, read_audio
    from heads_np import NumpyHead

    manifest = [
        r
        for r in read_jsonl(work / "manifest.jsonl")
        if r["source"] == "room" and r["label"] != wl.SKIP
    ]
    x = np.concatenate([read_audio(r["path"]) for r in manifest[:600]])[
        : int(seconds * SR)
    ]
    x = x[: len(x) // CHUNK * CHUNK]
    out = []
    for kind in KINDS:
        npz = results / f"{kind}.npz"
        if not npz.exists():
            continue
        head = NumpyHead(str(npz))
        stream = Stream(Embedder(work / "models", threads=1))
        embs: list[np.ndarray] = []
        t_front = t_head = 0.0
        c0 = time.process_time()
        for i in range(0, len(x), CHUNK):
            a = time.process_time()
            e = stream.push(x[i : i + CHUNK])
            t_front += time.process_time() - a
            embs.append(e)
            if len(embs) >= 16:
                b = time.process_time()
                head.logit(np.stack(embs[-16:]), 0.3)
                t_head += time.process_time() - b
        total = time.process_time() - c0
        dur = len(x) / SR
        out.append(
            f"{kind}: {dur:.0f} s of audio, {100 * total / dur:.2f}% of one core "
            f"(mel + embedding {100 * t_front / dur:.2f}%, head in numpy {100 * t_head / dur:.2f}%)"
        )
    return "\n".join(out)


def review(work: Path, results: Path, top: int = 40) -> str:
    """The clips most worth hearing: loudest false accepts and the calls the model misses most."""
    manifest = {r["id"]: r for r in read_jsonl(work / "manifest.jsonl")}
    rows = read_jsonl(results / "oof-generic.jsonl")
    lines = ["id,label,reason,score,vp,audio_s,listener_text,teacher_text"]

    def add(r):
        m = manifest[r["id"]]
        txt = m["text"].replace('"', "'")
        tch = m["teacher"].replace('"', "'")
        lines.append(
            f'{r["id"]},{r["label"]},{m["reason"]},{r["score"]:.3f},{m["vp"]},{m["audio_s"]},"{txt}","{tch}"'
        )

    for r in sorted(
        (r for r in rows if r["label"] in ("neg_his", "neg_other")),
        key=lambda r: -r["score"],
    )[:top]:
        add(r)
    for r in sorted((r for r in rows if r["label"] == "pos"), key=lambda r: r["score"])[
        :top
    ]:
        add(r)
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=["table", "cost", "review"])
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--results", type=Path, required=True)
    a = ap.parse_args(argv)
    print({"table": table, "cost": cost, "review": review}[a.step](a.work, a.results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
