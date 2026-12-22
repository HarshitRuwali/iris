#!/usr/bin/env python3
"""Fine-tune the top of the recogniser in a small amount of GPU memory, then reinforce it on word errors.

  toplayers.py cache --model BASE.nemo --stage DIR --out CACHE [--split 12] [--variants 3] [--mem F]
  toplayers.py train --model BASE.nemo --cache CACHE --out STEM [--init X.pt] [--mode ce|rl] ...

The lower `--split` encoder layers are frozen, so their output is computed once per (augmented) clip
by `cache` and kept as bfloat16; `train` loads only the layers above it, the prediction network and
the joint. With `--mem 0.085` and small batches that fits in about 2 GB, beside another job.

Every module runs in the mode the exported model runs in. The encoder's convolution blocks hold
BatchNorm, and `model.train()` (which ft.py uses) switches those to batch statistics: the untuned
model scores 46.9 instead of 39.8 word error rate that way on the same clips, so a model trained like
that is tuned for a network that is never exported. Here only the adapters' own dropout and the LSTM
(whose dropout is 0; the GPU kernel needs training mode for its backward pass) are in training mode,
and the BatchNorm statistics never move.

`--split 0` caches the input of the first layer, so the whole encoder trains. `--rank 0` trains the
layers' own weights instead of adapters. SIGTERM makes `train` save a checkpoint and stop, so the card
can be handed back at short notice.

`--mode ce` is the transducer loss on the labels plus `--kd` times the distance of the encoder output
to the base model's. `--mode rl` samples `--samples` transcripts per clip from the model, gives each a
risk (word errors per reference word, plus fixed penalties for a wrong or a missing name, for speech
that came back empty and for text on silence) and lowers the probability of the ones that are worse
than the clip's average; `--ce` keeps a share of the plain loss as an anchor. `--margin` adds a hinge
on names that the listener's hotword search (`--hotwords`, `--margin-boost`) writes in clips without
one. Every checkpoint is scored on the dev part with that search at each of `--boosts`.

The saved file holds the weight change of every trained tensor against the base model, the format
`ft.py eval` and `ft.py export` take.
"""

import argparse
import collections
import json
import math
import pathlib
import random
import signal
import sys
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.extend(str(d) for d in (_HERE.parent, _HERE))
import lora
import textmetrics

NAME = "iris"


def words(text):
    return textmetrics.normalize(text or "")


def risk(ref, hyp, name_w=1.0, lost_w=1.0, invent_w=0.5):
    """Cost of writing `hyp` for a clip that says `ref`. A `ref` of None is a clip nobody could write down
    but in which nobody said the name either: only the name costs anything there."""
    if ref is None:
        return name_w * (NAME in words(hyp))
    r, h = words(ref), words(hyp)
    if not r:
        cost = invent_w if h else 0.0
    else:
        e, n = textmetrics.word_errors(r, h)
        cost = min(e / n, 1.5) + (0.0 if h else lost_w)
    return cost + name_w * abs(int(NAME in r) - int(NAME in h))


# the listener decodes a clip that came out empty again with this much silence on each side
RETRY_PAD_S = 0.5


def load_rows(stage, part):
    """The rows of a part; `devpad` is `dev` with the silence of the listener's second try."""
    name = "dev" if part == "devpad" else part
    text = (pathlib.Path(stage) / f"{name}.jsonl").read_text()
    rows = [json.loads(x) for x in text.splitlines()]
    return [{**r, "pad": RETRY_PAD_S} for r in rows] if part == "devpad" else rows


# ---- cache -----------------------------------------------------------------------------------


