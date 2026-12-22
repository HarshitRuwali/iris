#!/usr/bin/env python3
"""Labels and stage files for toplayers.py, voted from several recognisers.

  stage5.py ami   <parquet>... --out DIR [--limit N]          far-microphone meetings with human text
  stage5.py teach --model X.nemo --clips clips.jsonl --out hyp.jsonl      greedy text of one model
  stage5.py build --clips clips.jsonl --hyp name=hyp.jsonl ... --ami ami.jsonl --syn syn.jsonl
                  [--read DIR] --noise DIR ... --rir DIR --out STAGE

`clips.jsonl` has one clip per line: id, path, secs, split (`pool`, `wake-test`, others ignored),
label (`pos` for a call by name, `neg_*`, `skip`, `unknown`), reason, and texts known already
(`live`, `whisper`, `canary`).

A clip's text is the hypothesis nearest to the others on average, kept only when one from another
model family is within `--agree` of it. The untuned model never votes on the dev part: its own output
would make it look better there than a tuned one. Real calls keep the text the live recogniser wrote
with the name in it; a wake by name without the owner's voice counts as one only when another
recogniser hears the name. A label that has the name in a clip that is not a call is dropped, unless two
families wrote it. Clips every recogniser but at most one leaves empty are `silent`.

Kinds in the output: `pos` (real calls), `speech`, `hard` (speech on which the live recogniser wrote
the name and nobody said it), `other` (train clips without an agreed text), `silent`, `syn`, `near`, `ami`.
"""

import argparse
import collections
import copy
import json
import pathlib
import random
import sys

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.extend(str(d) for d in (_HERE.parent, _HERE))
import textmetrics

NAME = "iris"
FAMILY = {
    "base": "parakeet",
    "v2": "parakeet",
    "v3": "parakeet",
}  # others are their own family
SURE_CALLS = {"guided-positive", "name-wake-his-voice", "missed-try-voiceprint-and-timing",
              "weak-wake-his-voice-short", "weak-wake-teacher"}  # fmt: skip
# woke the listener on the name, but the voice check does not vouch for the speaker. In a sample of 77 one
# other recogniser heard the name in 2, against 38 of 74 calls in the owner's voice: most are false wakes
DOUBTFUL = {"name-wake-low-score"}
# what recognisers write for the name when they do not know it; such a clip may still be a call
ALIKE = {"irish", "eris", "aris", "iras", "irus", "irs", "iri", "airis", "ayris", "eyris", "ires"}  # fmt: skip
# what recognisers of the whisper kind write for noise
FILLER = {"", "you", "thank you", "thanks", "thanks for watching", "bye", "so", "oh", "yeah", "hmm", "uh", "um", "mm"}  # fmt: skip


def words(text):
    return textmetrics.normalize(text or "")


def distance(a, b):
    """Word errors between two word lists over the longer one, 0 to 1."""
    if not a and not b:
        return 0.0
    if not a or not b:
        return 1.0
    return textmetrics.word_errors(a, b)[0] / max(len(a), len(b))


def vote(texts, agree=0.34):
    """(label, system) for {system: text}; label "" when nobody heard speech, None when they disagree."""
    w = {k: words(t) for k, t in texts.items() if t is not None}
    heard = {k: v for k, v in w.items() if " ".join(v) not in FILLER}
    if (
        len(w) >= 3
        and len(heard) <= 1
        and (not heard or len(next(iter(heard.values()))) <= 2)
    ):
        return "", None
    best = None
    for k, v in heard.items():
        others = [(distance(v, o), FAMILY.get(j, j)) for j, o in w.items() if j != k]
        near = min((d for d, f in others if f != FAMILY.get(k, k)), default=1.0)
        if near <= agree:
            mean = sum(d for d, _ in others) / len(others)
            if best is None or mean < best[0]:
                best = (mean, k)
    return (texts[best[1]].strip(), best[1]) if best else (None, None)


