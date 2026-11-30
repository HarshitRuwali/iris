#!/usr/bin/env python3
"""Fine-tune, evaluate and export the speech model on staged reading clips (GPU host).

  ft.py train  --model BASE.nemo --stage DIR --out change.pt [--dev-script read-t3] [--steps N]
               [--lr X] [--train-layers K] [--batch B] [--device cuda|cpu]
  ft.py eval   --model BASE.nemo [--delta change.pt] --stage DIR --parts dev,bench --out r.json
               [--device cuda|cpu] [--limit N]
  ft.py export --model BASE.nemo --delta change.pt --export-script export_onnx.py --out-dir DIR

`<stage>` comes from prep.py; audio paths in its manifests are relative to the stage folder.
`train` uses every training clip except those of --dev-script, which form the `dev` part for
choosing settings; read-v1 is never trained on and is scored once, for the chosen setting.
Only the top --train-layers encoder layers train (the rest, the decoder and the joint stay
frozen), and only their change against the base model is saved (bfloat16, a few hundred MB
instead of a 2.5 GB model). Score a change with `eval --delta` in a new process: scores taken
in the training process right after `fit` came out far worse than the same weights scored
fresh (29.8 against 16.6 WER on dev), so `train` does not score. `export` runs sherpa-onnx's
export_onnx.py on the base model plus the change; its fp32 intermediates take about 5 GB, so
give it a tmpfs --out-dir and copy out only the int8 files and tokens.txt.
"""

import argparse
import json
import logging
import pathlib
import re
import tempfile

LOG = logging.getLogger("asr-finetune")
ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def norm(text):
    """Lower case, punctuation dropped, lone digits spelled out, for WER."""
    text = re.sub(r"[^a-z0-9' ]", " ", text.lower().replace("-", " "))
    return [ONES[int(w)] if w.isdigit() and len(w) == 1 else w for w in text.split()]


def edits(a, b):
    d = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(b) + 1):
            cur = min(d[j] + 1, d[j - 1] + 1, prev + (a[i - 1] != b[j - 1]))
            prev, d[j] = d[j], cur
    return d[len(b)]


def rows_of(stage, part, dev_script=None):
    """A part's rows with absolute audio paths. `dev` is the --dev-script clips of the training
    manifest, and `train` is the rest of it."""
    name = "train" if part == "dev" else part
    rows = []
    for line in (stage / name / "manifest.jsonl").read_text().splitlines():
        r = json.loads(line)
        if (
            name == "train"
            and dev_script
            and (r.get("script") == dev_script) != (part == "dev")
        ):
            continue
        r["audio_filepath"] = str(stage / r["audio_filepath"])
        rows.append(r)
    return rows


def write_tmp(rows):
    """The rows as a temporary NeMo manifest; returns its path."""
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        for r in rows:
            f.write(
                json.dumps({k: r[k] for k in ("audio_filepath", "duration", "text")})
                + "\n"
            )
    return f.name


def load(path, device="cuda"):
    """The model on `device`, with an empty validation_ds (the released model has none, and
    NeMo's transcribe reads options from it)."""
    import nemo.collections.asr as nemo_asr
    from omegaconf import OmegaConf, open_dict

    m = nemo_asr.models.ASRModel.restore_from(path, map_location=device)
    with open_dict(m.cfg):
        if m.cfg.get("validation_ds") is None:
            m.cfg.validation_ds = OmegaConf.create({})
    m.eval()
    return m


def score(m, rows):
    outs = m.transcribe(
        [r["audio_filepath"] for r in rows], batch_size=8, verbose=False
    )
    hyps = [o.text if hasattr(o, "text") else str(o) for o in outs]
    total = {"all": [0, 0], "en": [0, 0], "hi-en": [0, 0]}
    per = []
    for r, h in zip(rows, hyps):
        ref, hyp = norm(r["text"]), norm(h)
        e = edits(ref, hyp)
        keys = ["all"] + (["hi-en"] if "hi-en" in r.get("lang", ["en"]) else ["en"])
        for k in keys:
            total[k][0] += e
            total[k][1] += len(ref)
        per.append(
            {
                "file": pathlib.Path(r["audio_filepath"]).name,
                "ref": r["text"],
                "hyp": h,
                "errors": e,
                "words": len(ref),
            }
        )
    wer = {k: round(100 * e / n, 2) for k, (e, n) in total.items() if n}
    return wer, per


def apply_delta(m, path):
    """Add a saved weight change (`save_delta`) to the model in place."""
    import torch

    delta = torch.load(path, map_location="cpu")
    params = dict(m.named_parameters())
    with torch.no_grad():
        for name, d in delta.items():
            params[name].add_(d.to(params[name].device, params[name].dtype))
    LOG.info("applied %s (%d tensors)", path, len(delta))


def save_delta(m, base, path):
    """The change of every trainable tensor against `base` (name -> tensor), in bfloat16:
    a few hundred MB instead of a 2.5 GB model file."""
    import torch

    params = dict(m.named_parameters())
    delta = {
        n: (p.detach().float().cpu() - base[n]).to(torch.bfloat16)
        for n, p in params.items()
        if p.requires_grad
    }
    torch.save(delta, path)
    LOG.info("saved %s (%d tensors)", path, len(delta))


