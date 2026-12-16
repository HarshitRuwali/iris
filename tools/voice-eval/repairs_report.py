#!/usr/bin/env python3
"""Report on the repairs store, and export its labelled pairs as an ASR manifest.

    python3 -I tools/voice-eval/repairs_report.py [--dir DIR] [--export MANIFEST]

The relay writes one line to `repairs.jsonl` (and copies the session's recording next to it) for
every request whose words heard and words acted on differ: a fast tier repair, a question
asked, an act on the context, an alias or bent command that ran. See "The repairs store" in
docs/voice/corpus-and-eval.md for the fields. A later `amend` line for the same `heard_ms`
(his stop, no, undo or don't, or another command of the same family, within IRIS_UNDO_S)
turns the record into `corrected`, which is never a label.

The report prints counts by how, by outcome and by intent, and the share of records that
are a label (`label_ok`: the command ran or was confirmed, was not corrected and has a
`label_text`). With --export it writes the label_ok pairs as a NeMo manifest (one JSON object
per line: audio_filepath, duration, text), the format tools/asr-finetune/prep.py reads and
writes; `text` is `label_text`, the words close to what was said, never `understood` (what he
meant, often a paraphrase), spelled as the model writes it (numbers spelled out, prep.spoken). The audio
paths are absolute paths into the store. Nothing is uploaded and no file in the store is
changed; the store is never pruned by age, so the audio stays as long as he keeps it.

DIR defaults to IRIS_REPAIR_LOG_DIR, else ~/.local/share/iris/corpus/repairs."""

import argparse
import collections
import json
import os
import pathlib
import sys
import wave

TOOLS = pathlib.Path(__file__).resolve().parents[1]
FILE = "repairs.jsonl"


def default_dir():
    explicit = os.environ.get("IRIS_REPAIR_LOG_DIR")
    if explicit:
        return pathlib.Path(explicit).expanduser()
    return pathlib.Path.home() / ".local/share/iris/corpus/repairs"


def read_records(folder):
    """The records of `folder`, one per heard_ms (the first line), with each `amend` line
    folded in (a later amendment sets outcome and label_ok on the record). Lines that are not
    JSON objects are skipped."""
    path = pathlib.Path(folder) / FILE
    records, order = {}, []
    if not path.is_file():
        return []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            print("repairs_report: skipped a line that is not JSON", file=sys.stderr)
            continue
        if not isinstance(row, dict) or "heard_ms" not in row:
            continue
        key = row["heard_ms"]
        if row.get("amend"):
            if key in records:
                records[key]["outcome"] = row.get("outcome", "corrected")
                records[key]["label_ok"] = bool(row.get("label_ok", False))
            continue
        if key not in records:
            order.append(key)
        records[key] = dict(row)
    return [records[k] for k in order]


def counts(records, field):
    return collections.Counter(str(r.get(field, "")) or "(none)" for r in records)


def report(records):
    """The text of the report."""
    total = len(records)
    ok = sum(1 for r in records if r.get("label_ok"))
    lines = [f"repairs: {total}"]
    for field in ("how", "outcome", "intent", "music"):
        lines.append(f"by {field}:")
        for key, n in sorted(counts(records, field).items()):
            lines.append(f"  {key:<16} {n}")
    share = f"{100 * ok / total:.0f}%" if total else "n/a"
    lines.append(f"label_ok: {ok} of {total} ({share})")
    return "\n".join(lines)


def duration_s(path):
    """Seconds in the WAV at `path`, None when it is missing or not a WAV."""
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (OSError, EOFError, wave.Error):
        return None


def spoken(text):
    """`text` as the speech model writes it: prep.spoken (numbers and known tokens spelled
    out), lower case; the text itself when the fine-tune tooling is not beside this file."""
    sys.path[:0] = [str(TOOLS), str(TOOLS / "asr-finetune")]
    try:
        import prep  # the same spelling the training manifests use

        return prep.spoken(text).lower()
    except ImportError:
        return text.lower()
    finally:
        del sys.path[:2]


def private_opener(path, flags):
    """open() opener: the manifest is created mode 0600."""
    return os.open(path, flags, 0o600)  # nosafe: SAFE401


def manifest_rows(records, folder):
    """([rows], skipped): a NeMo manifest row for every label_ok record whose recording is in
    `folder` and is a readable WAV; `skipped` counts the label_ok records that are not."""
    rows, skipped = [], 0
    for r in records:
        if not r.get("label_ok") or not r.get("label_text"):
            continue
        wav = pathlib.Path(folder) / str(r.get("wav") or "")
        secs = duration_s(wav) if r.get("wav") else None
        if secs is None:
            skipped += 1
            continue
        rows.append(
            {
                "audio_filepath": str(wav.resolve()),
                "duration": round(secs, 3),
                "text": spoken(r["label_text"]),
            }
        )
    return rows, skipped


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--dir", default=None, help="the repairs store (default: see above)"
    )
    ap.add_argument(
        "--export", metavar="MANIFEST", help="write the label_ok pairs here"
    )
    args = ap.parse_args(argv)
    folder = pathlib.Path(args.dir).expanduser() if args.dir else default_dir()
    records = read_records(folder)
    print(report(records))
    if args.export:
        rows, skipped = manifest_rows(records, folder)
        out = pathlib.Path(args.export)
        with open(out, "w", encoding="utf-8", opener=private_opener) as f:
            f.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        print(f"exported {len(rows)} pairs to {out} ({skipped} without a readable WAV)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
