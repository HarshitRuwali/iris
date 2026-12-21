#!/usr/bin/env python3
"""Builds the personal wake-word dataset from the owner's private recordings. Standard library only.

    dataset.py inventory   [--data DIR] [--work DIR]   clips.jsonl: every clip and what is known of it
    dataset.py vp          [--data DIR] [--work DIR]   voiceprint score of every clip (live scorer, niced)
    dataset.py label       [--data DIR] [--work DIR]   manifest.jsonl: label, reason and fold per clip
    dataset.py stats       [--work DIR]                counts per source, label and fold

Everything it reads stays on this machine and everything it writes goes under `--work`
(default `~/.local/share/iris/wake-model/`, mode 0700): nothing leaves it except the clips a
later step copies to the GPU host. The label rules are `wakelib.label`; read its docstring for
the exact rules, and `README.md` for the sources.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import os
import socket
import sys
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wakelib as wl

DATA_DEFAULT = Path(os.environ.get("IRIS_DATA", Path.home() / ".local/share/iris"))
WORK_NAME = "wake-model"
TV_PIECE_S = 3.0
FOLDS = 4

#: Sources trained on in every fold and never scored: one sitting at the desk (not a test of the
#: room) and the TV alone (which also supplies the backgrounds for mixing into those clips).
TRAIN_ONLY = ("wake-sessions", "vp-tv")

#: Sources whose audio is his voice by where it came from (a take of him talking, the corpus
#: collector's own filter), as opposed to clips that may hold other voices.
HIS_CONTEXT = {"vp-free", "vp-tv-talk", "vp-music-talk", "corpus"}


def wav_seconds(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def ms_of(name: str) -> int:
    return int(name.split("-")[0].split(".")[0])


def _clip(source, path, ms, group, **kw):
    rec = {
        "id": f"{source}:{path.stem}",
        "source": source,
        "path": str(path),
        "ms": ms,
        "group": group,
        "audio_s": round(wav_seconds(path), 3),
        "text": "",
        "route": "",
        "name_at": "",
        "speaking": False,
        "guided": "",
        "his_context": source in HIS_CONTEXT,
        "in_enroll": False,
        "near_wake": False,
        "partition": "train",
    }
    rec.update(kw)
    return rec


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()


def _jsonl_dicts(path: Path) -> list[dict]:
    """The json lines of a file that parse (a missing file or a torn line gives none)."""
    out: list[dict] = []
    with contextlib.suppress(OSError):
        for line in path.read_text().splitlines():
            with contextlib.suppress(ValueError):
                out.append(json.loads(line))
    return out


def _inv_voice_samples(data: Path) -> list[dict]:
    """The relay's wake and command clips, with the listener's transcript."""
    vs = data / "voice-samples"
    texts = {
        d["file"]: d.get("text", "")
        for d in _jsonl_dicts(vs / "index.jsonl")
        if "file" in d
    }
    out = []
    for p in sorted(vs.glob("*.wav")):
        kind = "wake" if p.name.endswith("-wake.wav") else "command"
        ms = ms_of(p.name)
        out.append(
            _clip(
                f"voice-samples-{kind}",
                p,
                ms,
                wl.day_of(ms),
                text=texts.get(p.name, ""),
            )
        )
    return out


def _inv_misses_and_corpus(data: Path) -> list[dict]:
    """Empty captures kept before a wake, and the corpus collector's clips (his voice)."""
    out = []
    for p in sorted((data / "wake-misses").glob("*.wav")):
        ms = ms_of(p.name)
        out.append(_clip("wake-misses", p, ms, wl.day_of(ms), near_wake=True))
    for p in sorted((data / "corpus/clips").glob("*.wav")):
        ms = ms_of(p.name)
        out.append(_clip("corpus", p, ms, wl.day_of(ms)))
    return out


def _inv_guided(data: Path) -> list[dict]:
    """The guided wake sessions, labelled by their `labels.csv`."""
    out = []
    for sess in sorted((data / "wake-sessions").iterdir()):
        csv_path = sess / "labels.csv"
        if not csv_path.exists():
            continue
        with csv_path.open() as fh:
            rows = list(csv.DictReader(fh))
        for row in rows:
            p = sess / row["file"]
            if p.exists():
                out.append(
                    _clip(
                        "wake-sessions",
                        p,
                        0,
                        f"session-{sess.name}",
                        guided=row["label"],
                        text=row.get("phrase", ""),
                        his_context=True,
                    )
                )
    return out