def score_parts(m, stage, parts, dev_script, limit=0):
    result = {}
    for part in parts.split(","):
        rows = rows_of(stage, part, dev_script)[: limit or None]
        wer, per = score(m, rows)
        result[part] = {"wer": wer, "clips": len(rows), "per": per}
        LOG.info("%s: %d clips, WER %s", part, len(rows), wer)
    return result


def cmd_eval(a):
    m = load(a.model, a.device)
    if a.delta:
        apply_delta(m, a.delta)
    result = {"model": a.model, "delta": a.delta}
    result.update(score_parts(m, pathlib.Path(a.stage), a.parts, a.dev_script, a.limit))
    pathlib.Path(a.out).write_text(json.dumps(result, indent=1))


def prepare_training(m, rows, a):
    """Training data, frozen layers and the optimiser; returns the trainer."""
    import lightning.pytorch as pl
    from omegaconf import OmegaConf, open_dict

    ds = {"manifest_filepath": write_tmp(rows), "sample_rate": 16000, "batch_size": a.batch, "shuffle": True,
          "num_workers": 2, "pin_memory": True, "max_duration": 25.0, "min_duration": 0.3, "trim_silence": False}  # fmt: skip
    with open_dict(m.cfg):
        m.cfg.train_ds = ds
    m.setup_training_data(OmegaConf.create(ds))
    m.freeze()
    layers = m.encoder.layers
    for layer in layers[len(layers) - a.train_layers :]:
        for p in layer.parameters():
            p.requires_grad = True
    m.train()
    m.preprocessor.eval()
    LOG.info(
        "trainable parameters: %.1f M",
        sum(p.numel() for p in m.parameters() if p.requires_grad) / 1e6,
    )
    optim = {"name": "adamw", "lr": a.lr, "weight_decay": 1e-3, "betas": [0.9, 0.98],
             "sched": {"name": "CosineAnnealing", "warmup_steps": max(1, a.steps // 10), "min_lr": a.lr / 10, "max_steps": a.steps}}  # fmt: skip
    trainer = pl.Trainer(devices=1, accelerator="gpu" if a.device == "cuda" else "cpu", max_steps=a.steps,
                         precision="bf16-mixed" if a.device == "cuda" else "32-true", logger=False,
                         enable_checkpointing=False, log_every_n_steps=10, gradient_clip_val=1.0,
                         enable_progress_bar=False, num_sanity_val_steps=0, limit_val_batches=0)  # fmt: skip
    m.set_trainer(trainer)
    m.setup_optimization(optim_config=OmegaConf.create(optim))
    return trainer


def cmd_train(a):
    stage = pathlib.Path(a.stage)
    rows = rows_of(stage, "train", a.dev_script)
    LOG.info(
        "train: %d clips, %.1f min", len(rows), sum(r["duration"] for r in rows) / 60
    )
    m = load(a.model, a.device)
    base = {n: p.detach().float().cpu().clone() for n, p in m.named_parameters()}
    trainer = prepare_training(m, rows, a)
    trainer.fit(m)
    save_delta(m, base, a.out)


def cmd_export(a):
    """sherpa-onnx's export_onnx.py run on the base model plus a delta, in --out-dir."""
    import importlib.util
    import os

    import nemo.collections.asr as nemo_asr

    m = load(a.model, "cpu")
    apply_delta(m, a.delta)
    nemo_asr.models.ASRModel.restore_from = classmethod(lambda cls, *args, **kw: m)
    os.chdir(a.out_dir)
    pathlib.Path("parakeet-unified-en-0.6b.nemo").touch()
    spec = importlib.util.spec_from_file_location("export_onnx", a.export_script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.main()
    pathlib.Path("parakeet-unified-en-0.6b.nemo").unlink()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("eval")
    e.add_argument("--model", required=True)
    e.add_argument(
        "--delta", default="", help="a weight change from train, added to the model"
    )
    e.add_argument("--stage", required=True)
    e.add_argument("--parts", default="read-v1,bench,dev")
    e.add_argument("--dev-script", default="read-t3")
    e.add_argument("--out", required=True)
    e.add_argument("--device", default="cuda", help="cuda or cpu")
    e.add_argument(
        "--limit", type=int, default=0, help="score only the first N clips of each part"
    )
    t = sub.add_parser("train")
    t.add_argument("--model", required=True)
    t.add_argument("--stage", required=True)
    t.add_argument("--out", required=True, help="the weight change, a .pt file")
    t.add_argument("--dev-script", default="read-t3")
    t.add_argument("--steps", type=int, default=200)
    t.add_argument("--lr", type=float, default=1e-5)
    t.add_argument("--train-layers", type=int, default=8)
    t.add_argument("--batch", type=int, default=8)
    t.add_argument(
        "--device", default="cuda", help="cuda or cpu (cpu only for a smoke test)"
    )
    x = sub.add_parser("export")
    x.add_argument("--model", required=True)
    x.add_argument("--delta", required=True)
    x.add_argument(
        "--export-script",
        required=True,
        help="sherpa-onnx scripts/nemo/parakeet-unified-en-0.6b/export_onnx.py",
    )
    x.add_argument("--out-dir", required=True)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    {"eval": cmd_eval, "train": cmd_train, "export": cmd_export}[a.cmd](a)


if __name__ == "__main__":
    main()
