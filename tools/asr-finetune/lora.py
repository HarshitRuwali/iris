"""Low-rank adapters for the recogniser's encoder (used by ft.py train-lora and eval-lora).

Every attention and feed-forward projection of the top `layers` encoder layers gets a pair of
small matrices A (r x in) and B (out x r); the layer computes W x + (alpha / r) B A x. B starts at
zero, so training starts from the base model exactly, and the change it can learn is limited to
rank r per projection: far less than unfreezing the layers (the earlier runs) can move. The
weights W stay frozen. A saved adapter is just the A and B matrices; `delta` turns it into the
weight change of each projection, which ft.py applies to the base model (eval) or exports to
sherpa-onnx (export) in the same format as a full fine-tune's change.
"""

import math

TARGETS = ("linear_q", "linear_k", "linear_v", "linear_out", "linear1", "linear2")


def _modules():
    import torch
    import torch.nn.functional as F

    class LoRALinear(torch.nn.Module):
        def __init__(self, base, r, alpha, dropout):
            super().__init__()
            self.base = base
            self.scale = alpha / r
            self.A = torch.nn.Parameter(torch.empty(r, base.in_features))
            self.B = torch.nn.Parameter(torch.zeros(base.out_features, r))
            torch.nn.init.kaiming_uniform_(self.A, a=math.sqrt(5))
            self.drop = torch.nn.Dropout(dropout)
            self.on = True

        def forward(self, x):
            if not self.on:
                return self.base(x)
            return (
                self.base(x)
                + F.linear(
                    F.linear(self.drop(x), self.A.to(x.dtype)), self.B.to(x.dtype)
                )
                * self.scale
            )

    return LoRALinear


def wrap(encoder, layers, r=8, alpha=16.0, dropout=0.05):
    """Put adapters on the top `layers` layers of `encoder` (all of them when `layers` covers
    them); returns the dotted names (from the encoder) of the wrapped projections."""
    cls = _modules()
    names = []
    all_layers = list(encoder.layers)
    first = max(0, len(all_layers) - layers)
    for i in range(first, len(all_layers)):
        for path, mod in list(all_layers[i].named_modules()):
            leaf = path.rsplit(".", 1)[-1]
            if leaf not in TARGETS or not hasattr(mod, "in_features"):
                continue
            parent = all_layers[i]
            for part in path.split(".")[:-1]:
                parent = getattr(parent, part)
            setattr(parent, leaf, cls(mod, r, alpha, dropout))
            names.append(f"layers.{i}.{path}")
    return names


def state(encoder):
    """The adapter matrices of a wrapped encoder: {"<name>.A": tensor, "<name>.B": tensor}."""
    out = {}
    for n, mod in encoder.named_modules():
        if hasattr(mod, "A") and hasattr(mod, "B") and hasattr(mod, "base"):
            out[f"{n}.A"] = mod.A.detach().float().cpu()
            out[f"{n}.B"] = mod.B.detach().float().cpu()
    return out


def delta(st, alpha=16.0):
    """{"encoder.<name>.weight": change} (float32) for a saved adapter state. r is read from the
    matrices."""
    out = {}
    for k, a in st.items():
        if not k.endswith(".A"):
            continue
        name = k[:-2]
        b = st[f"{name}.B"]
        out[f"encoder.{name}.weight"] = (b @ a) * (alpha / a.shape[0])
    return out


def enable(encoder, on):
    """Switch every adapter on or off (off: the encoder is the base model)."""
    for mod in encoder.modules():
        if hasattr(mod, "A") and hasattr(mod, "base"):
            mod.on = on
