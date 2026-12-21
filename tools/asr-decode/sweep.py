#!/usr/bin/env python3
"""Decode the bench clips under many search settings from cached encoder outputs.

The encoder is the slow, setting-independent part, so a sweep runs it once per clip (cache dir) and
repeats only the search. Writes bench-format hypothesis files `hyp/<name>.jsonl` into --out for every
config in a JSON file ({"name": {"beam": 4, "lm_weight": 0.3, "hotwords": "file", ...}, ...}).
Timing in `secs` is the search only (encoder excluded); real latency is measured with transcribe.py.

    python tools/asr-decode/sweep.py --model <dir> --manifest manifest.jsonl --root <data> \
        --cache <dir> --out <dir> --configs configs.json [--lm lm.pkl] [--only a,b]
"""

import argparse
import json
import pickle
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from decoder import BiasGraph, MixLM, Recogniser, Search, parse_words

PAD = np.zeros(8000, dtype=np.float32)


def read(p):
    with wave.open(str(p)) as w:
        return (
            np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32)
            / 32768.0
        )


def search_of(c, lm, graph):
    return Search(
        beam=c.get("beam", 1),
        max_sym=c.get("max_sym", 3),
        lm=lm,
        lm_weight=c.get("lm_weight", 0.0),
        lm_norm=c.get("lm_norm", False),
        tok_bonus=c.get("tok_bonus", 0.0),
        eos_weight=c.get("eos_weight", 0.0),
        bias=graph,
        nbest=c.get("nbest", 1),
        blank_skip=c.get("blank_skip", 1.0),
        margin=c.get("margin", 1e9),
    )


class Encoded:
    """Encoder outputs of the bench clips, computed once and kept in a cache directory."""

    def __init__(self, rec, root, cache):
        self.rec, self.root, self.cache = rec, Path(root), Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)

    def get(self, row, padded):
        f = self.cache / f"{row['id']}{'-p' if padded else ''}.npy"
        if f.exists():
            return np.load(f)
        x = read(self.root / row["rel"])
        if padded:
            x = np.concatenate([PAD, x, PAD])
        e = self.rec.encode(x)
        np.save(f, e)
        return e


def run_config(rec, enc, rows, name, c, lm, out):
    """Decode every clip under one config and write hyp/<name>.jsonl (+ confidence log and meta)."""
    words = (
        parse_words(Path(c["hotwords"]).read_text(), c.get("bias_boost", 4.0))
        if c.get("hotwords")
        else {}
    )
    cfg = search_of(c, lm, BiasGraph(rec.vocab, words) if words else None)
    t_all = time.time()
    with (
        open(out / "hyp" / f"{name}.jsonl", "w") as f,
        open(out / f"{name}.log.jsonl", "w") as lg,
    ):
        for r in rows:
            t0 = time.perf_counter()
            res, conf, mp = rec.decode(None, cfg, enc=enc.get(r, False))
            if not res[0][0].strip():
                res, conf, mp = rec.decode(None, cfg, enc=enc.get(r, True))
            secs = round(time.perf_counter() - t0, 4)
            f.write(
                json.dumps(
                    {"id": r["id"], "text": res[0][0], "secs": secs, "cpu": secs}
                )
                + "\n"
            )
            lg.write(
                json.dumps(
                    {
                        "id": r["id"],
                        "conf": conf,
                        "mean_p": mp,
                        "nbest": [[t, s] for t, s, _ in res],
                    }
                )
                + "\n"
            )
    meta = {
        "name": name,
        "config": c,
        "argv": ["sweep.py"],
        "pad": 0.0,
        "nice": 0,
        "ready": "sweep",
    }
    (out / "hyp" / f"{name}.meta.jsonl").write_text(json.dumps(meta) + "\n")
    print(name, round(time.time() - t_all, 1), "s", flush=True)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--model", required=True)
    ap.add_argument("--bpe-vocab")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--root", required=True)
    ap.add_argument("--cache", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--configs", required=True)
    ap.add_argument("--lm")
    ap.add_argument("--only", default="")
    ap.add_argument("--threads", type=int, default=4)
    return ap.parse_args(argv)


def main():
    a = parse_args()
    rec = Recogniser(a.model, a.bpe_vocab, a.threads)
    rows = [
        json.loads(l) for l in Path(a.manifest).read_text().splitlines() if l.strip()
    ]
    cfgs = json.loads(Path(a.configs).read_text())
    if a.only:
        cfgs = {k: v for k, v in cfgs.items() if k in a.only.split(",")}
    lms = {}
    d = None
    if a.lm:
        with open(a.lm, "rb") as f:
            d = pickle.load(f)
    out = Path(a.out)
    (out / "hyp").mkdir(parents=True, exist_ok=True, mode=0o700)
    enc = Encoded(rec, a.root, a.cache)
    for name, c in cfgs.items():
        lm = None
        if c.get("lm_weight"):
            alpha = c.get("lm_alpha", 0.7)
            lm = lms.setdefault(
                alpha, MixLM(d["domain"], d["generic"], alpha, rec.vocab)
            )
        run_config(rec, enc, rows, name, c, lm, out)


if __name__ == "__main__":
    main()
