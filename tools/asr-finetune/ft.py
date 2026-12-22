#!/usr/bin/env python3
"""Fine-tune, evaluate and export the speech model on staged reading clips (GPU host).

  ft.py train  --model BASE.nemo --stage DIR --out change.pt [--dev-script read-t3] [--steps N]
               [--lr X] [--train-layers K] [--batch B] [--device cuda|cpu]
  ft.py lora   --model BASE.nemo --stage DIR --out stem [--steps N] [--lr X] [--layers K] [--rank R] [--kd W]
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
import math
import pathlib
import sys
import tempfile

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.extend(
    str(d) for d in (_HERE.parent, _HERE)
)  # tools/ here; this folder once copied
import textmetrics  # one definition of a word error, shared with score.py and cut_lines.py

LOG = logging.getLogger("asr-finetune")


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
        ref, hyp = textmetrics.normalize(r["text"]), textmetrics.normalize(h)
        e, n = textmetrics.word_errors(ref, hyp)
        keys = ["all"] + (["hi-en"] if "hi-en" in r.get("lang", ["en"]) else ["en"])
        for k in keys:
            total[k][0] += e
            total[k][1] += n
        per.append(
            {
                "file": pathlib.Path(r["audio_filepath"]).name,
                "ref": r["text"],
                "hyp": h,
                "errors": e,
                "words": n,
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


def pin_batchnorm(m):
    """Keep every BatchNorm layer of `m` in inference mode, whatever `m.train()` is called later.

    The exported model normalises with the stored statistics. In training mode the layers use those of
    the batch instead, so a fine-tune adapts the weights to a network that is never exported: the untuned
    model scores 46.9 instead of 39.8 word error rate that way on the same clips. Returns how many."""
    import torch

    layers = [
        x for x in m.modules() if isinstance(x, torch.nn.modules.batchnorm._BatchNorm)
    ]
    for x in layers:
        x.eval()
        x.train = lambda mode=True, layer=x: layer
    return len(layers)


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
    LOG.info("BatchNorm layers kept in inference mode: %d", pin_batchnorm(m))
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


def encoder_loss_mask(lengths, frames):
    """Boolean mask (batch, frames) of the valid encoder frames."""
    import torch

    return torch.arange(frames, device=lengths.device)[None, :] < lengths[:, None]


def cmd_lora(a):
    """Train low-rank adapters on the top encoder layers, held close to the base model.

    The loss is the transducer loss on the staged labels plus `--kd` times the mean squared
    difference between the encoder output of the adapted model and of the base model (adapters
    switched off) on the same audio, relative to the base output's own energy. Checkpoints (the
    weight change of every adapted projection, as for `train`) are written every --save-every
    steps as <out stem>-s<step>.pt; pick one by scoring them, not by the loss."""
    import lora
    import torch

    stage = pathlib.Path(a.stage)
    rows = rows_of(stage, "train", "")
    LOG.info(
        "train: %d clips, %.1f min", len(rows), sum(r["duration"] for r in rows) / 60
    )
    dev = torch.device(a.device)
    m = load(a.model, a.device)
    from omegaconf import OmegaConf, open_dict

    ds = {"manifest_filepath": write_tmp(rows), "sample_rate": 16000, "batch_size": a.batch, "shuffle": True,
          "num_workers": 2, "pin_memory": True, "max_duration": 25.0, "min_duration": 0.3, "trim_silence": False}  # fmt: skip
    with open_dict(m.cfg):
        m.cfg.train_ds = ds
    m.setup_training_data(OmegaConf.create(ds))
    m.freeze()
    names = lora.wrap(m.encoder, a.layers, a.rank, a.alpha, a.dropout)
    params = []
    for mod in m.encoder.modules():
        if hasattr(mod, "A") and hasattr(mod, "base"):
            mod.A.requires_grad = mod.B.requires_grad = True
            params += [mod.A, mod.B]
    LOG.info(
        "adapters on %d projections, %.2f M trainable parameters",
        len(names),
        sum(p.numel() for p in params) / 1e6,
    )
    m.to(dev)
    LOG.info("BatchNorm layers kept in inference mode: %d", pin_batchnorm(m))
    opt = torch.optim.AdamW(params, lr=a.lr, weight_decay=1e-2, betas=(0.9, 0.98))
    warm = max(1, a.steps // 10)
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt,
        lambda s: (
            min(1.0, (s + 1) / warm)
            * max(0.1, 0.5 * (1 + math.cos(math.pi * s / a.steps)))
        ),
    )
    stem = pathlib.Path(a.out)
    step, loader = 0, iter(())
    while step < a.steps:
        try:
            batch = next(loader)
        except StopIteration:
            loader = iter(m._train_dl)
            continue
        sig, sig_len, tr, tr_len = [b.to(dev) for b in batch]
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=a.device == "cuda"):
            m.train()
            m.preprocessor.eval()
            enc, enc_len = m.forward(input_signal=sig, input_signal_length=sig_len)
            dec, tgt_len, _ = m.decoder(targets=tr, target_length=tr_len)
            joint = m.joint(encoder_outputs=enc, decoder_outputs=dec)
            nll = m.loss(
                log_probs=joint,
                targets=tr,
                input_lengths=enc_len,
                target_lengths=tgt_len,
            )
            kd = torch.zeros((), device=dev)
            if a.kd > 0:
                with torch.no_grad():
                    m.eval()
                    lora.enable(m.encoder, False)
                    ref, _ = m.forward(input_signal=sig, input_signal_length=sig_len)
                    lora.enable(m.encoder, True)
                mask = encoder_loss_mask(enc_len, enc.shape[-1])[:, None, :]
                diff = ((enc.float() - ref.float()) ** 2 * mask).sum()
                kd = diff / ((ref.float() ** 2 * mask).sum() + 1e-6)
            loss = nll + a.kd * kd
        opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(params, 1.0)
        opt.step()
        sched.step()
        step += 1
        if step % 10 == 0:
            LOG.info(
                "step %d nll %.3f kd %.4f lr %.2e",
                step,
                float(nll),
                float(kd),
                sched.get_last_lr()[0],
            )
        if step % a.save_every == 0 or step == a.steps:
            path = f"{stem.with_suffix('')}-s{step}.pt"
            d = lora.delta(lora.state(m.encoder), a.alpha)
            torch.save({k: v.to(torch.bfloat16) for k, v in d.items()}, path)
            LOG.info("saved %s (%d tensors)", path, len(d))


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
    lo = sub.add_parser(
        "lora", help="low-rank adapters with an encoder-output tie to the base"
    )
    lo.add_argument("--model", required=True)
    lo.add_argument("--stage", required=True)
    lo.add_argument(
        "--out", required=True, help="checkpoint name stem: <stem>-s<step>.pt"
    )
    lo.add_argument("--steps", type=int, default=600)
    lo.add_argument("--save-every", type=int, default=100)
    lo.add_argument("--lr", type=float, default=1e-4)
    lo.add_argument(
        "--layers", type=int, default=12, help="adapted layers, counted from the top"
    )
    lo.add_argument("--rank", type=int, default=8)
    lo.add_argument("--alpha", type=float, default=16.0)
    lo.add_argument("--dropout", type=float, default=0.05)
    lo.add_argument(
        "--kd",
        type=float,
        default=1.0,
        help="weight of the encoder-output tie to the base",
    )
    lo.add_argument("--batch", type=int, default=8)
    lo.add_argument("--device", default="cuda")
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
    {"eval": cmd_eval, "train": cmd_train, "lora": cmd_lora, "export": cmd_export}[
        a.cmd
    ](a)


if __name__ == "__main__":
    main()
