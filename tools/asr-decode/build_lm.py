#!/usr/bin/env python3
"""Build the token n-gram language models for `transcribe.py --lm`.

Text sources (none comes from saved room audio or from the bench clips):
  domain  the repository's own phrases: libs/iris-intents/tests/fixtures/cases.json (matching groups
          only), the usual-commands REFERENCE in services/iris-voice-relay/iris_intents.py and the
          scene and mode words in libs/iris-intents, each expanded with the wake name; plus the public
          MASSIVE en-US training set (assistant commands) when --massive is given.
  generic a public English text sample (--generic, one sentence per line or a parquet with `text`),
          so open questions keep an ordinary prior.

    uv run --with numpy python tools/asr-decode/build_lm.py --model <parakeet dir> --out lm.pkl \
        --massive massive-train.parquet --generic wiki0.parquet --generic-max 150000
"""

import argparse
import json
import pickle
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
REPO = HERE.parents[1]

from decoder import BLANK, NgramLM, Vocab

DOMAIN_GROUPS = {
    "positive",
    "lamp-extra",
    "lamp-vs-music",
    "friday",
    "bare-play",
    "alias-play",
    "reminder",
}
LOOKS = [
    "warm",
    "cozy",
    "candle",
    "sunset",
    "red",
    "blue",
    "green",
    "white",
    "pink",
    "purple",
]
MODES = ["party", "chill", "disco", "breathe", "rainbow"]


def clean(text):
    text = text.replace("’", "'")
    text = re.sub(r"[^A-Za-z0-9' ]+", " ", text)
    return " ".join(text.split())


def domain_sentences():
    out = []
    cases = json.loads(
        (REPO / "libs/iris-intents/tests/fixtures/cases.json").read_text()
    )["cases"]
    out += [
        r["text"] for r in cases if r.get("want") and r.get("group") in DOMAIN_GROUPS
    ]
    sys.path.insert(0, str(REPO / "services/iris-voice-relay"))
    import iris_intents  # stdlib only

    for _family, entries in iris_intents.REFERENCE:
        for _name, phrase, sample in entries:
            out += [
                sample,
                phrase.replace("<song>", "hotel california").replace(
                    "<artist>", "metallica"
                ),
            ]
    for look in LOOKS:
        out += [f"lamp {look}", f"make the lamp {look}", f"set the lamp to {look}"]
    for mode in MODES:
        out += [f"lamp {mode} mode", f"{mode} mode", f"change the lamp to {mode} mode"]
    for n in (5, 10, 15, 20, 30):
        out += [f"set a timer for {n} minutes", f"timer for {n} minutes"]
    out += [
        "lamp on",
        "lamp off",
        "turn the lamp on",
        "turn the lamp off",
        "stop talking",
        "play some music",
    ]
    more = []
    for s in out:
        more += [s, f"Iris {s}", f"Hey Iris {s}", f"{s} please"]
    return [clean(s) for s in more if clean(s)]


def read_text_col(path, col, limit):
    import pyarrow.parquet as pq

    out = []
    for v in pq.read_table(path).column(col).to_pylist():
        v = (v or "").strip()
        if not v or v.startswith("="):
            continue
        for s in re.split(r"(?<=[.!?]) +", v):
            if 3 <= len(s.split()) <= 30:
                out.append(s)
                if len(out) >= limit:
                    return out
    return out


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--model", required=True, help="Parakeet model directory (tokens.txt)"
    )
    ap.add_argument("--bpe-vocab")
    ap.add_argument("--out", required=True)
    ap.add_argument("--massive", help="MASSIVE en-US parquet (column utt)")
    ap.add_argument("--generic", help="parquet (column text) or text file")
    ap.add_argument("--generic-max", type=int, default=150000)
    ap.add_argument("--domain-weight", type=float, default=20.0)
    ap.add_argument("--domain-order", type=int, default=5)
    ap.add_argument("--generic-order", type=int, default=3)
    a = ap.parse_args()

    vocab = Vocab(f"{a.model}/tokens.txt", a.bpe_vocab)
    cache = {}

    def enc(sentence):
        ids = []
        for w in sentence.split():
            e = cache.get(w)
            if e is None:
                e = vocab.encode_word(w) or []
                cache[w] = e
            ids += e
        return [int(vocab.fold[i]) for i in ids]

    def variants(s, cased):
        yield s if cased else s.lower()
        if not cased:
            yield s[:1].upper() + s[1:]

    dom = []
    for s in domain_sentences():
        for v in variants(s, cased=False):
            dom.append((a.domain_weight, enc(v)))
    if a.massive:
        import pyarrow.parquet as pq

        for u in pq.read_table(a.massive).column("utt").to_pylist():
            u = clean(u)
            if u:
                for v in variants(u, cased=False):
                    dom.append((1.0, enc(v)))
    gen = []
    if a.generic:
        rows = (
            read_text_col(a.generic, "text", a.generic_max)
            if a.generic.endswith(".parquet")
            else [l.strip() for l in Path(a.generic).read_text().splitlines()][
                : a.generic_max
            ]
        )
        for s in rows:
            s = clean(s)
            if s and not re.search(r"\d", s):
                gen.append((1.0, enc(s)))
    print(f"domain sentences {len(dom)}, generic {len(gen)}", file=sys.stderr)
    lm_dom = NgramLM.build(dom, a.domain_order)
    lm_gen = NgramLM.build(gen or [(1.0, [0])], a.generic_order)
    with open(a.out, "wb") as f:
        pickle.dump(
            {"domain": lm_dom, "generic": lm_gen, "blank": BLANK}, f, protocol=4
        )
    print("wrote", a.out, file=sys.stderr)


if __name__ == "__main__":
    main()
