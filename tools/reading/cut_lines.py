#!/usr/bin/env python3
"""Cut a reading take into training clips whose transcripts are exact script lines.

The take (record-reading.py) is split at its pauses, each piece is transcribed with the
listener's own recogniser (`iris-listen --transcribe`), and the transcripts are aligned word by
word with the script in reading order. A piece becomes a clip only when its aligned script
words are exactly one or more whole lines, so the clip's label is the script text as written,
never the recogniser's guess. Pieces that start or end inside a line are left out and counted.

  python3 -I tools/reading/cut_lines.py <take dir> <script.jsonl> [--model DIR] [--dry-run]

Writes into <take dir>: clips/<n>.wav and manifest.jsonl (one line per clip: audio_filepath,
duration, text, lines, hyp, cer), mode 0600. Private voice data: never into a repo, the vault
or an external service.
"""

import argparse
import array
import json
import os
import pathlib
import re
import subprocess
import sys
import wave

RATE = 16000
FRAME_S = 0.02
MIN_GAP_S = 0.45  # a pause at least this long ends a piece
MIN_PIECE_S = 0.4
MAX_GROUP_S = 20.0  # a training clip is at most this long
PAD_S = 0.15
FLOOR_PERCENTILE = 0.2
MARGIN = 3.5  # speech is this many times the noise floor's level
MAX_CER = (
    0.8  # further than this from its label means a misalignment or a misread: left out
)
MAX_REPLY_LINES = 1000  # log lines skipped before a TEXT line, at most
HOME = pathlib.Path.home()
DEFAULT_MODEL = (
    HOME
    / "Developer/feasibility/models/sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming"
)
WORD = re.compile(r"[a-z0-9']+")


def norm_words(text):
    """Lower-case words, punctuation and stage directions dropped."""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text.lower())
    return WORD.findall(text.replace("’", "'"))


def frame_levels(pcm):
    """Mean absolute amplitude of each FRAME_S frame of s16 mono samples."""
    n = int(RATE * FRAME_S)
    return [
        sum(abs(x) for x in pcm[i : i + n]) / n for i in range(0, len(pcm) - n + 1, n)
    ]


def pieces(levels):
    """(start s, end s) spans of speech separated by pauses of at least MIN_GAP_S."""
    floor = sorted(levels)[int(len(levels) * FLOOR_PERCENTILE)] if levels else 0
    thr = max(floor * MARGIN, 60)
    gap = int(MIN_GAP_S / FRAME_S)
    loud = [i for i, lv in enumerate(levels) if lv >= thr]
    spans, start = [], None
    for prev, i in zip([None, *loud], loud):
        if start is not None and i - prev - 1 >= gap:
            spans.append((start, prev + 1))
            start = None
        start = i if start is None else start
    if start is not None:
        spans.append((start, loud[-1] + 1))
    out = [(s * FRAME_S, e * FRAME_S) for s, e in spans]
    return [(s, e) for s, e in out if e - s >= MIN_PIECE_S]


def edit_table(a, b):
    """The Levenshtein table of sequences `a` and `b`."""
    n, m = len(a), len(b)
    d = [[i + j if i == 0 or j == 0 else 0 for j in range(m + 1)] for i in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i][j] = min(
                d[i - 1][j] + 1,
                d[i][j - 1] + 1,
                d[i - 1][j - 1] + (a[i - 1] != b[j - 1]),
            )
    return d


def back_step(d, a, b, i, j):
    """The pair and the next (i, j) of one step back through the table."""
    if i and j and d[i][j] == d[i - 1][j - 1] + (a[i - 1] != b[j - 1]):
        return (i - 1, j - 1), i - 1, j - 1
    if i and d[i][j] == d[i - 1][j] + 1:
        return (i - 1, None), i - 1, j
    return (None, j - 1), i, j - 1


def align(a, b):
    """Levenshtein alignment of two sequences: pairs (i or None, j or None)."""
    d = edit_table(a, b)
    pairs, i, j = [], len(a), len(b)
    for _ in range(len(a) + len(b)):
        if i == 0 and j == 0:
            break
        pair, i, j = back_step(d, a, b, i, j)
        pairs.append(pair)
    return pairs[::-1]


def assign_ref(hyp_words, hyp_piece, ref_words, n_pieces):
    """Script word index ranges per piece, from one alignment over the whole take."""
    owner = [None] * len(ref_words)
    current = None
    for i, j in align(hyp_words, ref_words):
        if i is not None:
            current = hyp_piece[i]
        if j is not None:
            owner[j] = current
    # script words before any hyp word belong to the first piece that owns something
    first = next((o for o in owner if o is not None), None)
    owner = [first if o is None else o for o in owner]
    spans = [None] * n_pieces
    for j, o in enumerate(owner):
        if o is None:
            continue
        s = spans[o]
        spans[o] = (j, j + 1) if s is None else (s[0], j + 1)
    return spans


def whole_lines(span, line_of_word, line_starts, line_ends):
    """The line ids covered when `span` starts at a line start and ends at a line end."""
    if span is None:
        return None
    s, e = span
    first, last = line_of_word[s], line_of_word[e - 1]
    if line_starts[first] != s or line_ends[last] != e:
        return None
    return list(range(first, last + 1))