def _cut_pieces(take: Path, seg_dir: Path) -> list[Path]:
    """Cut a take into TV_PIECE_S pieces (written once) and return their paths."""
    pieces = []
    with wave.open(str(take)) as w:
        sr, n = w.getframerate(), w.getnframes()
        params = (w.getnchannels(), w.getsampwidth(), sr)
        step = int(TV_PIECE_S * sr)
        for i, start in enumerate(range(0, n - step + 1, step)):
            out = seg_dir / f"tv-{take.stem}-{i:03d}.wav"
            if not out.exists():
                w.setpos(start)
                frames = w.readframes(step)
                with wave.open(str(out), "wb") as o:
                    o.setparams((*params, 0, "NONE", "not compressed"))
                    o.writeframes(frames)
            pieces.append(out)
    return pieces


def _inv_voiceprint(data: Path, work: Path) -> list[dict]:
    """The voiceprint takes: segments of him talking, and the TV alone cut into pieces."""
    out = []
    for name, source in (
        ("free-seg", "vp-free"),
        ("tv-talk-seg", "vp-tv-talk"),
        ("music-talk-seg", "vp-music-talk"),
    ):
        for p in sorted((data / "voiceprint" / name).rglob("*.wav")):
            out.append(_clip(source, p, ms_of(p.name), f"vp-{name}"))
    seg_dir = work / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    for take in sorted((data / "voiceprint/tv").glob("*.wav")):
        out.extend(_clip("vp-tv", p, 0, "vp-tv") for p in _cut_pieces(take, seg_dir))
    return out


def _inv_room(data: Path) -> list[dict]:
    """The room log: every utterance of the day directories."""
    out = []
    room = data / "room"
    for day in sorted(d for d in room.iterdir() if d.is_dir()):
        for j in sorted(day.glob("*.json"), key=lambda x: int(x.stem)):
            meta = _jsonl_dicts(j)
            if not meta:
                continue
            meta = meta[0]
            wav = day / meta.get("wav", j.stem + ".wav")
            if not wav.exists():
                continue
            ms = int(j.stem)
            out.append(
                _clip(
                    "room",
                    wav,
                    ms,
                    wl.block_of(ms),
                    text=meta.get("text", ""),
                    route=meta.get("route", ""),
                    name_at=meta.get("name_at", "") or "",
                    speaking=bool(meta.get("speaking")),
                )
            )
    return out


def _inv_read_v1(data: Path) -> list[dict]:
    """The held-out ASR reading take: test only, never trained on."""
    rv = data / "eval/read-v1"
    script = {d["id"]: d for d in _jsonl_dicts(rv / "script.jsonl") if "id" in d}
    out = []
    for man in sorted(rv.glob("takes/*/manifest.jsonl")):
        for d in _jsonl_dicts(man):
            p = Path(d["audio_filepath"])
            if not p.exists():
                continue
            kinds = [script.get(i, {}).get("kind", "") for i in d.get("lines", [])]
            rec = _clip(
                "read-v1",
                p,
                0,
                "read-v1",
                text=d.get("text", ""),
                partition="heldout",
                route="+".join(kinds),
            )
            rec["id"] = f"read-v1:{man.parent.name}:{p.stem}"
            out.append(rec)
    return out


def _mark_enrolled(data: Path, clips: list[dict]) -> None:
    """`in_enroll`: clips that are (byte for byte) in the voiceprint's enrolment directories."""
    enrolled = {
        _md5(p)
        for d in ("enroll", "enroll-free")
        for p in (data / "voiceprint" / d).glob("*.wav")
    }
    for c in clips:
        if c["source"] in ("wake-sessions", "vp-free", "vp-tv-talk", "vp-music-talk"):
            c["in_enroll"] = _md5(Path(c["path"])) in enrolled


