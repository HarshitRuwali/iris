#!/usr/bin/env python3
"""A recogniser for tools/asr-bench: Parakeet Unified decoded by our own beam search.

Speaks the listener's `--transcribe` protocol on stdin and stdout: per request one line with a byte
count and then that many bytes of 16 kHz mono s16le PCM, answered by one `TEXT <transcript>` line.
Extras, all ignored by the bench:

  * a line `BIAS word:boost,word2` before a request biases that one request (per-request context
    biasing; a bare word takes --bias-boost);
  * before TEXT: `CONF <posterior of the best hypothesis among the beam> <mean token probability>`
    and, with --nbest N, `NBEST <rank> <score> <text>` lines.

    uv run --with onnxruntime --with numpy python tools/asr-decode/transcribe.py --model <dir> \
        [--hotwords hw.txt] [--lm lm.pkl --lm-weight 0.3] [--beam 4]
"""

import argparse
import json
import pickle
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from decoder import BiasGraph, MixLM, Recogniser, Search, parse_words

PAD_S = 0.5  # the listener's retry pad on an empty decode


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--model", required=True)
    ap.add_argument("--bpe-vocab")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument(
        "--no-spin",
        action="store_true",
        help="idle onnxruntime threads sleep instead of spinning (less CPU)",
    )
    ap.add_argument("--beam", type=int, default=1)
    ap.add_argument("--max-sym", type=int, default=3, help="tokens one frame may emit")
    ap.add_argument(
        "--hotwords", help="static word list ('word :boost' lines), always on"
    )
    ap.add_argument(
        "--bias-boost", type=float, default=4.0, help="boost for a word without its own"
    )
    ap.add_argument("--lm", help="pickle from build_lm.py")
    ap.add_argument("--lm-weight", type=float, default=0.0)
    ap.add_argument(
        "--lm-alpha", type=float, default=0.7, help="share of the domain LM in the mix"
    )
    ap.add_argument(
        "--lm-norm", action="store_true", help="LM ranks tokens against each other only"
    )
    ap.add_argument(
        "--blank-skip",
        type=float,
        default=1.0,
        help="skip expansion when P(blank) is above this",
    )
    ap.add_argument(
        "--margin",
        type=float,
        default=1e9,
        help="drop in-frame expansions this far below the best blank path",
    )
    ap.add_argument("--tok-bonus", type=float, default=0.0)
    ap.add_argument("--eos-weight", type=float, default=0.0)
    ap.add_argument("--nbest", type=int, default=1)
    ap.add_argument("--no-retry", action="store_true")
    ap.add_argument(
        "--log",
        help="append one JSON line per request (confidence, N-best, seconds) here",
    )
    return ap.parse_args(argv)


def load_lm(a, vocab):
    if not (a.lm and a.lm_weight):
        return None
    with open(a.lm, "rb") as f:
        d = pickle.load(f)
    return MixLM(d["domain"], d["generic"], a.lm_alpha, vocab)


def search_of(a, lm, graph):
    return Search(
        beam=a.beam,
        max_sym=a.max_sym,
        lm=lm,
        lm_weight=a.lm_weight,
        lm_norm=a.lm_norm,
        tok_bonus=a.tok_bonus,
        eos_weight=a.eos_weight,
        bias=graph,
        nbest=a.nbest,
        blank_skip=a.blank_skip,
        margin=a.margin,
    )


def answer(a, rec, pcm, cfg):
    """Decode, retrying once with silence around the audio when the text is empty (as the listener does)."""
    t0 = time.perf_counter()
    res, conf, mean_p = rec.decode(pcm, cfg)
    if not res[0][0].strip() and not a.no_retry:
        pad = np.zeros(int(PAD_S * 16000), dtype=np.float32)
        res, conf, mean_p = rec.decode(np.concatenate([pad, pcm, pad]), cfg)
    if a.log:
        row = {
            "conf": conf,
            "mean_p": mean_p,
            "secs": time.perf_counter() - t0,
            "best": res[0][0],
            "nbest": [[t, s] for t, s, _ in res],
        }
        with open(a.log, "a") as f:
            f.write(json.dumps(row) + "\n")
    print(f"CONF {conf:.4f} {mean_p:.4f}")
    for i, (t, s, _) in enumerate(res[1:], 1):
        print(f"NBEST {i} {s:.3f} {t}")
    print("TEXT " + res[0][0].replace("\n", " ").replace("\r", " ").strip(), flush=True)


def serve(a, rec, lm, static):
    static_graph = BiasGraph(rec.vocab, static) if static else None
    pending = None
    inp = sys.stdin.buffer
    while True:
        line = inp.readline()
        if not line:
            return
        line = line.decode("utf-8", "replace").strip()
        if line.startswith("BIAS "):
            pending = parse_words(line[5:], a.bias_boost)
            continue
        pcm = (
            np.frombuffer(inp.read(int(line)), dtype="<i2").astype(np.float32) / 32768.0
        )
        graph = BiasGraph(rec.vocab, {**static, **pending}) if pending else static_graph
        pending = None
        answer(a, rec, pcm, search_of(a, lm, graph))


def main():
    a = parse_args()
    rec = Recogniser(a.model, a.bpe_vocab, a.threads, spin=not a.no_spin)
    lm = load_lm(a, rec.vocab)
    static = (
        parse_words(Path(a.hotwords).read_text(), a.bias_boost) if a.hotwords else {}
    )
    print(
        f"READY own beam={a.beam} max_sym={a.max_sym} hotwords={len(static)} lm={'on' if lm else 'off'} "
        f"lm_weight={a.lm_weight} alpha={a.lm_alpha}",
        flush=True,
    )
    serve(a, rec, lm, static)


if __name__ == "__main__":
    main()
