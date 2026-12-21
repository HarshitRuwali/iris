"""Pure parts of the personal wake-word work: label rules, the group split and the metrics.

Standard library only, so the unit tests run anywhere (`test_wakelib.py`). Nothing here reads
audio or the private data directory; `dataset.py` feeds these functions with the facts it finds.
"""

from __future__ import annotations

import datetime
import math
import re
from dataclasses import dataclass

# --- the clock -------------------------------------------------------------------------------

#: The owner's local time zone offset, used only to cut days and blocks; it is a parameter of
#: `day_of` and `block_of` so a different site passes its own.
DEFAULT_UTC_OFFSET_H = 5.5

#: A voiceprint score at or above this is "his voice" (`IRIS_VOICEPRINT_MIN`, the live gate's bar).
VP_BAR = 0.12

#: His own wakes in a busy room score down to about this (the room log of the film evening);
#: a name wake below it is left out of the labels.
VP_NAME_FLOOR = -0.25

#: A wake clip longer than this is a sentence of somebody's talk, not a call.
NAME_WAKE_MAX_S = 9.0

#: Shortest clip a probable TV name counts for (film dialogue, not a lone word).
TV_MIN_S = 4.0

#: Longest a missed call can be: his try is a short utterance (the live listener keeps empty
#: captures only, but a misheard try is a short clip with words in it).
MISS_MAX_S = 4.5

#: How far before one of his wakes a clip can end and still be a try he repeated (the listener's
#: `MISS_WINDOW_S` is 10 s; a mishearing is a full transcript, so a little more room is allowed).
PRE_WAKE_S = 12.0

# Words the recogniser writes for a slowly or sloppily said "Iris" that a second recogniser also
# gives; used to read a teacher transcript, never to wake anything.
_IRISH = re.compile(r"\b(iris|iris's|irises|eyeris|ires)\b", re.IGNORECASE)
_SOUNDALIKE = re.compile(
    r"\b(iris|irish|eris|iras|irus|irs|iri|airis|ayris|eyris|ires)\b", re.IGNORECASE
)


def _tz(offset_h: float) -> datetime.timezone:
    return datetime.timezone(datetime.timedelta(hours=offset_h))


def day_of(ms: int, offset_h: float = DEFAULT_UTC_OFFSET_H) -> str:
    """The local calendar day (`YYYY-MM-DD`) of a unix time in milliseconds."""
    return datetime.datetime.fromtimestamp(ms / 1000, _tz(offset_h)).strftime(
        "%Y-%m-%d"
    )


def block_of(ms: int, hours: int = 3, offset_h: float = DEFAULT_UTC_OFFSET_H) -> str:
    """`<day>T<hh>` where hh is the start hour of the `hours`-long block holding `ms`."""
    t = datetime.datetime.fromtimestamp(ms / 1000, _tz(offset_h))
    return f"{t:%Y-%m-%d}T{(t.hour // hours) * hours:02d}"


# --- transcripts -----------------------------------------------------------------------------


def says_name(text: str) -> bool:
    """True when the transcript has the word "Iris" (also "Iris's"), anywhere."""
    return bool(_IRISH.search(text or ""))


def says_soundalike(text: str) -> bool:
    """True for "Iris" or one of the sound-alikes a teacher recogniser writes for it (never
    "Irish coffee": that is a word of its own, so `irish` is a sound-alike only when it stands
    alone, as the whole short transcript)."""
    t = (text or "").strip().lower()
    words = re.findall(r"[a-z']+", t)
    if not words:
        return False
    if _IRISH.search(t):
        return True
    return len(words) <= 2 and bool(_SOUNDALIKE.search(t))


# --- labels ----------------------------------------------------------------------------------

#: Label values. `pos` is his call of the name. `neg_his` is his voice saying anything else.
#: `neg_other` is other voices, TV, music or room. `tv_name` is another voice saying the name:
#: a negative for the speaker-conditioned head and left out of the generic head's training.
#: `skip` is audio whose label cannot be settled (never trained on, never counted as an error).
POS, NEG_HIS, NEG_OTHER, TV_NAME, SKIP = (
    "pos",
    "neg_his",
    "neg_other",
    "tv_name",
    "skip",
)

LABELS = (POS, NEG_HIS, NEG_OTHER, TV_NAME, SKIP)