def restyle(ref, hyp):
    """The words of `ref` (upper-case human text) in the case and punctuation `hyp` gives them."""
    import difflib

    r = ref.lower().split()
    h = hyp.split()
    out = list(r)
    a = [tuple(textmetrics.normalize(x)) for x in r]
    b = [tuple(textmetrics.normalize(x)) for x in h]
    for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
        for k in range(m.size):
            out[m.a + k] = h[m.b + k]
    out = ["I" + x[1:] if x == "i" or x.startswith("i'") else x for x in out]
    if out:
        out[0] = out[0][:1].upper() + out[0][1:]
        if out[-1][-1:].isalnum():
            out[-1] += "."
    return " ".join(out)


def call_text(row):
    """What a real call says, or None when the clip is not a sure call."""
    live = (row.get("live") or "").strip()
    if row.get("reason") == "guided-positive":
        stem = pathlib.Path(row["path"]).stem
        return (
            "Hey Iris."
            if stem.endswith("hey-iris")
            else "Iris."
            if stem.endswith("iris")
            else live
        )
    w = words(live)
    if NAME not in w:
        return None
    if row.get("reason") in SURE_CALLS or (NAME in w[:2] and len(w) <= 8):
        return live
    return None


def rows_in(path):
    lines = pathlib.Path(path).read_text().splitlines()
    return [json.loads(x) for x in lines if x.strip()]


def cmd_ami(a):
    import io

    import pyarrow.parquet as pq
    import soundfile as sf

    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    rows = []
    for f in a.parquet:
        for b in pq.ParquetFile(f).iter_batches(
            256, columns=["audio_id", "text", "audio", "begin_time", "end_time"]
        ):
            for r in b.to_pylist():
                secs = r["end_time"] - r["begin_time"]
                if not 1.0 <= secs <= 15 or len(r["text"].split()) < 2:
                    continue
                x, sr = sf.read(io.BytesIO(r["audio"]["bytes"]), dtype="float32")
                if sr != 16000:
                    raise SystemExit(f"{f}: {sr} Hz")
                p = out / f"{r['audio_id']}.flac"
                sf.write(p, x, sr)
                rows.append(
                    {
                        "id": r["audio_id"],
                        "path": str(p),
                        "secs": round(len(x) / sr, 2),
                        "human": r["text"],
                    }
                )
    rows.sort(key=lambda r: r["id"])
    random.Random(5).shuffle(rows)
    (out.parent / f"{out.name}.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows[: a.limit or None])
    )
    print(len(rows), "clips", round(sum(r["secs"] for r in rows) / 3600, 2), "h")