def inventory(data: Path, work: Path) -> list[dict]:
    clips = (
        _inv_voice_samples(data)
        + _inv_misses_and_corpus(data)
        + _inv_guided(data)
        + _inv_voiceprint(data, work)
        + _inv_room(data)
        + _inv_read_v1(data)
    )
    _mark_enrolled(data, clips)
    mark_near_wake(clips)
    ids = [c["id"] for c in clips]
    if len(ids) != len(set(ids)):
        raise SystemExit("duplicate clip ids")
    return clips


def mark_near_wake(clips: list[dict]) -> None:
    """A room clip is `near_wake` when it ended-routed within PRE_WAKE_S before a room clip the
    listener woke on (route wake or bare), the clip itself not being a wake. Times are the clip
    file times, so the comparison is between clips of one log."""
    room = sorted((c for c in clips if c["source"] == "room"), key=lambda c: c["ms"])
    wake_times = [c["ms"] for c in room if c["route"] in ("wake", "bare")]
    j = 0
    for c in room:
        if c["route"] in ("wake", "bare"):
            continue
        while j < len(wake_times) and wake_times[j] <= c["ms"]:
            j += 1
        if j < len(wake_times) and wake_times[j] - c["ms"] <= wl.PRE_WAKE_S * 1000:
            c["near_wake"] = True


def read_jsonl(path: Path) -> list[dict]:
    out = []
    for line in path.read_text().splitlines():
        with contextlib.suppress(ValueError):
            out.append(json.loads(line))
    return out


def write_jsonl(path: Path, rows) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


# --- voiceprint scores -----------------------------------------------------------------------