def groups(spans, hyps, owned, layout, why):
    """Consecutive pieces merged until together they cover whole script lines: a list of
    (start s, end s, transcript, line indexes). A group longer than MAX_GROUP_S, or one that
    starts inside a line, is dropped and counted in `why`."""
    line_of_word, line_starts, line_ends = layout
    out, group = [], []
    for k, span in enumerate(owned):
        if span is None:
            why["no words"] += 1
            continue
        if not group and line_starts[line_of_word[span[0]]] != span[0]:
            why["part of a line"] += 1
            continue
        group.append(k)
        first, last = owned[group[0]][0], span[1]
        if spans[k][1] - spans[group[0]][0] > MAX_GROUP_S:
            why["part of a line"] += len(group)
            group = []
            continue
        ids = whole_lines((first, last), line_of_word, line_starts, line_ends)
        if ids is not None:
            out.append(
                (spans[group[0]][0], spans[k][1], " ".join(hyps[g] for g in group), ids)
            )
            group = []
    why["part of a line"] += len(group)
    return out


def cer(a, b):
    a, b = " ".join(norm_words(a)), " ".join(norm_words(b))
    if not b:
        return 1.0
    return sum(
        1 for i, j in align(list(a), list(b)) if i is None or j is None or a[i] != b[j]
    ) / len(b)


class Recogniser:
    """`iris-listen --transcribe` as the listener runs it, with the unit's hotwords."""

    def __init__(self, model):
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME")}
        env.update(HOTWORDS_FILE=str(HOME / ".local/share/iris/hotwords-iris.txt"),
                   BPE_VOCAB=str(HOME / ".local/share/iris/parakeet-unified-en-0.6b.bpe.vocab"),
                   HOTWORDS_SCORE="4.0")  # fmt: skip
        self.p = subprocess.Popen(["nice", "-n", "15", str(HOME / ".local/bin/iris-listen"), "--transcribe", str(model)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)  # fmt: skip

    def text(self, pcm_bytes):
        self.p.stdin.write(f"{len(pcm_bytes)}\n".encode() + pcm_bytes)
        self.p.stdin.flush()
        for _ in range(MAX_REPLY_LINES):
            line = self.p.stdout.readline()
            if not line:
                break
            if line.startswith(b"TEXT"):
                return line[5:].decode().strip()
        sys.exit("recogniser exited or never answered")

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=30)


def load_script(path):
    return [
        json.loads(x) for x in pathlib.Path(path).read_text().splitlines() if x.strip()
    ]


def read_take(take):
    """The take's audio as s16 samples."""
    with wave.open(str(take / "take.wav")) as w:
        return array.array("h", w.readframes(w.getnframes()))


def transcribe(pcm, spans, model):
    """One transcript per piece, from the listener's recogniser."""
    rec = Recogniser(model)
    hyps = []
    for s, e in spans:
        lo, hi = max(0, int((s - PAD_S) * RATE)), min(len(pcm), int((e + PAD_S) * RATE))
        hyps.append(rec.text(pcm[lo:hi].tobytes()))
    rec.close()
    return hyps


def word_layout(texts):
    """Words of `texts` in order, the text index of each word, and each text's first and
    one-past-last word index."""
    words, of, starts, ends = [], [], [], []
    for n, text in enumerate(texts):
        ws = norm_words(text)
        starts.append(len(words))
        words += ws
        of += [n] * len(ws)
        ends.append(len(words))
    return words, of, starts, ends


def write_clip(path, pcm):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    os.chmod(path, 0o600)


def clip_rows(take, pcm, found, lines, why):
    """Manifest rows (and the clip audio of each) for the groups close enough to their text."""
    rows = []
    for k, (s, e, h, ids) in enumerate(found):
        text = " ".join(lines[i]["text"] for i in ids)
        c = cer(h, text)
        if c > MAX_CER:
            why["too different"] += 1
            continue
        lo, hi = max(0.0, s - PAD_S), min(len(pcm) / RATE, e + PAD_S)
        name = f"clips/{k:03d}.wav"
        rows.append(({"audio_filepath": str(take / name), "duration": round(hi - lo, 2), "text": text,
                      "lines": [lines[i]["id"] for i in ids], "hyp": h, "cer": round(c, 3)},
                     pcm[int(lo * RATE) : int(hi * RATE)]))  # fmt: skip
    return rows


def main():
    ap = argparse.ArgumentParser(
        description="Cut a reading take into exact-label clips."
    )
    ap.add_argument("take_dir")
    ap.add_argument("script")
    ap.add_argument("--model", default=str(DEFAULT_MODEL))
    ap.add_argument(
        "--dry-run", action="store_true", help="print what would be kept, write nothing"
    )
    a = ap.parse_args()
    take = pathlib.Path(a.take_dir)
    pcm = read_take(take)
    spans = pieces(frame_levels(pcm))
    hyps = transcribe(pcm, spans, a.model)
    lines = load_script(a.script)
    ref_words, of, starts, ends = word_layout([d["text"] for d in lines])
    hyp_words, hyp_piece, _, _ = word_layout(hyps)
    owned = assign_ref(hyp_words, hyp_piece, ref_words, len(spans))
    why = {"no words": 0, "part of a line": 0, "too different": 0}
    rows = clip_rows(
        take, pcm, groups(spans, hyps, owned, (of, starts, ends), why), lines, why
    )
    covered = {i for r, _ in rows for i in r["lines"]}
    secs = sum(r["duration"] for r, _ in rows)
    sys.stdout.write(f"{take.name}: {len(spans)} pieces, {len(rows)} clips ({secs:.0f} s), "
                     f"lines covered {len(covered)}/{len(lines)}, left out {why}\n")  # fmt: skip
    if a.dry_run:
        return
    (take / "clips").mkdir(mode=0o700, exist_ok=True)
    for r, audio in rows:
        write_clip(r["audio_filepath"], audio)
    out = take / "manifest.jsonl"
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r, _ in rows))
    os.chmod(out, 0o600)


if __name__ == "__main__":
    main()