def cmd_teach(a):
    import ft
    import soundfile as sf
    import torch
    from omegaconf import open_dict

    torch.cuda.set_per_process_memory_fraction(a.mem)
    m = ft.load(a.model, "cpu")
    R = sorted(rows_in(a.clips), key=lambda r: r["secs"])
    root = pathlib.Path(a.audio) if a.audio else None
    path = (lambda r: str(root / f"{r['id']}.flac")) if root else (lambda r: r["path"])
    out = []
    if hasattr(m, "joint"):
        m.encoder.to(torch.bfloat16)
        # NeMo's CUDA graph version of the greedy search crashes on the TDT models (illegal address)
        plain = copy.deepcopy(m.cfg.decoding)
        with open_dict(plain):
            plain.strategy = "greedy_batch"
            plain.greedy.use_cuda_graph_decoder = False
        m.change_decoding_strategy(plain, verbose=False)
        m.to("cuda").eval()
        i = 0
        while i < len(R):
            n = max(1, min(64, int(a.seconds / R[min(i + 63, len(R) - 1)]["secs"])))
            b, i = R[i : i + n], i + n
            x = [torch.tensor(sf.read(path(r), dtype="float32")[0]) for r in b]
            ln = torch.tensor([len(v) for v in x]).cuda()
            s = torch.nn.utils.rnn.pad_sequence(x, batch_first=True).cuda()
            with torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
                f, fl = m.preprocessor(input_signal=s, length=ln)
                e, el = m.encoder(audio_signal=f, length=fl)
                h = m.decoding.rnnt_decoder_predictions_tensor(e.float(), el)
            out += [{"id": r["id"], "text": o.text} for r, o in zip(b, h)]
    else:  # an attention decoder (canary) through NeMo's own transcribe
        m.to("cuda").to(torch.bfloat16).eval()
        with torch.autocast("cuda", dtype=torch.bfloat16):
            hs = m.transcribe(
                [path(r) for r in R],
                batch_size=a.batch,
                source_lang="en",
                target_lang="en",
                verbose=False,
            )
        out += [{"id": r["id"], "text": getattr(o, "text", o)} for r, o in zip(R, hs)]
    write_rows(pathlib.Path(a.out), out)
    print("clips", len(R), "peak MiB", torch.cuda.max_memory_reserved() // 2**20)


def voters(r, part, hyps):
    """{recogniser: text} of a clip; the untuned model has no vote on dev."""
    texts = {n: h.get(r["id"]) for n, h in hyps.items() if (part, n) != ("dev", "base")}
    texts["whisper"] = r.get("whisper")
    if "canary" not in hyps:
        texts["canary"] = r.get("canary")
    return texts


def call_clip(r, part, hyps):
    """(why, row or None, voter) for a clip the labels call a real call."""
    row = {"id": r["id"], "secs": r["secs"], "far": True}
    others = [t for n, t in voters(r, part, hyps).items() if n != "base"]
    if r.get("reason") in DOUBTFUL and not any(NAME in words(t) for t in others):
        # train only takes the ones where nobody heard anything like it, as clips that must not get the name
        clear = part == "dev" or not any(ALIKE & set(words(t)) for t in others)
        keep = {**row, "text": None, "kind": "hard"} if clear else None
        return "doubtful-call", keep, None
    text = call_text(r)
    if not text:
        return "pos-dropped", None, None
    return "pos", {**row, "text": text, "kind": "pos"}, None


def own_clip(r, part, hyps, agree):
    """(why, row or None, voter) for one of our clips: its text and kind, or why it is left out."""
    if r.get("label") == "pos":
        return call_clip(r, part, hyps)
    row = {"id": r["id"], "secs": r["secs"], "far": True}
    texts = voters(r, part, hyps)
    text, who = vote(texts, agree)
    named = NAME in words(r.get("live"))
    heard = {FAMILY.get(k, k) for k, t in texts.items() if NAME in words(t)}
    if text and NAME in words(text) and len(heard) < 2:
        text = None
    if text is None:
        # it still tells about false names, unless somebody did hear the name
        keep = not heard
        kind = "other" if part == "train" else "hard" if named else "speech"
        row = {**row, "text": None, "kind": kind}
        return "no-agreement", row if keep else None, None
    if not text:
        return "silent", {**row, "text": "", "kind": "silent"}, None
    kind = "hard" if named and NAME not in words(text) else "speech"
    return kind, {**row, "text": text, "kind": kind}, who


def ami_clip(r, hyps):
    """A meeting clip with its human text styled like a transcript, or None when nothing of it is audible."""
    texts = [h[r["id"]] for h in hyps.values() if h.get(r["id"])]
    ref = words(r["human"])
    best = min(texts, key=lambda t: distance(words(t), ref), default="")
    if distance(words(best), ref) > 0.6:
        return None
    return {"id": r["id"], "path": r["path"], "secs": r["secs"], "far": True,
            "text": restyle(r["human"], best), "kind": "ami"}  # fmt: skip


def write_rows(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def read_clips(folder):
    """The clips of a prep.py training folder (scripted reading, exact text) as rows."""
    if not folder:
        return []
    root = pathlib.Path(folder)
    rows = []
    for k, r in enumerate(rows_in(root / "manifest.jsonl")):
        kind = "pos" if NAME in words(r["text"]) else "speech"
        path = str(root.parent / r["audio_filepath"])
        rows.append({"id": f"read{k:04d}", "path": path, "secs": round(r["duration"], 2),
                     "text": r["text"], "kind": kind, "far": False})  # fmt: skip
    return rows


def write_part(out, part, rows):
    """Write one part and print its minutes per kind."""
    write_rows(out / f"{part}.jsonl", rows)
    minutes = collections.Counter()
    for r in rows:
        minutes[r["kind"]] += r["secs"] / 60
    shown = {k: round(v, 1) for k, v in minutes.items()}
    print(part, len(rows), "clips, minutes:", shown)


def write_sounds(out, **sounds):
    """List the sound files under each set of folders."""
    for name, dirs in sounds.items():
        files = sorted(
            str(p)
            for d in dirs
            for p in pathlib.Path(d).rglob("*")
            if p.suffix in (".wav", ".flac")
        )
        write_rows(out / f"{name}.jsonl", [{"path": p} for p in files])
        print(name, len(files))


def cmd_build(a):
    hyps = {}
    for spec in a.hyp:
        name, path = spec.split("=", 1)
        hyps[name] = {r["id"]: r["text"] for r in rows_in(path)}
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    parts = {"train": [], "dev": [], "other": [], "read": []}
    count, picked = collections.Counter(), collections.Counter()
    for r in rows_in(a.clips):
        part = {"pool": "train", "wake-test": "dev"}.get(r["split"])
        if not part or r.get("label") in ("skip", "tv_name"):
            continue
        why, row, who = own_clip(r, part, hyps, a.agree)
        count[f"{part}/{why}"] += 1
        picked.update([who] if who else [])
        if row:
            parts["other" if row["kind"] == "other" else part].append(
                {**row, "path": f"{a.audio}/{r['id']}.flac"}
            )
    for r in read_clips(a.read):
        count[f"read/{r['kind']}"] += 1
        parts["read"].append(r)
    for r in rows_in(a.ami) if a.ami else []:
        row = ami_clip(r, hyps)
        count["train/ami" if row else "train/ami-dropped"] += 1
        parts["train"] += [row] if row else []
    for r in (r for f in a.syn for r in rows_in(f)):
        count[f"train/{r['kind']}"] += 1
        row = {k: r[k] for k in ("id", "path", "secs", "text", "kind")}
        parts["train"].append({**row, "far": False})
    for part, rows in parts.items():
        write_part(out, part, rows)
    write_sounds(out, noise=a.noise, rir=a.rir)
    print(dict(sorted(count.items())))
    print("label taken from", dict(picked))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("ami", help="write the clips of AMI parquet shards as FLAC")
    m.add_argument("parquet", nargs="+")
    m.add_argument("--out", required=True)
    m.add_argument("--limit", type=int, default=0)
    t = sub.add_parser("teach", help="greedy text of every clip by one NeMo model")
    t.add_argument("--model", required=True)
    t.add_argument("--clips", required=True)
    t.add_argument(
        "--audio",
        default="",
        help="folder of <id>.flac; without it each row's path is read",
    )
    t.add_argument("--out", required=True)
    t.add_argument("--seconds", type=float, default=400, help="audio seconds per batch")
    t.add_argument("--batch", type=int, default=64)
    t.add_argument("--mem", type=float, default=0.9)
    b = sub.add_parser("build", help="vote on the labels and write the stage")
    b.add_argument("--clips", required=True)
    b.add_argument("--audio", required=True)
    b.add_argument(
        "--hyp", action="append", required=True, help="name=file, repeatable"
    )
    b.add_argument("--ami", default="")
    b.add_argument("--read", default="", help="a prep.py training folder")
    b.add_argument("--syn", action="append", default=[])
    b.add_argument("--noise", action="append", default=[])
    b.add_argument("--rir", action="append", default=[])
    b.add_argument("--agree", type=float, default=0.34)
    b.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    {"ami": cmd_ami, "teach": cmd_teach, "build": cmd_build}[a.cmd](a)


if __name__ == "__main__":
    main()
