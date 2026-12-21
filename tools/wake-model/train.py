#!/usr/bin/env python3
"""Trains the wake-word heads and scores held-out clips. Runs on the GPU host (torch, CUDA).

    train.py --batch DIR --out DIR [--steps N] [--seed S] [--kinds generic,speaker]

`DIR` holds the `feat-fold<k>.npz` shards `features.py` wrote (fold -1 is the held-out reading take,
never trained on). For every kind of head:

  * one model per fold k is trained on the other folds and scores the clean clips of fold k
    (out-of-fold scores: every labelled clip is scored by a model that never saw its day or
    session), written to `OUT/oof-<kind>.jsonl`;
  * one final model is trained on all folds, scores the held-out take (`OUT/heldout-<kind>.jsonl`)
    and is exported to `OUT/<kind>.onnx` (input `x` (1, 16, 96), plus `vp` (1,) for the speaker
    head; output the window's logit).

A clip's score is the best window score. The training is multiple-instance: a positive clip only
needs its best window to fire, so no word timing is needed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
from heads import EMB, WIN, Head

POS = "pos"
NEG_LABELS = {
    "generic": ("neg_his", "neg_other"),
    "speaker": ("neg_his", "neg_other", "tv_name"),
}
MAX_NEG_WINDOWS = 80  # a long negative clip is cropped to this many windows per step
VP_JITTER = (
    -0.05,
    0.12,
)  # mean and sd added to the voiceprint score of an augmented variant


class ClipSet:
    """All clips of some folds: one embedding tensor on the GPU plus per-clip offsets."""

    def __init__(
        self, shards: dict[int, tuple[np.ndarray, list[dict]]], folds: list[int], device
    ):
        embs, self.meta = [], []
        for k in folds:
            e, m = shards[k]
            embs.append(e)
            self.meta.extend(m)
        self.emb = torch.from_numpy(np.concatenate(embs)).to(device)  # fp16
        n = np.array([m["n"] for m in self.meta])
        self.off = np.concatenate([[0], np.cumsum(n)])
        self.n_win = np.maximum(n - WIN + 1, 0)
        self.vp = np.array(
            [0.0 if m["vp"] is None else m["vp"] for m in self.meta], np.float32
        )
        self.variant = np.array([m["variant"] for m in self.meta])
        self.label = np.array([m["label"] for m in self.meta])
        self.device = device

    def batch(self, idx: np.ndarray, rng: np.random.Generator, crop_neg: bool):
        """Windows of the clips `idx`, padded: (B, W, 16, 96) float32, mask (B, W), vp (B,)."""
        starts, counts, vps = [], [], []
        for i in idx:
            n = int(self.n_win[i])
            s = int(self.off[i])
            if crop_neg and self.label[i] != POS and n > MAX_NEG_WINDOWS:
                s += int(rng.integers(0, n - MAX_NEG_WINDOWS + 1))
                n = MAX_NEG_WINDOWS
            starts.append(s)
            counts.append(n)
            v = float(self.vp[i])
            if self.variant[i] > 0:
                v += float(rng.normal(*VP_JITTER))
            vps.append(v)
        counts_a = np.array(counts)
        w = int(max(1, counts_a.max()))
        starts_a = np.array(starts)
        pos = (
            starts_a[:, None] + np.arange(w)[None, :]
        )  # (B, W) first embedding of each window
        mask = np.arange(w)[None, :] < counts_a[:, None]
        pos = np.where(mask, pos, starts_a[:, None])
        sel = torch.from_numpy(pos[:, :, None] + np.arange(WIN)[None, None, :]).to(
            self.device
        )
        x = self.emb[sel.clamp(max=self.emb.shape[0] - 1)].float()  # (B, W, 16, 96)
        return (
            x,
            torch.from_numpy(mask).to(self.device),
            torch.tensor(vps, dtype=torch.float32, device=self.device),
        )


def clip_logits(head: Head, x, mask, vp):
    b, w = x.shape[:2]
    flat = x.reshape(b * w, WIN, EMB)
    v = vp.unsqueeze(1).expand(b, w).reshape(-1) if head.speaker else None
    logit = head(flat, v).reshape(b, w)
    return logit.masked_fill(~mask, -30.0).max(dim=1).values


def train_head(
    pool: ClipSet, kind: str, steps: int, seed: int, batch: int = 48
) -> Head:
    rng = np.random.default_rng(seed)
    torch.manual_seed(seed)
    head = Head(speaker=(kind == "speaker")).to(pool.device)
    opt = torch.optim.AdamW(head.parameters(), lr=2e-3, weight_decay=1e-2)
    sched = torch.optim.lr_scheduler.OneCycleLR(
        opt, max_lr=3e-3, total_steps=steps, pct_start=0.1
    )
    pos_idx = np.flatnonzero(pool.label == POS)
    neg_idx = np.flatnonzero(np.isin(pool.label, NEG_LABELS[kind]) & (pool.n_win > 0))
    if len(pos_idx) == 0 or len(neg_idx) == 0:
        raise SystemExit(f"{kind}: no positives or no negatives in the training folds")
    neg_w = np.ones(len(neg_idx))
    head.train()
    for step in range(steps):
        if (
            step and step % 300 == 0
        ):  # hard-negative mining: favour the negatives it fires on
            neg_w = _mine(head, pool, neg_idx, rng)
        n_pos = batch // 3
        pi = rng.choice(pos_idx, n_pos)
        ni = rng.choice(neg_idx, batch - n_pos, p=neg_w / neg_w.sum())
        idx = np.concatenate([pi, ni])
        x, mask, vp = pool.batch(idx, rng, crop_neg=True)
        y = torch.tensor([1.0] * n_pos + [0.0] * (batch - n_pos), device=pool.device)
        logit = clip_logits(head, x, mask, vp)
        loss = F.binary_cross_entropy_with_logits(
            logit, y, pos_weight=torch.tensor(1.0, device=pool.device)
        )
        opt.zero_grad()
        loss.backward()
        opt.step()
        sched.step()
    head.eval()
    return head


@torch.no_grad()
def _mine(
    head: Head, pool: ClipSet, neg_idx: np.ndarray, rng: np.random.Generator
) -> np.ndarray:
    head.eval()
    best = np.zeros(len(neg_idx))
    sub = rng.choice(len(neg_idx), min(len(neg_idx), 2000), replace=False)
    for lo in range(0, len(sub), 64):
        ids = sub[lo : lo + 64]
        x, mask, vp = pool.batch(neg_idx[ids], rng, crop_neg=True)
        best[ids] = torch.sigmoid(clip_logits(head, x, mask, vp)).cpu().numpy()
    head.train()
    w = np.full(len(neg_idx), 0.2)
    w[sub] = 0.2 + 4.0 * best[sub] ** 0.5
    return w


@torch.no_grad()
def score_pool(head: Head, pool: ClipSet, only_clean: bool = True) -> list[dict]:
    rows = []
    rng = np.random.default_rng(0)
    todo = [
        i for i in range(len(pool.meta)) if (not only_clean or pool.variant[i] == 0)
    ]
    for lo in range(0, len(todo), 32):
        ids = np.array(todo[lo : lo + 32])
        valid = ids[pool.n_win[ids] > 0]
        best = {}
        if len(valid):
            # no cropping and no vp jitter at test time: the clip as recorded
            saved = pool.variant.copy()
            pool.variant[:] = 0
            x, mask, vp = pool.batch(valid, rng, crop_neg=False)
            pool.variant[:] = saved
            s = torch.sigmoid(clip_logits(head, x, mask, vp)).cpu().numpy()
            best = dict(zip(valid.tolist(), s.tolist(), strict=True))
        for i in ids:
            m = pool.meta[i]
            rows.append(
                {
                    "id": m["id"],
                    "label": m["label"],
                    "source": m["source"],
                    "group": m["group"],
                    "vp": m["vp"],
                    "audio_s": m["audio_s"],
                    "score": best.get(int(i), 0.0),
                }
            )
    return rows


def export_onnx(head: Head, path: Path) -> None:
    """Best effort: the weights are also saved as plain arrays (`<kind>.npz`), which the benchmark
    and the listener-side proposal can run without torch."""
    try:
        _export_onnx(head, path)
    except Exception as e:  # noqa: BLE001  # an exporter change must not lose the trained model
        print(f"train: onnx export failed ({type(e).__name__}: {e})", flush=True)


def _export_onnx(head: Head, path: Path) -> None:
    head = head.cpu().eval()
    x = torch.zeros(1, WIN, EMB)
    if head.speaker:
        torch.onnx.export(
            head,
            (x, torch.zeros(1)),
            str(path),
            input_names=["x", "vp"],
            output_names=["logit"],
            opset_version=17,
            dynamo=False,
        )
    else:
        torch.onnx.export(
            head,
            (x,),
            str(path),
            input_names=["x"],
            output_names=["logit"],
            opset_version=17,
            dynamo=False,
        )


def load_shards(batch: Path) -> dict[int, tuple[np.ndarray, list[dict]]]:
    out = {}
    for p in sorted(batch.glob("feat-fold*.npz")):
        k = int(p.stem.removeprefix("feat-fold"))
        z = np.load(p, allow_pickle=False)
        out[k] = (z["emb"], [json.loads(s) for s in z["meta"]])
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--batch", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--steps", type=int, default=1500)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--kinds", default="generic,speaker")
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"train: device {dev}", flush=True)
    shards = load_shards(a.batch)
    folds = sorted(k for k in shards if k >= 0)
    t0 = time.time()
    for kind in a.kinds.split(","):
        oof = []
        for k in folds:
            pool = ClipSet(shards, [f for f in sorted(shards) if f not in (k, -1)], dev)
            head = train_head(pool, kind, a.steps, a.seed + k)
            test = ClipSet(shards, [k], dev)
            oof += score_pool(head, test)
            print(f"train: {kind} fold {k} done at {time.time() - t0:.0f}s", flush=True)
            del pool, test
        (a.out / f"oof-{kind}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in oof)
        )
        final = train_head(
            ClipSet(shards, [f for f in sorted(shards) if f != -1], dev),
            kind,
            a.steps,
            a.seed + 99,
        )
        if -1 in shards:
            held = score_pool(final, ClipSet(shards, [-1], dev))
            (a.out / f"heldout-{kind}.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in held)
            )
        export_onnx(final, a.out / f"{kind}.onnx")
        np.savez(
            a.out / f"{kind}.npz",
            speaker=np.array(kind == "speaker"),
            **{k: v.cpu().numpy() for k, v in final.state_dict().items()},
        )
        print(f"train: {kind} final done at {time.time() - t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
