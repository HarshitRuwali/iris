"""Own decoding engine for Parakeet Unified (RNN-T) over onnxruntime.

Pieces, each switchable:
  * features + encoder + prediction network + joiner from the sherpa-onnx model files;
  * time-synchronous beam search (several symbols per frame, hypotheses merged by tokens);
  * `NgramLM`: shallow fusion of a token n-gram (domain mix + generic prior);
  * `BiasGraph`: per-request context biasing as an Aho-Corasick prefix tree over BPE tokens;
  * N-best list and a per-utterance confidence.

Pure numpy and onnxruntime; no audio is read from disk here.
"""

import math
import re
from collections import OrderedDict
from dataclasses import dataclass

import numpy as np

SR = 16000
BLANK = 1024
NEUTRAL_RE = re.compile(r"^[^\w']*$")


# ----------------------------------------------------------------------------- features
def _hz_to_mel(f):
    f = np.asarray(f, dtype=np.float64)
    lin = f / (200.0 / 3)
    logstep = math.log(6.4) / 27.0
    return np.where(
        f >= 1000.0, 15.0 + np.log(np.maximum(f, 1e-9) / 1000.0) / logstep, lin
    )


def _mel_to_hz(m):
    m = np.asarray(m, dtype=np.float64)
    logstep = math.log(6.4) / 27.0
    return np.where(m >= 15.0, 1000.0 * np.exp(logstep * (m - 15.0)), m * (200.0 / 3))