@dataclass(frozen=True)
class Facts:
    """What is known about one clip when its label is decided."""

    source: str  # voice-samples-wake, voice-samples-command, wake-misses, wake-sessions, room, ...
    text: str = ""  # the live listener's transcript ("" when none)
    teacher: str = ""  # the teacher recogniser's transcript ("" when none)
    route: str = ""  # room clips: wake, bare, follow, heard, ignored
    name_at: str = ""  # alone, first, last, mid or ""
    vp: float | None = None  # voiceprint score of the clip, None when not scorable
    audio_s: float = 0.0
    speaking: bool = False  # Iris's own voice
    guided: str = ""  # guided session label: positive or negative
    near_wake: bool = False  # ended within PRE_WAKE_S before one of his wakes
    his_context: bool = False  # the clip is known to be his voice by where it came from


def label(f: Facts) -> tuple[str, str]:
    """(label, reason) for a clip. The reason names the rule, so every label can be audited.

    The rules, in order:

    1. Iris's own voice is never trained or counted (`skip`).
    2. A guided session clip carries its label (`positive`/`negative` in `labels.csv`).
    3. A clip from a source known to be his voice and said without the name (the free take, the
       corpus) is `neg_his`, unless a recogniser heard the name in it.
    4. A clip the listener woke on by the name (`route` wake or bare, or a voice-samples wake
       with the name in its transcript) is `pos` when its voiceprint score is at least
       `VP_NAME_FLOOR`: in a busy room his own wakes score down to about -0.2, and a TV
       false wake is rare next to them. Below the floor, or a long clip the voiceprint does not
       vouch for, it is `skip`: the clip may be a TV or a guest, and nothing settles it.
    5. A weak wake (the listener woke on a sound-alike, no name in its transcript) is `pos` when
       the teacher recogniser heard the name or a sound-alike and the voiceprint is at least
       `VP_NAME_FLOOR`, or when his voice (`vp >= VP_BAR`) said four words or fewer; otherwise `skip`.
    6. A missed try (a short clip within `PRE_WAKE_S` before one of his wakes, or in
       `wake-misses`) is `pos` only with two independent signs, the timing and either a teacher
       that heard a sound-alike (with `vp >= VP_NAME_FLOOR`) or a voiceprint `>= 2 * VP_BAR`;
       with one sign it is `skip` (it may be a real call, so it never counts as a negative).
    7. Everything else is a negative: `neg_his` when `vp >= VP_BAR`, else `neg_other`. A clip
       in which a recogniser heard the name that is not settled above is `tv_name` when it is
       dialogue-length and `vp < 0` (a probable TV), else `skip`.
    """
    if f.speaking:
        return SKIP, "iris-own-voice"
    if f.guided:
        return (
            (POS, "guided-positive")
            if f.guided == "positive"
            else (NEG_HIS, "guided-negative")
        )
    heard_name = says_name(f.text) or says_name(f.teacher)
    if f.his_context and not heard_name:
        return NEG_HIS, "his-voice-source"
    woke = f.route in ("wake", "bare") or f.source == "voice-samples-wake"
    if woke and says_name(f.text):
        return _name_wake(f)
    if woke:  # a weak wake: a sound-alike woke her
        return _weak_wake(f)
    if f.near_wake or f.source == "wake-misses":
        return _missed_try(f)
    return _plain_clip(f, heard_name)


def _his(f: Facts) -> bool:
    return f.vp is not None and f.vp >= VP_BAR


def _plausible(f: Facts) -> bool:
    return f.vp is None or f.vp >= VP_NAME_FLOOR


def _name_wake(f: Facts) -> tuple[str, str]:
    """Rule 4: the listener woke on the name."""
    if f.name_at == "mid":
        return SKIP, "name-mid-sentence"
    if _his(f):
        return POS, "name-wake-his-voice"
    if f.vp is None:
        if f.audio_s <= MISS_MAX_S:
            return POS, "name-wake-short-no-score"
        return SKIP, "name-wake-unscored-long"
    if _plausible(f) and f.audio_s <= NAME_WAKE_MAX_S:
        return POS, "name-wake-low-score"
    return SKIP, "name-wake-doubtful-voice"