def cmd_cache(a):
    import augment5
    import ft
    import numpy as np
    import torch

    torch.cuda.set_per_process_memory_fraction(a.mem)
    m = ft.load(a.model, "cpu")
    enc = m.encoder.to(torch.bfloat16)
    m.preprocessor.cuda()
    enc.cuda().eval()
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    grabbed = {}

    def grab(_mod, args, kwargs):
        grabbed["x"] = kwargs["x"]

    enc.layers[a.split].register_forward_pre_hook(grab, with_kwargs=True)
    for part in a.parts.split(","):
        variants = 0 if part.startswith("dev") else a.variants
        rows = load_rows(a.stage, part)
        jobs = [(r, v) for r in rows for v in range(variants + 1)]
        jobs.sort(key=lambda j: j[0]["secs"])
        packed, meta, i = [], [], 0
        batches = []
        while i < len(jobs):
            n = max(
                1, min(64, int(a.seconds / jobs[min(i + 63, len(jobs) - 1)][0]["secs"]))
            )
            batches.append(jobs[i : i + n])
            i += n
        t0 = time.time()
        for b, wavs in zip(batches, augment5.batches(a.stage, batches, a.workers)):
            x = [torch.from_numpy(np.array(w)) for w in wavs]
            ln = torch.tensor([len(v) for v in x]).cuda()
            s = torch.nn.utils.rnn.pad_sequence(x, batch_first=True).cuda()
            with torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
                f, fl = m.preprocessor(input_signal=s, length=ln)
                e, el = enc(audio_signal=f, length=fl)
            low = grabbed["x"].to(torch.bfloat16).cpu()
            top = e.transpose(1, 2).to(torch.bfloat16).cpu()
            for k, (r, v) in enumerate(b):
                n = int(el[k])
                packed.append((low[k, :n].clone(), top[k, :n].clone()))
                meta.append(
                    {**{q: r.get(q) for q in ("id", "text", "kind", "secs")}, "v": v}
                )
        torch.save({"split": a.split, "meta": meta, "x": packed}, out / f"{part}.pt")
        print(f"{part}: {len(meta)} items in {time.time() - t0:.0f} s", flush=True)
    print("peak MiB", torch.cuda.max_memory_reserved() // 2**20)


# ---- model top -------------------------------------------------------------------------------


def top_forward(enc, split, x, n):
    """The encoder from layer `split` on, for cached inputs `x` (B, T, D) of lengths `n`."""
    import torch

    _, pos = enc.pos_enc(x=torch.zeros_like(x[:1]), cache_len=0)
    pad, att = enc._create_masks(
        att_context_size=enc.att_context_size, padding_length=n, max_audio_length=x.size(1), offset=None, device=x.device
    )  # fmt: skip
    for layer in enc.layers[split:]:
        x = layer(x=x, att_mask=att, pos_emb=pos, pad_mask=pad)
    return x if enc.out_proj is None else enc.out_proj(x)


class Hotwords:
    """The boosted phrases as sherpa-onnx 1.13.8 follows them with one active path.

    A state is the part of a phrase matched so far; `next(state)` are the tokens that continue it, and
    each of them gets the whole boost before the best token is picked. The per-word scores of the hotword
    file only enter the path's total, which decides nothing when there is one path: every phrase in the
    file is boosted by the same HOTWORDS_SCORE."""

    def __init__(self, phrases):
        self.ends = {tuple(p) for p in phrases}
        self.states = sorted({p[:k] for p in self.ends for k in range(len(p))})
        known = set(self.states) | self.ends
        self.next = {
            s: [p[len(s)] for p in known if len(p) == len(s) + 1 and p[: len(s)] == s]
            for s in self.states
        }

    def follow(self, state, tok):
        """The state after `tok`: the longest end of the text so far that starts a phrase."""
        seq = (*state, tok)
        while seq:
            if seq in self.ends:
                return ()
            if seq in self.next:
                return seq
            seq = seq[1:]
        return ()


# tokens per frame at most, as in sherpa-onnx
MAX_SYMBOLS = 10


def sample(m, enc, n, temp, hot=None, boost=0.0, trace=None):
    """One transcript (token ids) per row of `enc` (B, T, D); greedy when temp is 0. With `hot`
    (Hotwords) and a `boost` this is the listener's search. `trace` gets the frame of every token, per row."""
    import torch

    B, T, _ = enc.shape
    blank = m.joint.num_classes_with_blank - 1
    dec, joint = m.decoder, m.joint
    f = joint.enc(enc)
    g, state = dec.predict(None, None, add_sos=False, batch_size=B)
    g = joint.pred(g)
    hyps = [[] for _ in range(B)]
    if boost:
        number = {s: k for k, s in enumerate(hot.states)}
        bias = torch.zeros(len(number), blank + 1, device=enc.device)
        for s, k in number.items():
            bias[k, hot.next[s]] = boost
        at = [()] * B
        where = torch.zeros(B, dtype=torch.long, device=enc.device)
    for t in range(T):
        live = n > t
        for _ in range(MAX_SYMBOLS):
            logits = joint.joint_net(f[:, t : t + 1] + g).view(B, -1).float()
            if boost:
                logits = logits.log_softmax(-1) + bias[where]
            if temp:
                tok = torch.distributions.Categorical(logits=logits / temp).sample()
            else:
                tok = logits.argmax(-1)
            tok = torch.where(live, tok, torch.full_like(tok, blank))
            emit = tok != blank
            rows = emit.nonzero().flatten().tolist()
            if not rows:
                break
            for i, v in zip(rows, tok[emit].tolist()):
                hyps[i].append(v)
                if trace is not None:
                    trace[i].append(t)
                if boost:
                    at[i] = hot.follow(at[i], v)
            if boost:
                where = torch.tensor([number[s] for s in at], device=enc.device)
            g2, st2 = dec.predict(
                tok.clamp(max=blank - 1)[:, None], state, add_sos=False, batch_size=B
            )
            g = torch.where(emit[:, None, None], joint.pred(g2), g)
            state = [torch.where(emit[None, :, None], a, b) for a, b in zip(st2, state)]
            live = emit
    return hyps


def name_spots(hyp, name):
    """[(position in `hyp`, name token)] of every full spelling of `name`, without its first token.

    The first token is the word "I", which is right in many clips; what follows it makes it the name."""
    k = len(name)
    starts = [i for i in range(len(hyp) - k + 1) if hyp[i : i + k] == name]
    return [(i + j, name[j]) for i in starts for j in range(1, k)]


def batch_of(cache, idx, dev):
    import torch

    n = torch.tensor([len(cache["x"][i][0]) for i in idx], device=dev)
    pad = torch.nn.utils.rnn.pad_sequence
    low = pad([cache["x"][i][0] for i in idx], batch_first=True).to(dev)
    top = pad([cache["x"][i][1] for i in idx], batch_first=True).to(dev)
    return low, top, n


def nll(m, enc, n, targets):
    """Per-row negative log likelihood of the token lists `targets`."""
    import torch

    tl = torch.tensor([len(t) for t in targets], device=enc.device)
    tr = torch.nn.utils.rnn.pad_sequence(
        [torch.tensor(t or [0]) for t in targets], batch_first=True
    ).to(enc.device)
    d, _, _ = m.decoder(targets=tr, target_length=tl)
    j = m.joint(encoder_outputs=enc.transpose(1, 2), decoder_outputs=d)
    red, m.loss.reduction = m.loss.reduction, None
    out = m.loss(log_probs=j.float(), targets=tr, input_lengths=n, target_lengths=tl)
    m.loss.reduction = red
    return out.view(-1)


def by_cells(items, frames, hyps, limit):
    """`items` in groups whose loss table (transcripts x frames x tokens) stays within `limit` cells."""
    group, t, u = [], 0, 0
    for j in sorted(items, key=lambda j: frames[j] * (len(hyps[j]) + 1)):
        t2, u2 = max(t, frames[j]), max(u, len(hyps[j]) + 1)
        if group and (len(group) + 1) * t2 * u2 > limit:
            yield group
            group, t2, u2 = [], frames[j], len(hyps[j]) + 1
        group.append(j)
        t, u = t2, u2
    if group:
        yield group


def second_try(m, split, again, idx, hyps, hot, dev):
    """Decode the clips of `idx` that came out empty once more from `again`, as the listener does."""
    for boost, texts in hyps.items():
        todo = [k for k, t in enumerate(texts) if not t]
        if not todo:
            continue
        low, _, n = batch_of(again, [idx[k] for k in todo], dev)
        e = top_forward(m.encoder, split, low, n)
        for k, t in zip(todo, sample(m, e, n, 0, hot, boost)):
            texts[k] = t


def evaluate(m, split, cache, dev, hot=None, boosts=(0.0,), again=None):
    """{boost: greedy scores on the dev part}: word errors, name recall, false names (all, and on the clips the
    live recogniser wrote the name on by mistake), lost, invented."""
    import torch

    drops = [
        x for x in m.encoder.modules() if isinstance(x, torch.nn.Dropout) and x.training
    ]
    for x in drops:
        x.eval()
    order = sorted(range(len(cache["x"])), key=lambda i: len(cache["x"][i][0]))
    c = {b: collections.Counter() for b in boosts}
    for k in range(0, len(order), 128):
        idx = order[k : k + 128]
        low, _, n = batch_of(cache, idx, dev)
        with torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
            e = top_forward(m.encoder, split, low, n)
            hyps = {b: sample(m, e, n, 0, hot, b) for b in boosts}
            if again:
                second_try(m, split, again, idx, hyps, hot, dev)
        for b in boosts:
            for i, ids in zip(idx, hyps[b]):
                tally(c[b], cache["meta"][i], m.tokenizer.ids_to_text(ids))
    for x in drops:
        x.train()
    return {b: summary(x) for b, x in c.items()}


def tally(c, row, text):
    """Add one transcript of the clip `row` to the counts `c`."""
    hyp = words(text)
    if row["kind"] == "pos":
        c.update(pos=1, hit=NAME in hyp)
        return
    c.update(neg=1, false=NAME in hyp)
    if row["kind"] == "hard":
        c.update(hard=1, hfalse=NAME in hyp)
    if row["text"] is None:  # nobody knows what was said, only that it was not the name
        return
    ref = words(row["text"])
    if ref:
        e, w = textmetrics.word_errors(ref, hyp)
        c.update(err=e, words=w, speech=1, lost=not hyp)
    else:
        c.update(silent=1, invent=bool(hyp))


def summary(c):
    """The counts of `tally` as one row."""
    pairs = {"name": ("hit", "pos"), "false": ("false", "neg"), "hard": ("hfalse", "hard"),
             "lost": ("lost", "speech"), "invent": ("invent", "silent")}  # fmt: skip
    out = {"wer": round(100 * c["err"] / max(1, c["words"]), 2)}
    return {**out, **{k: f"{c[a]}/{c[b]}" for k, (a, b) in pairs.items()}}


def goal(row):
    """One number for a dev row, lower is better: word error rate plus the shares of missed names, false
    names (weighted ten times: every one wakes the house), lost speech and text on silence (a tenth)."""

    def share(key):
        a, b = map(int, row[key].split("/"))
        return a / b if b else 0.0

    named = share("name") if not row["name"].endswith("/0") else 1.0
    wrong = row["wer"] / 100 + (1 - named) + 10 * share("false")
    return round(wrong + share("lost") + 0.1 * share("invent"), 4)


def mix_of(spec, groups):
    """{kind: weight} of "speech=5,pos=2"; a kind without clips stops the run, it would be left out unseen."""
    mix = {k: float(v) for k, v in (x.split("=") for x in spec.split(","))}
    mix = {k: v for k, v in mix.items() if v > 0}
    missing = sorted(set(mix) - set(groups))
    if missing:
        raise SystemExit(
            f"--mix names kinds without clips: {missing} (is an --extra part missing?)"
        )
    return mix


def relabel(cache, stage, parts):
    """Take text and kind of the cached clips from the stage as it is now; clips not in it are left out."""
    now = {r["id"]: r for p in parts for r in load_rows(stage, p)}
    kept = [k for k, r in enumerate(cache["meta"]) if r["id"] in now]
    new = [{q: now[cache["meta"][k]["id"]][q] for q in ("text", "kind")} for k in kept]
    cache["meta"] = [{**cache["meta"][k], **v} for k, v in zip(kept, new)]
    cache["x"] = [cache["x"][k] for k in kept]


class Trainer:
    """The trained part of the model, its optimiser and its data."""

    def __init__(self, a):
        import torch

        self.a, self.dev, self.rng = a, torch.device("cuda"), random.Random(a.seed)
        self.cache = torch.load(pathlib.Path(a.cache) / "train.pt", mmap=True)
        for part in a.extra.split(",") if a.extra else []:
            more = torch.load(pathlib.Path(a.cache) / f"{part}.pt", mmap=True)
            self.cache["meta"] = self.cache["meta"] + more["meta"]
            self.cache["x"] = self.cache["x"] + more["x"]
        self.dcache = torch.load(pathlib.Path(a.cache) / "dev.pt", mmap=True)
        self.again = torch.load(pathlib.Path(a.cache) / "devpad.pt", mmap=True)
        if a.stage:
            parts = ["train", *(a.extra.split(",") if a.extra else [])]
            relabel(self.cache, a.stage, parts)
            relabel(self.dcache, a.stage, ["dev"])
            relabel(self.again, a.stage, ["dev"])
        same = [r["id"] for r in self.again["meta"]] == [
            r["id"] for r in self.dcache["meta"]
        ]
        if not same:
            raise SystemExit("dev and devpad list different clips")
        self.split = self.cache["split"]
        self.log = {"args": vars(a), "eval": []}
        self.tot = collections.Counter()
        self._model()
        self._optimiser()
        self.groups = {}
        for i, r in enumerate(self.cache["meta"]):
            self.groups.setdefault(r["kind"], []).append(i)
        self.mix = mix_of(a.mix, self.groups)
        text = pathlib.Path(a.hotwords).read_text() if a.hotwords else "Iris"
        phrases = [x.split(" :")[0].strip() for x in text.splitlines() if x.strip()]
        self.hot = Hotwords([self.m.tokenizer.text_to_ids(x) for x in phrases])
        self.toks = [
            self.m.tokenizer.text_to_ids(r["text"] or "") for r in self.cache["meta"]
        ]

    def _model(self):
        import ft
        import torch

        a = self.a
        m = self.m = ft.load(a.model, "cpu")
        trained = ("decoder.", "joint.") + (() if a.rank else ("encoder.layers.",))
        # taken before --init is applied: a checkpoint is always the change against the base model
        self.base = {
            n: p.detach().float().clone()
            for n, p in m.named_parameters()
            if n.startswith(trained)
        }
        if a.init:
            ft.apply_delta(m, a.init)
        for i in range(self.split):
            m.encoder.layers[i] = torch.nn.Identity()
        m.freeze()
        if a.rank:
            m.encoder.to(torch.bfloat16)
            top = len(m.encoder.layers) - self.split
            lora.wrap(m.encoder, top, a.rank, a.alpha, a.dropout)
        for part in (m.encoder, m.decoder, m.joint):
            part.to(self.dev)
        m.eval()

    def _optimiser(self):
        import torch

        a, m = self.a, self.m
        self.body = []
        for mod in m.encoder.modules():
            if hasattr(mod, "A") and hasattr(mod, "base"):
                mod.A.data, mod.B.data = mod.A.data.float(), mod.B.data.float()
                mod.drop.train()
                self.body += [mod.A, mod.B]
        named = list(m.named_parameters())
        if not a.rank:
            self.body = [p for n, p in named if n.startswith("encoder.layers.")]
        head = [p for n, p in named if n.startswith(("decoder.", "joint."))]
        self.head = head if a.head_lr > 0 else []
        for p in self.body + self.head:
            p.requires_grad = True
        for mod in m.decoder.modules():
            if isinstance(mod, torch.nn.LSTM):
                mod.dropout = 0.0
                mod.train()
        groups = [{"params": self.body, "lr": a.lr}]
        if self.head:
            groups.append({"params": self.head, "lr": a.head_lr})
        self.opt = torch.optim.AdamW(groups, weight_decay=1e-2, betas=(0.9, 0.98))
        warm = max(1, a.steps // 10)
        self.sched = torch.optim.lr_scheduler.LambdaLR(
            self.opt,
            lambda s: (
                min(1.0, (s + 1) / warm)
                * max(0.1, 0.5 * (1 + math.cos(math.pi * s / a.steps)))
            ),
        )

    def pick(self):
        """Clip numbers of one batch, drawn by the mix, within --batch clips, --max-frames frames
        and --max-cells of the loss table (frames by tokens), which is what fills the card."""
        kinds, weights = list(self.mix), list(self.mix.values())
        idx, frames, size = [], 0, 0
        while len(idx) < self.a.batch:
            i = self.rng.choice(self.groups[self.rng.choices(kinds, weights)[0]])
            frames = max(frames, len(self.cache["x"][i][0]))
            size = max(size, len(self.toks[i]) + 1)
            area = frames * (len(idx) + 1)
            if idx and (area > self.a.max_frames or area * size > self.a.max_cells):
                break
            idx.append(i)
        return idx

    def step(self):
        """One update."""
        import torch

        self.opt.zero_grad(set_to_none=True)
        for _ in range(self.a.accum):
            self._backward(self.pick())
        torch.nn.utils.clip_grad_norm_(self.body + self.head, self.a.clip)
        self.opt.step()
        self.sched.step()

    def _backward(self, idx):
        import torch

        a, m = self.a, self.m
        low, ref, n = batch_of(self.cache, idx, self.dev)
        with torch.autocast("cuda", dtype=torch.bfloat16):
            e = top_forward(m.encoder, self.split, low, n)
            mask = (torch.arange(e.size(1), device=self.dev)[None] < n[:, None])[..., None]  # fmt: skip
            diff = (((e.float() - ref.float()) ** 2) * mask).sum()
            kd = diff / (((ref.float() ** 2) * mask).sum() + 1e-6)
            loss = a.kd * kd
            if a.ce > 0:
                tgt = [self.toks[i] for i in idx]
                # over the batch's tokens: a mean of per-clip rates lets an empty label, which has one
                # token, pull ten times harder than a sentence, and the model learns to drop speech
                known = [self.cache["meta"][i]["text"] is not None for i in idx]
                size = sum(len(t) + 1 for t, ok in zip(tgt, known) if ok)
                keep = torch.tensor(known, device=self.dev)
                ce = (nll(m, e, n, tgt) * keep).sum() / max(1, size)
                loss = loss + a.ce * ce
                self.tot["ce"] += float(ce.detach())
            if a.margin > 0:
                loss = loss + a.margin * self._margin(idx, e, n)
        if a.mode == "rl":
            loss = (
                loss + (e.float() * self._reinforce(idx, e.detach().float(), n)).sum()
            )
        (loss / a.accum).backward()
        self.tot["kd"] += float(kd.detach())

    def _margin(self, idx, e, n):
        """Hinge on the name written by the listener's search, at --margin-boost, where nobody said it.

        At every token of such a name the boosted token has to lose against the best other one."""
        import torch

        a, m, meta = self.a, self.m, self.cache["meta"]
        rows = [
            k
            for k, i in enumerate(idx)
            if NAME not in words(meta[i]["text"]) and meta[i]["kind"] != "pos"
        ]
        if not rows:
            return e.sum() * 0
        trace = [[] for _ in rows]
        with torch.no_grad():
            hyps = sample(
                m, e[rows].detach(), n[rows], 0, self.hot, a.margin_boost, trace=trace
            )
        name = m.tokenizer.text_to_ids("Iris")
        spots = [
            (q, p, tok) for q, h in enumerate(hyps) for p, tok in name_spots(h, name)
        ]
        self.tot["wrong"] += len(spots) / (len(name) - 1) / len(rows)
        if not spots:
            return e.sum() * 0
        q, p, tok = (torch.tensor(x, device=self.dev) for x in zip(*spots))
        used = sorted(set(q.tolist()))
        at = torch.tensor([used.index(x) for x in q.tolist()], device=self.dev)
        tl = torch.tensor([len(hyps[x]) for x in used], device=self.dev)
        tr = [torch.tensor(hyps[x], device=self.dev) for x in used]
        tr = torch.nn.utils.rnn.pad_sequence(tr, batch_first=True)
        g = m.decoder(targets=tr, target_length=tl)[0].transpose(1, 2)[at, p]
        frame = torch.tensor([trace[x][y] for x, y, _ in spots], device=self.dev)
        f = e[torch.tensor(rows, device=self.dev)[q], frame]
        lp = m.joint.joint_net(m.joint.enc(f) + m.joint.pred(g)).float().log_softmax(-1)
        want = lp.gather(1, tok[:, None])[:, 0]
        rest = lp.scatter(1, tok[:, None], float("-inf")).max(1).values
        return (want + a.margin_boost - rest).clamp(min=0).sum() / len(rows)

    def _reinforce(self, idx, e, n):
        """Lower the probability of sampled transcripts worse than their clip's average, raise the others'.

        Returns the gradient for the encoder output `e`; the decoder and joint get theirs here."""
        import torch

        a, m, S = self.a, self.m, self.a.samples
        with torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
            many = e.repeat_interleave(S, 0)
            hyps = sample(m, many, n.repeat_interleave(S), a.temp, self.hot, a.boost)
        rows = [self.cache["meta"][i] for i in idx for _ in range(S)]
        cost = [
            risk(r["text"], m.tokenizer.ids_to_text(h), a.name_w, a.lost_w, a.invent_w)
            for r, h in zip(rows, hyps)
        ]
        cost = torch.tensor(cost, device=self.dev)
        adv = (cost.view(-1, S) - cost.view(-1, S).mean(1, keepdim=True)).flatten()
        self.tot["risk"] += float(cost.mean())
        leaf = e.requires_grad_(True)
        use = adv.abs().gt(1e-6).nonzero().flatten().tolist()
        for part in by_cells(
            use, [int(n[j // S]) for j in range(len(hyps))], hyps, a.rl_cells
        ):
            k = torch.tensor([j // S for j in part], device=self.dev)
            t = int(n[k].max())
            with torch.autocast("cuda", dtype=torch.bfloat16):
                lp = -nll(m, leaf[k, :t], n[k], [hyps[j] for j in part])
            (a.rl * (adv[part] * lp).sum() / len(hyps) / a.accum).backward()
        return torch.zeros_like(e) if leaf.grad is None else leaf.grad * a.accum

    def report(self, step):
        """Score the dev part at every boost and print the rows; the step counts by the mean over the boosts,
        since the best single one moves with one name more or less."""
        rows = evaluate(
            self.m,
            self.split,
            self.dcache,
            self.dev,
            self.hot,
            self.a.boosts,
            self.again,
        )
        goals = {b: goal(s) for b, s in rows.items()}
        mean = sum(goals.values()) / len(goals)
        self.log["eval"].append({"step": step, "goal": mean, "rows": rows})
        for b, s in rows.items():
            print("eval", step, f"boost {b:g}", s, goals[b], flush=True)

    def save(self, step):
        """The change of every trained tensor against the base model, as <out>-last.pt, and as
        <out>-best.pt when no earlier step had a lower goal. A whole-encoder change is 1.2 GB, so a run
        keeps those two."""
        import torch

        a = self.a
        d = lora.delta(lora.state(self.m.encoder), a.alpha) if a.rank else {}
        if a.init and a.rank:
            for k, v in torch.load(a.init, map_location="cpu").items():
                if k.startswith("encoder."):
                    d[k] = d[k] + v.float() if k in d else v.float()
        for n, p in self.m.named_parameters():
            if n in self.base:
                d[n] = p.detach().float().cpu() - self.base[n]
        kind = {True: torch.bfloat16, False: torch.float32}
        d = {k: v.to(kind[k.startswith("encoder.")]) for k, v in d.items()}
        last = pathlib.Path(f"{a.out}-last.pt")
        part = last.with_suffix(".part")
        torch.save(d, part)
        part.replace(last)
        scores = {e["step"]: e["goal"] for e in self.log["eval"]}
        trained = [v for k, v in scores.items() if k]
        if step in scores and trained and scores[step] <= min(trained):
            self.log["best"] = step
            best = pathlib.Path(f"{a.out}-best.pt")
            best.unlink(missing_ok=True)
            best.hardlink_to(last)
        pathlib.Path(f"{a.out}.json").write_text(json.dumps(self.log, indent=1))


def cmd_train(a):
    import torch

    torch.cuda.set_per_process_memory_fraction(a.mem)
    torch.manual_seed(a.seed)
    t = Trainer(a)
    print("items", {k: len(v) for k, v in t.groups.items()}, "mix", t.mix, flush=True)
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    t.report(0)
    t0 = time.time()
    for step in range(1, a.steps + 1):
        t.step()
        if step % 25 == 0:
            mean = {k: round(v / 25 / a.accum, 4) for k, v in t.tot.items()}
            print(step, mean, f"{time.time() - t0:.0f}s", flush=True)
            t.tot.clear()
        if stop:
            t.save(step)
            print("stopped at step", step, flush=True)
            return
        if step % a.save_every == 0 or step == a.steps:
            t.report(step)
            t.save(step)
    print("peak MiB", torch.cuda.max_memory_reserved() // 2**20)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser(
        "cache", help="run the frozen lower layers once per augmented clip"
    )
    c.add_argument("--model", required=True)
    c.add_argument("--stage", required=True)
    c.add_argument("--out", required=True)
    c.add_argument(
        "--parts",
        default="dev,devpad,train",
        help="stage parts; `other` is for --mode rl",
    )
    c.add_argument("--split", type=int, default=12)
    c.add_argument("--variants", type=int, default=3)
    c.add_argument("--workers", type=int, default=6)
    c.add_argument("--seconds", type=float, default=400, help="audio seconds per batch")
    c.add_argument(
        "--mem", type=float, default=0.9, help="share of the card this process may use"
    )
    t = sub.add_parser("train", help="train the layers above the cache")
    t.add_argument("--model", required=True)
    t.add_argument("--cache", required=True)
    t.add_argument("--out", required=True, help="checkpoint name stem")
    t.add_argument(
        "--stage", default="", help="take the labels from here instead of the cache"
    )
    t.add_argument("--extra", default="", help="more cached parts to train on")
    t.add_argument("--init", default="", help="start from this weight change")
    t.add_argument("--mode", choices=("ce", "rl"), default="ce")
    t.add_argument("--steps", type=int, default=600)
    t.add_argument("--save-every", type=int, default=150)
    t.add_argument("--lr", type=float, default=2e-4, help="adapter learning rate")
    t.add_argument(
        "--head-lr", type=float, default=2e-5, help="decoder and joint; 0 freezes them"
    )
    t.add_argument(
        "--rank",
        type=int,
        default=16,
        help="adapter rank; 0 trains the weights themselves",
    )
    t.add_argument("--alpha", type=float, default=16.0)
    t.add_argument("--dropout", type=float, default=0.05)
    t.add_argument("--kd", type=float, default=0.5)
    t.add_argument("--ce", type=float, default=1.0)
    t.add_argument("--rl", type=float, default=1.0)
    t.add_argument("--samples", type=int, default=4)
    t.add_argument("--temp", type=float, default=1.0)
    t.add_argument(
        "--hotwords",
        default="",
        help="the hotword file of the listener; without it only the name",
    )
    t.add_argument(
        "--margin",
        type=float,
        default=0.0,
        help="weight of the loss on wrongly written names",
    )
    t.add_argument(
        "--margin-boost", type=float, default=3.0, help="boost its search runs at"
    )
    t.add_argument(
        "--boost",
        type=float,
        default=0.0,
        help="rl: sample with this boost on the name",
    )
    t.add_argument(
        "--boosts",
        type=lambda s: [float(x) for x in s.split(",")],
        default=[0.0, 2.0, 4.0],
        help="boosts the dev part is scored at",
    )
    t.add_argument(
        "--name-w", type=float, default=1.0, help="rl: a wrong or missing name"
    )
    t.add_argument("--lost-w", type=float, default=1.0, help="rl: speech left empty")
    t.add_argument("--invent-w", type=float, default=0.5, help="rl: text on silence")
    t.add_argument(
        "--rl-cells", type=int, default=250000, help="loss table size per backward pass"
    )
    t.add_argument(
        "--mix",
        default="speech=5,hard=1,pos=2,syn=1,near=1,silent=0.4,ami=2",
        help="sampling weight per clip kind",
    )
    t.add_argument("--batch", type=int, default=48)
    t.add_argument("--max-cells", type=int, default=250_000)
    t.add_argument("--max-frames", type=int, default=4000)
    t.add_argument("--accum", type=int, default=1)
    t.add_argument("--clip", type=float, default=1.0)
    t.add_argument("--seed", type=int, default=1)
    t.add_argument("--mem", type=float, default=0.9)
    a = ap.parse_args(argv)
    {"cache": cmd_cache, "train": cmd_train}[a.cmd](a)


if __name__ == "__main__":
    main()
