"""The trained heads in plain numpy: what `train.py` saved as `<kind>.npz`, run without torch.

The benchmark uses it to cost a head on this machine, and the listener-side proposal in
`docs/voice/wake.md` leans on the fact that the head is this small.
"""

from __future__ import annotations

import numpy as np

WIN = 16
EMB = 96


def _conv1d(
    x: np.ndarray, w: np.ndarray, b: np.ndarray, stride: int, pad: int
) -> np.ndarray:
    """x (C_in, L), w (C_out, C_in, K) to (C_out, L_out), zero padded."""
    k = w.shape[2]
    xp = np.pad(x, ((0, 0), (pad, pad)))
    win = np.lib.stride_tricks.sliding_window_view(xp, k, axis=1)[
        :, ::stride
    ]  # (C_in, L_out, K)
    return np.einsum("ilk,oik->ol", win, w) + b[:, None]


class NumpyHead:
    def __init__(self, path: str):
        z = np.load(path)
        self.speaker = bool(z["speaker"])
        self.p = {k: z[k].astype(np.float32) for k in z.files if k != "speaker"}

    def logit(self, window: np.ndarray, vp: float = 0.0) -> float:
        """One window (16, 96) to the logit the torch head gives."""
        p = self.p
        x = window.astype(np.float32)
        mu = x.mean(axis=-1, keepdims=True)
        var = x.var(axis=-1, keepdims=True)
        x = (x - mu) / np.sqrt(var + 1e-5) * p["norm.weight"] + p["norm.bias"]
        h = np.maximum(_conv1d(x.T, p["conv.0.weight"], p["conv.0.bias"], 1, 2), 0)
        h = np.maximum(_conv1d(h, p["conv.2.weight"], p["conv.2.bias"], 2, 2), 0)
        f = h.reshape(-1)
        if self.speaker:
            v = float(np.clip(vp, -1, 1))
            f = np.concatenate([f, [v, v * v]])
        f = np.maximum(p["fc.1.weight"] @ f + p["fc.1.bias"], 0)
        return float((p["fc.3.weight"] @ f + p["fc.3.bias"])[0])

    def prob(self, window: np.ndarray, vp: float = 0.0) -> float:
        return 1.0 / (1.0 + np.exp(-self.logit(window, vp)))