def _weak_wake(f: Facts) -> tuple[str, str]:
    """Rule 5: a sound-alike woke her."""
    if says_soundalike(f.teacher) and _plausible(f):
        return POS, "weak-wake-teacher"
    if _his(f) and len(f.text.split()) <= 4:
        return POS, "weak-wake-his-voice-short"
    return SKIP, "weak-wake-unsettled"


def _missed_try(f: Facts) -> tuple[str, str]:
    """Rule 6: a clip near one of his wakes, or kept by the listener as a missed capture."""
    if not 0.3 <= f.audio_s <= MISS_MAX_S:
        return SKIP, "near-wake-not-short"
    if says_soundalike(f.teacher) and _plausible(f) and f.vp is not None:
        return POS, "missed-try-teacher-and-timing"
    if f.vp is not None and f.vp >= 2 * VP_BAR:
        return POS, "missed-try-voiceprint-and-timing"
    return SKIP, "missed-try-one-sign"


def _plain_clip(f: Facts, heard_name: bool) -> tuple[str, str]:
    """Rule 7: everything else."""
    if heard_name:
        if f.vp is not None and f.vp < 0 and f.audio_s >= TV_MIN_S:
            return TV_NAME, "name-heard-dialogue-other-voice"
        return SKIP, "name-heard-unsettled"
    return (
        (NEG_HIS, "his-voice-no-name")
        if _his(f)
        else (NEG_OTHER, "other-voice-no-name")
    )


# --- the split -------------------------------------------------------------------------------


def assign_folds(weights: dict[str, float], k: int) -> dict[str, int]:
    """Deterministic fold per group: the heaviest group goes first into the lightest fold, so
    every fold gets about the same weight and no group is ever split. `weights` maps a group key
    to its weight (for example 10 per positive plus the negative minutes)."""
    if k < 2:
        raise ValueError("need at least 2 folds")
    load = [0.0] * k
    out: dict[str, int] = {}
    for key in sorted(weights, key=lambda g: (-weights[g], g)):
        i = min(range(k), key=lambda j: (load[j], j))
        out[key] = i
        load[i] += weights[key]
    return out


def split_leaks(groups_by_fold: dict[int, set[str]]) -> set[str]:
    """Groups that appear in more than one fold (an empty set means the split is clean)."""
    seen: dict[str, int] = {}
    bad: set[str] = set()
    for fold, groups in groups_by_fold.items():
        for g in groups:
            if g in seen and seen[g] != fold:
                bad.add(g)
            seen[g] = fold
    return bad


# --- metrics ---------------------------------------------------------------------------------


def recall(scores: list[float], threshold: float) -> float:
    """Share of positive clips whose best score reaches the threshold (nan when there are none)."""
    if not scores:
        return math.nan
    return sum(s >= threshold for s in scores) / len(scores)


def false_accepts(
    scores: list[float],
    threshold: float,
    gap_s: float = 0.0,
    times: list[float] | None = None,
) -> int:
    """Count of negative clips whose best score reaches the threshold. With `times` (start seconds of
    each clip) and `gap_s`, hits closer together than `gap_s` count once, as a listener that
    ignores a second call during a refractory period would."""
    hits = sorted(
        (times[i] if times else float(i), s)
        for i, s in enumerate(scores)
        if s >= threshold
    )
    if gap_s <= 0:
        return len(hits)
    n, last = 0, -math.inf
    for t, _ in hits:
        if t - last >= gap_s:
            n += 1
            last = t
    return n


def per_hour(count: float, hours: float) -> float:
    """A count per hour of audio (nan for no audio)."""
    return count / hours if hours > 0 else math.nan


def threshold_for_rate(
    neg_scores: list[float], hours: float, max_per_hour: float
) -> float:
    """The lowest threshold at which negatives (clip best scores) give at most `max_per_hour`
    false accepts per hour. Returns a value above the best negative score when even one false
    accept is too many; thresholds are the observed scores, so the answer is exact."""
    allowed = math.floor(max_per_hour * hours + 1e-9)
    ranked = sorted(neg_scores, reverse=True)
    if allowed >= len(ranked):
        return 0.0
    if allowed <= 0:
        return (ranked[0] + 1e-6) if ranked else 1.0
    # the (allowed+1)-th best score must stay below the threshold: threshold just above it
    return ranked[allowed] + 1e-6


def rate_confidence(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson interval for k hits of n (recall). (nan, nan) for n = 0."""
    if n <= 0:
        return math.nan, math.nan
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)