def vp_one(sock_path: str, wav: str, timeout: float = 5.0) -> float | None:
    """One score from the live scorer: an absolute .wav path under the scorer's root, a newline,
    one line back (a score, `none` or `error ...`)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)  # nosafe: SAFE401
        s.sendall(wav.encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(256)
            if not chunk:
                break
            buf += chunk
    word = buf.decode().strip()
    try:
        return float(word)
    except ValueError:
        return None


def cmd_vp(data: Path, work: Path, pause_s: float) -> int:
    sock = os.environ.get("IRIS_VOICEPRINT_SOCKET") or str(
        Path(os.environ["XDG_RUNTIME_DIR"]) / "iris-voiceprint.sock"
    )
    clips = read_jsonl(work / "clips.jsonl")
    out_path = work / "vp.jsonl"
    done = {r["id"] for r in read_jsonl(out_path)} if out_path.exists() else set()
    todo = [c for c in clips if c["id"] not in done]
    print(f"vp: {len(todo)} to score, {len(done)} done", file=sys.stderr)
    root = data.resolve()
    with out_path.open("a") as fh:
        os.chmod(out_path, 0o600)
        for n, c in enumerate(todo):
            p = Path(c["path"]).resolve()
            try:
                p.relative_to(root)
            except ValueError:
                score = None
            else:
                try:
                    score = vp_one(sock, str(p))
                except OSError as e:
                    print(f"vp: scorer error {e}; stopping", file=sys.stderr)
                    return 1
            fh.write(json.dumps({"id": c["id"], "vp": score}) + "\n")
            fh.flush()
            time.sleep(pause_s)  # the relay's own check shares this socket
            if n % 500 == 0:
                print(f"vp: {n}/{len(todo)}", file=sys.stderr)
    return 0


# --- labels ----------------------------------------------------------------------------------


def read_v1_label(c: dict) -> tuple[str, str]:
    """The reading take is labelled from the script, not from a recogniser."""
    kinds = c["route"].split("+")
    called = [k for k in kinds if k in ("command", "question", "hinglish")]
    named = wl.says_name(c["text"])
    if "mention" in kinds and named and not called:
        return wl.SKIP, "read-mention"
    if called and named:
        return wl.POS, "read-script-call"
    if named:
        return wl.SKIP, "read-name-unclear"
    return wl.NEG_HIS, "read-script-talk"


def _label_row(c: dict) -> tuple[str, str]:
    if c["source"] == "read-v1":
        return read_v1_label(c)
    return wl.label(
        wl.Facts(
            source=c["source"],
            text=c["text"],
            teacher=c["teacher"],
            route=c["route"],
            name_at=c["name_at"],
            vp=c["vp"],
            audio_s=c["audio_s"],
            speaking=c["speaking"],
            guided=c["guided"],
            near_wake=c["near_wake"],
            his_context=c["his_context"],
        )
    )


def _assign_folds(rows: list[dict]) -> None:
    """Folds over the groups of the training partition; the weight of a group counts a positive
    ten times a negative minute, so every fold gets calls and room. Fold -1 is the held-out
    reading take (scored, never trained on); -2 is the guided session and the TV alone (trained on
    in every fold, never scored: one sitting at the desk is no test of the room)."""
    weights: dict[str, float] = {}
    for c in rows:
        if (
            c["partition"] != "train"
            or c["label"] == wl.SKIP
            or c["source"] in TRAIN_ONLY
        ):
            continue
        w = 10.0 if c["label"] == wl.POS else c["audio_s"] / 60.0
        weights[c["group"]] = weights.get(c["group"], 0.0) + w
    fold_of = wl.assign_folds(weights, FOLDS)
    for c in rows:
        if c["partition"] != "train":
            c["fold"] = -1
        elif c["source"] in TRAIN_ONLY:
            c["fold"] = -2
        else:
            c["fold"] = fold_of.get(c["group"], -1)


def cmd_label(work: Path) -> int:
    clips = read_jsonl(work / "clips.jsonl")
    vp_path, teacher_path = work / "vp.jsonl", work / "teacher.jsonl"
    vp = {r["id"]: r["vp"] for r in read_jsonl(vp_path)} if vp_path.exists() else {}
    teach = (
        {r["id"]: r.get("text", "") for r in read_jsonl(teacher_path)}
        if teacher_path.exists()
        else {}
    )
    rows = []
    for c in clips:
        c = dict(c)
        c["vp"] = vp.get(c["id"])
        c["teacher"] = teach.get(c["id"], "")
        c["label"], c["reason"] = _label_row(c)
        rows.append(c)
    _assign_folds(rows)
    by_fold: dict[int, set[str]] = {}
    for c in rows:
        if c["fold"] >= 0:
            by_fold.setdefault(c["fold"], set()).add(c["group"])
    leaks = wl.split_leaks(by_fold)
    if leaks:
        print(f"split leaks: {sorted(leaks)}", file=sys.stderr)
        return 1
    write_jsonl(work / "manifest.jsonl", rows)
    print(f"wrote {len(rows)} rows", file=sys.stderr)
    return cmd_stats(work)


def cmd_stats(work: Path) -> int:
    rows = read_jsonl(work / "manifest.jsonl")
    table: dict[tuple, list] = {}
    for r in rows:
        k = (r["source"], r["label"])
        t = table.setdefault(k, [0, 0.0])
        t[0] += 1
        t[1] += r["audio_s"]
    print(f"{'source':26s} {'label':10s} {'clips':>6s} {'min':>7s}")
    for (s, lab), (n, sec) in sorted(table.items()):
        print(f"{s:26s} {lab:10s} {n:6d} {sec / 60:7.1f}")
    fold = {}
    for r in rows:
        if r["fold"] >= 0:
            f = fold.setdefault(r["fold"], {})
            f[r["label"]] = f.get(r["label"], 0) + 1
    for k in sorted(fold):
        print("fold", k, dict(sorted(fold[k].items())))
    reasons = {}
    for r in rows:
        reasons[(r["label"], r["reason"])] = (
            reasons.get((r["label"], r["reason"]), 0) + 1
        )
    for (lab, why), n in sorted(reasons.items()):
        print(f"  {lab:10s} {why:42s} {n}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=["inventory", "vp", "label", "stats"])
    ap.add_argument("--data", type=Path, default=DATA_DEFAULT)
    ap.add_argument("--work", type=Path)
    ap.add_argument(
        "--pause", type=float, default=0.05, help="seconds between scorer calls"
    )
    a = ap.parse_args(argv)
    work = a.work or a.data / WORK_NAME
    work.mkdir(parents=True, exist_ok=True)
    os.chmod(work, 0o700)
    if a.step == "inventory":
        clips = inventory(a.data, work)
        write_jsonl(work / "clips.jsonl", clips)
        print(f"{len(clips)} clips", file=sys.stderr)
        return 0
    if a.step == "vp":
        return cmd_vp(a.data, work, a.pause)
    if a.step == "label":
        return cmd_label(work)
    return cmd_stats(work)


if __name__ == "__main__":
    sys.exit(main())
