"""The classifier heads that sit on openWakeWord's frozen embeddings. Needs torch.

A head reads a window of `WIN` embeddings (1.96 s) and says how likely the window ends with the
owner calling the name. A clip's score is the best window score (`clip_scores`), so a call
anywhere in a clip counts and the training needs no word timing (multiple-instance learning).

Variants:
  generic   embeddings only
  speaker   embeddings plus the voiceprint score of the clip (the owner-conditioned head)
"""

from __future__ import annotations

import torch
from torch import nn

WIN = 16
EMB = 96


class Head(nn.Module):
    """A small temporal convolution over the window, then a two-layer classifier.

    About 30 thousand weights: one `forward` is a few hundred thousand multiply-adds, far below
    the cost of the embedding model it sits on."""

    def __init__(self, speaker: bool = False, hidden: int = 64, dropout: float = 0.2):
        super().__init__()
        self.speaker = speaker
        self.norm = nn.LayerNorm(EMB)
        self.conv = nn.Sequential(
            nn.Conv1d(EMB, hidden, kernel_size=5, padding=2),
            nn.ReLU(),
            nn.Conv1d(hidden, hidden, kernel_size=5, padding=2, stride=2),
            nn.ReLU(),
        )
        feat = hidden * ((WIN + 1) // 2) + (2 if speaker else 0)
        self.fc = nn.Sequential(
            nn.Dropout(dropout),
            nn.Linear(feat, hidden),
            nn.ReLU(),
            nn.Linear(hidden, 1),
        )

    def forward(self, x: torch.Tensor, vp: torch.Tensor | None = None) -> torch.Tensor:
        """x: (batch, WIN, 96); vp: (batch,) voiceprint score, speaker head only. Logits (batch,)."""
        h = self.conv(self.norm(x).transpose(1, 2)).flatten(1)
        if self.speaker:
            if vp is None:
                raise ValueError("the speaker head needs vp")
            v = vp.clamp(-1, 1).unsqueeze(1)
            h = torch.cat([h, v, v * v], dim=1)
        return self.fc(h).squeeze(1)


def windows(emb: torch.Tensor) -> torch.Tensor:
    """(n, 96) embeddings to (n - WIN + 1, WIN, 96) windows; empty when the clip is too short."""
    if emb.shape[0] < WIN:
        return emb.new_zeros((0, WIN, EMB))
    return emb.unfold(0, WIN, 1).permute(0, 2, 1)


@torch.no_grad()
def clip_scores(head: Head, emb: torch.Tensor, vp: float | None) -> torch.Tensor:
    """Probability of every window of one clip, (n_windows,)."""
    w = windows(emb)
    if w.shape[0] == 0:
        return emb.new_zeros(0)
    v = None
    if head.speaker:
        v = torch.full(
            (w.shape[0],), 0.0 if vp is None else float(vp), device=emb.device
        )
    return torch.sigmoid(head(w, v))