def mel_filterbank(n_mels=128, n_fft=512, sr=SR):
    """Slaney mel filters with area normalisation, as NeMo's librosa call builds them."""
    fft_f = np.linspace(0, sr / 2, n_fft // 2 + 1)
    mel_pts = np.linspace(_hz_to_mel(0.0), _hz_to_mel(sr / 2), n_mels + 2)
    hz = _mel_to_hz(mel_pts)
    fb = np.zeros((n_mels, n_fft // 2 + 1))
    for i in range(n_mels):
        lo, mid, hi = hz[i], hz[i + 1], hz[i + 2]
        up = (fft_f - lo) / max(mid - lo, 1e-9)
        down = (hi - fft_f) / max(hi - mid, 1e-9)
        fb[i] = np.maximum(0, np.minimum(up, down)) * (2.0 / (hi - lo))
    return fb.astype(np.float32)


class Features:
    """NeMo-style log-mel features: preemphasis 0.97, 25 ms Hann, 10 ms hop, per-feature normalisation."""

    def __init__(self):
        self.fb = mel_filterbank()
        self.win = np.hanning(402)[1:-1].astype(np.float32)  # symmetric Hann of 400
        self.win = np.pad(self.win, (56, 56))  # centred in a 512 window

    def __call__(self, pcm):
        x = np.asarray(pcm, dtype=np.float32)
        x = np.concatenate([x[:1], x[1:] - 0.97 * x[:-1]]) if len(x) else x
        x = (
            np.pad(x, (256, 256), mode="reflect")
            if len(x) > 256
            else np.pad(x, (256, 256))
        )
        n = 1 + (len(x) - 512) // 160
        idx = np.arange(512)[None, :] + 160 * np.arange(n)[:, None]
        spec = np.fft.rfft(x[idx] * self.win, axis=1)
        mel = (np.abs(spec) ** 2).astype(np.float32) @ self.fb.T
        feat = np.log(mel + 2.0**-24)
        feat = feat[: 1 + len(pcm) // 160]
        mean = feat.mean(axis=0, keepdims=True)
        std = (
            feat.std(axis=0, ddof=1, keepdims=True)
            if len(feat) > 1
            else np.ones_like(mean)
        )
        return ((feat - mean) / (std + 1e-5)).astype(np.float32)


# ----------------------------------------------------------------------------- tokens
class Vocab:
    """`tokens.txt` (id order) plus a BPE segmenter driven by the vocabulary's merge order."""

    def __init__(self, tokens_path, bpe_vocab_path=None):
        self.pieces = []
        with open(tokens_path, encoding="utf-8") as f:
            for line in f:
                self.pieces.append(line.rstrip("\n").rsplit(" ", 1)[0])
        self.size = BLANK  # ids 0..1023 are text; 1024 is blank
        self.id = {p: i for i, p in enumerate(self.pieces[: self.size])}
        # rank: lower id merged earlier (the .vocab scores are minus the id)
        self.rank = dict(self.id)
        if bpe_vocab_path:
            with open(bpe_vocab_path, encoding="utf-8") as f:
                for i, line in enumerate(f):
                    p = line.split("\t")[0]
                    if p in self.id:
                        self.rank[p] = i
        # case folding: a cased piece maps to its lower-case twin when the vocabulary has one
        self.fold = np.arange(self.size, dtype=np.int64)
        for p, i in self.id.items():
            low = p.lower()
            if low != p and low in self.id:
                self.fold[i] = self.id[low]
        self.neutral = np.array(
            [
                bool(NEUTRAL_RE.match(p.replace("▁", ""))) and p != "▁"
                for p in self.pieces[: self.size]
            ]
        )
        self.neutral[0] = True  # <unk>

    def encode_word(self, word):
        """BPE pieces of one word (with the leading word mark), as ids; None when a character is unknown."""
        syms = ["▁"] + list(word)
        while len(syms) > 1:
            best, at = None, -1
            for k in range(len(syms) - 1):
                m = syms[k] + syms[k + 1]
                r = self.rank.get(m)
                if r is not None and (best is None or r < best):
                    best, at = r, k
            if at < 0:
                break
            syms[at : at + 2] = [syms[at] + syms[at + 1]]
        ids = []
        for s in syms:
            if s not in self.id:
                return None
            ids.append(self.id[s])
        return ids

    def encode(self, text):
        out = []
        for w in text.split():
            ids = self.encode_word(w)
            if ids is None:
                return None
            out.extend(ids)
        return out

    def text(self, ids):
        return "".join(self.pieces[i] for i in ids).replace("▁", " ").strip()


# ----------------------------------------------------------------------------- language model
class NgramLM:
    """Interpolated absolute-discount n-gram over case-folded token ids, with an end mark.

    `counts[k]` maps a context tuple of length k to {next: count} (next may be EOS). Two of these
    (domain and generic) are mixed in `vector`.
    """

    EOS = BLANK  # ids 0..1023 are tokens; EOS reuses the blank slot, which the LM never scores

    def __init__(self, orders, counts, discount=0.75):
        self.order = orders
        self.counts = counts  # list over k=0..order-1 of dict ctx -> (ids array, counts array, total, types)
        self.discount = discount
        self._cache = OrderedDict()

    def _dist(self, ctx):
        p = np.full(BLANK + 1, 1.0 / (BLANK + 1), dtype=np.float64)
        for k in range(len(ctx) + 1):
            c = ctx[len(ctx) - k :] if k else ()
            row = self.counts[k].get(c)
            if row is None:
                continue
            ids, cnt, total, types = row
            q = np.zeros_like(p)
            q[ids] = np.maximum(cnt - self.discount, 0.0) / total
            p = q + (self.discount * types / total) * p
        return p

    def vector(self, ctx):
        """log P(token | ctx) over ids 0..1024 (1024 is the end mark)."""
        key = tuple(ctx[-(self.order - 1) :]) if self.order > 1 else ()
        v = self._cache.get(key)
        if v is None:
            v = np.log(np.maximum(self._dist(key), 1e-12)).astype(np.float32)
            self._cache[key] = v
            if len(self._cache) > 4096:
                self._cache.popitem(last=False)
        else:
            self._cache.move_to_end(key)
        return v

    @staticmethod
    def build(sentences, order):
        """sentences: iterable of (weight, folded id list)."""
        raw = [{} for _ in range(order)]
        for w, ids in sentences:
            seq = list(ids) + [NgramLM.EOS]
            for i, t in enumerate(seq):
                for k in range(order):
                    if i - k < 0:
                        break
                    ctx = tuple(seq[i - k : i])
                    d = raw[k].setdefault(ctx, {})
                    d[t] = d.get(t, 0.0) + w
        counts = []
        for k in range(order):
            tab = {}
            for ctx, d in raw[k].items():
                if k >= 2 and len(d) == 1 and next(iter(d.values())) < 2:
                    continue  # drop singleton high-order grams (size)
                ids = np.fromiter(d.keys(), dtype=np.int64, count=len(d))
                cnt = np.fromiter(d.values(), dtype=np.float64, count=len(d))
                tab[ctx] = (ids, cnt, float(cnt.sum()), float(len(d)))
            counts.append(tab)
        return NgramLM(order, counts)


class MixLM:
    """lambda-free mixture of a domain LM and a generic LM; log of alpha*dom + (1-alpha)*gen."""

    def __init__(self, domain, generic, alpha, vocab):
        self.domain, self.generic, self.alpha, self.vocab = (
            domain,
            generic,
            alpha,
            vocab,
        )
        self.fold = vocab.fold
        self.neutral = vocab.neutral
        self.order = max(domain.order, generic.order)
        self._cache = {}

    def vector(self, ctx):
        """log P over folded ids 0..1024."""
        key = tuple(ctx[-(self.order - 1) :])
        v = self._cache.get(key)
        if v is None:
            d = np.exp(self.domain.vector(key))
            g = np.exp(self.generic.vector(key))
            v = np.log(self.alpha * d + (1 - self.alpha) * g).astype(np.float32)
            if len(self._cache) > 8192:
                self._cache.clear()
            self._cache[key] = v
        return v

    def token_scores(self, ctx, norm=False):
        """Per model-token log P (0 for neutral pieces), shape (1024,).

        norm=True subtracts the best token's score, so the LM only ranks tokens against each other
        and no emission pays for the whole of the LM's uncertainty (which otherwise turns into deletions).
        """
        v = self.vector(ctx)
        s = v[self.fold]
        if norm:
            s = s - s[~self.neutral].max()
        s = np.where(self.neutral, 0.0, s)
        return s

    def eos(self, ctx):
        return float(self.vector(ctx)[NgramLM.EOS])

    def advance(self, ctx, tok):
        if self.neutral[tok]:
            return ctx
        return (ctx + (int(self.fold[tok]),))[-(self.order - 1) :]


# ----------------------------------------------------------------------------- context bias
class BiasGraph:
    """Aho-Corasick tree over the BPE ids of a word list; a matched token earns its word's boost.

    Same idea as sherpa's hotwords: a partial match holds credit that is refunded when it breaks,
    a completed word keeps it. `words` is {text: boost_per_token}.
    """

    def __init__(self, vocab, words):
        self.vocab = vocab
        self.children = [{}]
        self.depth = [0]
        self.credit = [0.0]
        self.terminal = [False]
        self.fail = [0]
        for w, boost in words.items():
            ids = vocab.encode(w.strip())
            if not ids:
                continue
            node = 0
            for t in ids:
                nxt = self.children[node].get(t)
                if nxt is None:
                    nxt = len(self.children)
                    self.children.append({})
                    self.depth.append(self.depth[node] + 1)
                    self.credit.append(self.credit[node] + boost)
                    self.terminal.append(False)
                    self.fail.append(0)
                    self.children[node][t] = nxt
                node = nxt
            self.terminal[node] = True
        order = sorted(range(len(self.children)), key=lambda n: self.depth[n])
        for n in order:
            for t, c in self.children[n].items():
                f = self.fail[n]
                while f and t not in self.children[f]:
                    f = self.fail[f]
                self.fail[c] = self.children[f].get(t, 0) if n else 0
                if self.fail[c] == c:
                    self.fail[c] = 0
        self.root_tokens = list(self.children[0].keys())
        self._next = {}

    def step(self, state, tok):
        """(new state, score delta) after emitting `tok`."""
        key = (state, tok)
        r = self._next.get(key)
        if r is not None:
            return r
        s = state
        while s and tok not in self.children[s]:
            s = self.fail[s]
        nxt = self.children[s].get(tok, 0)
        delta = self.credit[nxt] - self.credit[state]
        if self.terminal[nxt]:
            nxt_state = 0  # completed word: credit stays, matching restarts
        else:
            nxt_state = nxt
        r = (nxt_state, delta)
        self._next[key] = r
        return r

    def candidates(self, state):
        c = set(self.root_tokens)
        c.update(self.children[state].keys())
        return c


WORD_RE = re.compile(r"^(?P<word>.*?)\s*:\s*(?P<boost>-?\d+(?:\.\d+)?)$")


def parse_words(spec, default):
    """'iris:4,lamp:1.5,party' or lines 'word :score' -> {word: boost}."""
    out = {}
    for item in re.split(r"[,\n]", spec):
        item = item.strip()
        if not item:
            continue
        m = WORD_RE.match(item)
        if m:
            out[m.group("word")] = float(m.group("boost"))
        else:
            out[item] = default
    return out


# ----------------------------------------------------------------------------- recogniser
class Hyp:
    __slots__ = ("am", "bias", "lmctx", "score", "tokp", "toks")

    def __init__(self, toks, score, am, lmctx, bias, tokp):
        self.toks, self.score, self.am, self.lmctx, self.bias, self.tokp = (
            toks,
            score,
            am,
            lmctx,
            bias,
            tokp,
        )


@dataclass
class Search:
    """Settings of one search; every field is a switch."""

    beam: int = 4
    max_sym: int = 3  # tokens one frame may emit
    lm: object = None  # MixLM, used when lm_weight is not 0
    lm_weight: float = 0.0
    lm_norm: bool = False  # LM only ranks tokens against each other
    tok_bonus: float = 0.0
    eos_weight: float = 0.0  # weight of the LM's end-of-sentence score
    bias: object = None  # BiasGraph
    nbest: int = 1
    prune: float = 8.0  # without a bias tree, drop tokens this far below blank
    blank_skip: float = 1.0  # skip expansion when P(blank) is above this
    margin: float = 1e9  # drop in-frame expansions this far below the best blank path

    @property
    def skip_log(self):
        return math.log(self.blank_skip) if self.blank_skip < 1.0 else 1.0


class Recogniser:
    def __init__(self, model_dir, bpe_vocab=None, threads=4, spin=True):
        import onnxruntime as ort

        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        if not spin:
            so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        mk = lambda n: ort.InferenceSession(
            f"{model_dir}/{n}.int8.onnx", so, providers=["CPUExecutionProvider"]
        )
        self.enc, self.dec, self.join = mk("encoder"), mk("decoder"), mk("joiner")
        self.vocab = Vocab(f"{model_dir}/tokens.txt", bpe_vocab)
        self.feat = Features()
        self._dec_cache = {}

    # -- network pieces
    def encode(self, pcm):
        f = self.feat(pcm)  # (T, 128)
        out = self.enc.run(
            None,
            {
                "audio_signal": f.T[None].copy(),
                "length": np.array([len(f)], dtype=np.int64),
            },
        )
        enc = out[0][0]  # (1024, T')
        n = int(out[1][0])
        return np.ascontiguousarray(enc[:, :n].T)  # (T', 1024)

    def _dec_batch(self, seqs):
        """Prediction-network output for token sequences (cached by the whole sequence)."""
        # the exported decoder takes a batch of 1 for its second state, so one call per new sequence
        for s in seqs:
            if s in self._dec_cache:
                continue
            _, h, c = self._dec_cache[s[:-1]]
            o = self.dec.run(
                None,
                {
                    "targets": np.array([[s[-1]]], dtype=np.int32),
                    "target_length": np.ones(1, dtype=np.int32),
                    "states.1": h[:, None, :],
                    "onnx::Slice_3": c[:, None, :],
                },
            )
            self._dec_cache[s] = (
                o[0][0, :, 0].copy(),
                o[2][:, 0].copy(),
                o[3][:, 0].copy(),
            )
        return [self._dec_cache[s] for s in seqs]

    def _dec_batch_one(self, s):
        # parents are always cached by construction; this is the fallback for the empty prefix
        targets = np.array([[s[-1] if s else BLANK]], dtype=np.int32)
        z = np.zeros((2, 1, 640), dtype=np.float32)
        o = self.dec.run(
            None,
            {
                "targets": targets,
                "target_length": np.ones(1, dtype=np.int32),
                "states.1": z,
                "onnx::Slice_3": z,
            },
        )
        return (o[0][0, :, 0].copy(), o[2][:, 0].copy(), o[3][:, 0].copy())

    def _joint(self, enc_t, decs):
        d = np.stack([x[0] for x in decs], axis=1)[None]  # (1, 640, K)
        o = self.join.run(
            None,
            {
                "encoder_outputs": enc_t.reshape(1, 1024, 1),
                "decoder_outputs": d.astype(np.float32),
            },
        )[0]
        lg = o.reshape(len(decs), BLANK + 1).astype(np.float64)
        lg -= lg.max(axis=1, keepdims=True)
        return lg - np.log(np.exp(lg).sum(axis=1, keepdims=True))

    # -- search
    def decode(self, pcm, cfg=None, enc=None):
        """Beam search. Returns (list of (text, score, tokens) best first, confidence, mean token prob).

        `enc` is a cached `encode` result (then `pcm` may be None); `cfg` is a `Search`.
        """
        cfg = cfg or Search()
        if enc is None:
            enc = self.encode(pcm)
        self._dec_cache = {(): self._dec_batch_one(())}
        beams = {(): Hyp((), 0.0, 0.0, (), 0, ())}
        for t in range(len(enc)):
            nxt = {}  # next-frame hypotheses (blank emitted)
            cur = list(beams.values())
            for rnd in range(cfg.max_sym + 1):
                if not cur:
                    break
                cur = self._round(enc[t], cur, cfg, nxt, expand=rnd < cfg.max_sym)
            beams = dict(sorted(nxt.items(), key=lambda kv: -kv[1].score)[: cfg.beam])
        return self._result(list(beams.values()), cfg)

    def _round(self, e, cur, cfg, nxt, expand):
        """One pass over the frame's hypotheses: blank moves each to `nxt`, tokens stay in the frame."""
        lp = self._joint(e, self._dec_batch([h.toks for h in cur]))
        grown = {}
        for i, h in enumerate(cur):
            lpi = lp[i]
            moved = Hyp(
                h.toks, h.score + lpi[BLANK], h.am + lpi[BLANK], h.lmctx, h.bias, h.tokp
            )
            self._merge(nxt, moved)
            if expand:
                self._expand(h, lpi, cfg, grown)
        floor = max((x.score for x in nxt.values()), default=-1e30) - cfg.margin
        best = sorted(grown.values(), key=lambda x: -x.score)[: cfg.beam]
        return [x for x in best if x.score > floor]

    def _expand(self, h, lpi, cfg, grown):
        """Token extensions of `h`: the best by acoustic (+ LM) score and the bias tree's entry points."""
        sure = (
            lpi[BLANK] > cfg.skip_log
        )  # blank near certain: only the bias tree may still pull a token
        if sure and cfg.bias is None:
            return
        lm = cfg.lm if cfg.lm_weight else None
        sc = lpi[:BLANK].copy()
        lmv = None
        if lm is not None:
            lmv = lm.token_scores(h.lmctx, cfg.lm_norm)
            sc = sc + cfg.lm_weight * lmv + cfg.tok_bonus * (~lm.neutral)
        cand = (
            set() if sure else set(np.argpartition(-sc, cfg.beam)[: cfg.beam].tolist())
        )
        if cfg.bias is not None:
            cand |= cfg.bias.candidates(h.bias)
        for tok in cand:
            if lpi[tok] < lpi[BLANK] - cfg.prune and cfg.bias is None:
                continue
            self._merge(grown, self._extend(h, tok, lpi, lmv, cfg))

    @staticmethod
    def _extend(h, tok, lpi, lmv, cfg):
        s = h.score + lpi[tok]
        lm = cfg.lm if cfg.lm_weight else None
        if lmv is not None:
            s += cfg.lm_weight * lmv[tok] + (
                cfg.tok_bonus if not lm.neutral[tok] else 0.0
            )
        bstate = h.bias
        if cfg.bias is not None:
            bstate, bonus = cfg.bias.step(h.bias, tok)
            s += bonus
        ctx = lm.advance(h.lmctx, tok) if lm is not None else ()
        return Hyp(
            h.toks + (tok,),
            s,
            h.am + lpi[tok],
            ctx,
            bstate,
            h.tokp + (float(lpi[tok]),),
        )

    def _result(self, finals, cfg):
        if cfg.lm is not None and cfg.lm_weight:
            for h in finals:
                h.score += cfg.eos_weight * cfg.lm_weight * cfg.lm.eos(h.lmctx)
        finals.sort(key=lambda h: -h.score)
        tot = np.logaddexp.reduce([h.score for h in finals]) if finals else 0.0
        res = [
            (self.vocab.text(h.toks), float(h.score), h.toks)
            for h in finals[: max(1, cfg.nbest)]
        ]
        conf = float(math.exp(finals[0].score - tot)) if finals else 0.0
        mean_p = (
            float(np.mean(np.exp(finals[0].tokp))) if finals and finals[0].toks else 0.0
        )
        return res, conf, mean_p

    @staticmethod
    def _merge(d, h):
        old = d.get(h.toks)
        if old is None:
            d[h.toks] = h
        else:
            keep = old if old.score >= h.score else h
            keep.score = float(np.logaddexp(old.score, h.score))
            d[h.toks] = keep
