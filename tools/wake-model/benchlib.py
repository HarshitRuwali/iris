"""The benchmark's pure parts: which clip belongs to which subset, and the table.

Standard library only (tested in `test_wakelib.py`). `bench.py` supplies the scored clips and the
measured facts (noise floor, clip times) and prints what these functions return.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import wakelib as wl

#: The room log's busy rule (the voiceprint gate's `IRIS_VOICEPRINT_BUSY`): a call with at least this
#: many other utterances with words in the 15 s before it was said in a busy room. Only clips of the
#: room log have the count; the relay's wake samples carry none, so they form a set of their own.
BUSY_COUNT = 3

#: The film evening of the room log, local time: the TV was on and dominated by dialogue.
FILM_START_H = 19.0
FILM_END_H = 24.5


@dataclass
class Clip:
    """One scored clip with everything the table needs."""

    id: str
    label: str
    source: str
    reason: str
    score: float  # the head's best window probability (0 for a rule-only row)
    vp: float | None
    audio_s: float
    rule_woke: bool  # the current rule woke on it, as logged
    busy_n: int | None = None  # room log only: utterances with words in the 15 s before
    local_hour: float = math.nan  # local clock hour of day, room clips only
    text_has_name: bool = False
    fold: int = 0
    tags: set[str] = field(default_factory=set)


def rule_woke(source: str, route: str) -> bool:
    """Whether the live rule woke on this clip, as logged: a relay wake sample, or a room clip
    routed `wake` or `bare`. Other sources never reach the rule's wake log."""
    if source == "voice-samples-wake":
        return True
    if source == "room":
        return route in ("wake", "bare")
    return False


def in_film_window(local_hour: float) -> bool:
    """Local clock hour of the clip (hours past local midnight, so 0.5 means 00:30 the next day
    when `local_hour` is already shifted by the caller; here 19.0 to 24.5)."""
    return FILM_START_H <= local_hour <= FILM_END_H


def positive_subsets(c: Clip) -> list[str]:
    """Names of the positive subsets a clip is in."""
    out = ["all", f"reason:{c.reason}"]
    if c.busy_n is None:
        out.append("desk_samples")
    else:
        out.append("busy" if c.busy_n >= BUSY_COUNT else "quiet")
    out.append("caught" if c.rule_woke else "not_woken")
    if not c.text_has_name:
        out.append("misheard")  # the listener's transcript did not hold the name
    if (
        c.source == "room"
        and not math.isnan(c.local_hour)
        and in_film_window(c.local_hour)
    ):
        out.append("film")
    return out


def negative_subsets(c: Clip) -> list[str]:
    out = []
    if c.source == "room":
        out.append("room_all")
        if not math.isnan(c.local_hour) and in_film_window(c.local_hour):
            out.append("room_film")
    else:
        out.append("his_other" if c.label == wl.NEG_HIS else "other_voices")
    return out


def hours(clips: list[Clip]) -> float:
    return sum(c.audio_s for c in clips) / 3600.0


def fires(c: Clip, detector: str, threshold: float, vp_bar: float = wl.VP_BAR) -> bool:
    """Whether a detector says "wake" on a clip. Detectors:
    `rule` (the logged live rule), `model` (best window >= threshold) and `model+vp` (the model
    and the live voiceprint gate: no score lets it through, as the gate does)."""
    if detector == "rule":
        return c.rule_woke
    if detector == "model":
        return c.score >= threshold
    if detector == "model+vp":
        return c.score >= threshold and (c.vp is None or c.vp >= vp_bar)
    raise ValueError(detector)


def recall_row(clips: list[Clip], detector: str, threshold: float, subset: str) -> dict:
    pos = [c for c in clips if c.label == wl.POS and subset in positive_subsets(c)]
    k = sum(fires(c, detector, threshold) for c in pos)
    lo, hi = wl.rate_confidence(k, len(pos))
    return {
        "n": len(pos),
        "hits": k,
        "recall": k / len(pos) if pos else math.nan,
        "lo": lo,
        "hi": hi,
    }


def fa_row(
    clips: list[Clip],
    detector: str,
    threshold: float,
    subset: str,
    wall_h: float | None = None,
) -> dict:
    neg = [
        c
        for c in clips
        if c.label in (wl.NEG_HIS, wl.NEG_OTHER) and subset in negative_subsets(c)
    ]
    k = sum(fires(c, detector, threshold) for c in neg)
    h = hours(neg)
    return {
        "n": len(neg),
        "hits": k,
        "audio_h": h,
        "per_audio_h": wl.per_hour(k, h),
        "per_wall_h": wl.per_hour(k, wall_h) if wall_h else math.nan,
    }


def tv_name_row(clips: list[Clip], detector: str, threshold: float) -> dict:
    tv = [c for c in clips if c.label == wl.TV_NAME]
    k = sum(fires(c, detector, threshold) for c in tv)
    return {"n": len(tv), "hits": k}


def threshold_at_rate(
    clips: list[Clip], detector: str, subset: str, max_per_hour: float
) -> float:
    """Lowest model threshold whose false accepts on `subset` stay within `max_per_hour` per
    hour of captured audio. For `model+vp` the vp gate is applied first."""
    neg = [
        c
        for c in clips
        if c.label in (wl.NEG_HIS, wl.NEG_OTHER) and subset in negative_subsets(c)
    ]
    scores = [
        c.score if (detector == "model" or c.vp is None or c.vp >= wl.VP_BAR) else 0.0
        for c in neg
    ]
    return wl.threshold_for_rate(scores, hours(neg), max_per_hour)
