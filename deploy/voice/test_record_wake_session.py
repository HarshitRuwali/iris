"""The free-running mode of record-wake-session.py: segmentation of a take and the plans.
Run: python3 -I deploy/voice/test_record_wake_session.py (from the repo root).

Synthetic audio only (sine bursts over uniform noise, built here): no playback, no mic, no
service touched, nothing written outside a temporary directory. Covers the burst finder (count,
gap merge, short blips, a threshold that follows the noise floor), the clip padding, the talk
chunks, the "long" note, both plans and what the two modes write (folders and labels.csv)."""

import csv
import importlib.util
import itertools
import math
import pathlib
import random
import re
import struct
import tempfile

RATE = 16000
HERE = pathlib.Path(__file__).resolve().parent


def load():
    spec = importlib.util.spec_from_file_location(
        "record_wake_session", HERE / "record-wake-session.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load()


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def near(a, b, tol=0.06):
    return abs(a - b) <= tol


def audio(parts, floor_amp, seed=1):
    """16-bit PCM of (seconds, speech amplitude) parts over uniform noise of `floor_amp`
    (0..1 of full scale). Amplitude 0 is the floor alone."""
    rng = random.Random(seed)
    out = []
    t = 0
    for seconds, amp in parts:
        for _ in range(int(seconds * RATE)):
            x = rng.uniform(-floor_amp, floor_amp)
            x += amp * math.sin(2 * math.pi * 220 * t / RATE)
            out.append(int(max(-1.0, min(1.0, x)) * 32767))
            t += 1
    return struct.pack(f"<{len(out)}h", *out)


def bursts_of(pcm):
    levels = m.frame_levels(pcm, RATE)
    return m.find_bursts(levels, m.speech_threshold(levels))


QUIET = 0.001  # a floor of about -65 dBFS
NOISY = 0.01  # about -45 dBFS
LOUD = 0.1  # speech at about -23 dBFS


def test_the_right_number_of_bursts_is_found():
    parts = [
        (0.5, 0),
        (0.6, LOUD),
        (1.0, 0),
        (0.5, LOUD),
        (1.0, 0),
        (0.8, LOUD),
        (0.5, 0),
    ]
    found = bursts_of(audio(parts, QUIET))
    check(len(found) == 3, f"expected 3 bursts, got {found}")
    for (s, e), (want_s, want_e) in zip(
        found, [(0.5, 1.1), (2.1, 2.6), (3.6, 4.4)], strict=True
    ):
        check(
            near(s, want_s) and near(e, want_e),
            f"burst {s}-{e}, wanted {want_s}-{want_e}",
        )
    check(
        bursts_of(audio([(3.0, 0)], QUIET)) == [], "a take of floor alone has no burst"
    )


def test_gaps_under_the_minimum_merge_and_longer_ones_split():
    merged = bursts_of(
        audio([(0.5, 0), (0.5, LOUD), (0.2, 0), (0.5, LOUD), (0.5, 0)], QUIET)
    )
    check(len(merged) == 1, f"a 0.2 s gap must merge: {merged}")
    check(near(merged[0][0], 0.5) and near(merged[0][1], 1.7), f"merged span {merged}")
    split = bursts_of(
        audio([(0.5, 0), (0.5, LOUD), (0.5, 0), (0.5, LOUD), (0.5, 0)], QUIET)
    )
    check(len(split) == 2, f"a 0.5 s gap must split: {split}")


def test_a_short_blip_is_dropped_and_a_short_call_is_kept():
    blip = bursts_of(
        audio([(0.5, 0), (0.1, LOUD), (1.0, 0), (0.5, LOUD), (0.5, 0)], QUIET)
    )
    check(
        len(blip) == 1 and near(blip[0][0], 1.6),
        f"a 0.1 s blip must be dropped: {blip}",
    )
    kept = bursts_of(audio([(0.5, 0), (0.2, LOUD), (1.0, 0)], QUIET))
    check(len(kept) == 1, f"a 0.2 s burst must be kept: {kept}")


def test_the_threshold_follows_the_noise_floor():
    parts = [
        (0.5, 0),
        (0.6, LOUD),
        (1.0, 0),
        (0.5, LOUD),
        (1.0, 0),
        (0.8, LOUD),
        (0.5, 0),
    ]
    quiet, noisy = audio(parts, QUIET), audio(parts, NOISY)
    t_quiet = m.speech_threshold(m.frame_levels(quiet, RATE))
    t_noisy = m.speech_threshold(m.frame_levels(noisy, RATE))
    check(
        t_quiet == m.MIN_THRESHOLD_DB,
        f"a quiet floor is clamped to the minimum: {t_quiet}",
    )
    check(
        t_noisy > t_quiet + 5,
        f"the threshold must rise with the floor: {t_quiet} {t_noisy}",
    )
    a, b = bursts_of(quiet), bursts_of(noisy)
    check(len(a) == len(b) == 3, f"same bursts at both floors: {a} {b}")
    # a faint call (about -40 dBFS) is speech over the quiet floor but noise over the loud one
    faint = [(0.5, 0), (0.6, 0.014), (1.0, 0)]
    check(
        len(bursts_of(audio(faint, QUIET))) == 1,
        "a faint call is found over a quiet floor",
    )
    check(
        bursts_of(audio(faint, NOISY)) == [],
        "a faint call is not found over a noisy floor",
    )


def test_steady_talk_is_found_with_the_quiet_lead_in():
    # 90% speech, 10% pauses: the take's own quantile floor lands on speech and finds nothing;
    # the silence recorded before the take gives the real floor.
    parts = [(0.9, LOUD), (0.1, 0)] * 20
    pcm, quiet = audio(parts, QUIET), audio([(1.5, 0)], QUIET, seed=2)
    levels = m.frame_levels(pcm, RATE)
    check(
        not m.find_bursts(levels, m.speech_threshold(levels)),
        "quantile alone finds nothing",
    )
    clips = m.segment_take(pcm, RATE, talk=True, quiet_pcm=quiet)
    check(
        len(clips) >= 5, f"talk chunks found with the lead-in floor, got {len(clips)}"
    )
    check(
        m.speech_threshold(levels, m.frame_levels(quiet, RATE)) < -40,
        "floor from the quiet",
    )


def test_padding_is_added_and_clipped_at_the_edges():
    pcm = audio([(0.1, 0), (0.5, LOUD), (1.0, 0), (0.5, LOUD), (0.1, 0)], QUIET)
    clips = m.segment_take(pcm, RATE, talk=False)
    total = len(pcm) / 2 / RATE
    check(len(clips) == 2, f"two clips expected: {clips}")
    (s1, e1, _), (s2, e2, _) = clips
    check(s1 == 0.0, f"padding must stop at the take's start: {s1}")
    check(near(e1, 0.6 + m.CLIP_PAD_S), f"padding after the first burst: {e1}")
    check(near(s2, 1.6 - m.CLIP_PAD_S), f"padding before the second burst: {s2}")
    check(
        near(e2, total, 0.001) and e2 <= total,
        f"padding must stop at the take's end: {e2} {total}",
    )


def test_a_long_call_is_noted_and_kept():
    pcm = audio([(0.5, 0), (3.2, LOUD), (1.0, 0), (1.0, LOUD), (0.5, 0)], QUIET)
    clips = m.segment_take(pcm, RATE, talk=False)
    check([c[2] for c in clips] == ["long", ""], f"notes {clips}")


def talk(seed, seconds):
    rng = random.Random(seed)
    parts, total = [(0.3, 0)], 0.3
    while total < seconds:
        word, pause = rng.uniform(0.3, 1.2), rng.uniform(0.4, 0.7)
        parts += [(word, LOUD), (pause, 0)]
        total += word + pause
    return audio(parts, QUIET, seed)


def test_talk_chunks_stay_between_two_and_five_seconds():
    for seed in (1, 2, 3):
        clips = m.segment_take(talk(seed, 40), RATE, talk=True)
        check(len(clips) >= 8, f"40 s of talk gave {len(clips)} chunks")
        for s, e, note in clips[:-1]:
            check(
                2.0 <= e - s <= 5.0,
                f"chunk {s:.2f}-{e:.2f} outside 2 to 5 s (seed {seed})",
            )
            check(note == "", f"a chunk of 2 s or more has no note: {note}")
        check(clips[-1][1] - clips[-1][0] <= 5.0, "the last chunk is over 5 s")


def test_unbroken_speech_is_cut_into_chunks_under_five_seconds():
    # 3 s of floor in 12 keeps the 20th percentile on the floor, which is what the threshold needs
    pcm = audio([(1.5, 0), (9.0, LOUD), (1.5, 0)], QUIET)
    clips = m.segment_take(pcm, RATE, talk=True)
    check(len(clips) >= 3, f"9 s without a pause gave {clips}")
    check(all(e - s <= 5.0 for s, e, _ in clips), f"a chunk is over 5 s: {clips}")
    check(near(clips[0][0], 1.25) and near(clips[-1][1], 10.75), f"coverage {clips}")
    for (_, e, _), (s, _, _) in itertools.pairwise(clips):
        check(s <= e, f"a gap between chunks of unbroken speech: {e} {s}")


def test_a_chunk_is_never_joined_past_the_limit_to_reach_two_seconds():
    # 1 s of speech, a pause, then 4 s: joining them would give 5.5 s of speech
    pcm = audio([(1.0, 0), (1.0, LOUD), (0.5, 0), (4.0, LOUD), (1.5, 0)], QUIET)
    clips = m.segment_take(pcm, RATE, talk=True)
    check([c[2] for c in clips] == ["short", ""], f"notes {clips}")
    check(all(e - s <= 5.0 for s, e, _ in clips), f"a chunk is over 5 s: {clips}")


def test_the_two_plans_describe_correctly():
    free = m.plan_free(False)
    check(
        [b["take_s"] for b in free] == [120, 60, 90, 180],
        f"takes {[b['take_s'] for b in free]}",
    )
    check(
        [b["phrase"] for b in free[:3]] == ["Iris", "Hey Iris", "Iris"],
        "positive phrases",
    )
    check(
        [b["condition"] for b in free] == ["desk", "desk", "moving", "desk"],
        "conditions",
    )
    check([b["label"] for b in free] == ["positive"] * 3 + ["negative"], "labels")
    check(all(b["count"] == 1 and b["lead_s"] > 0 for b in free), "one beep per take")
    check(
        {b["take_s"] for b in m.plan_free(True)} == {m.QUICK_TAKE_S},
        "--quick shortens every take",
    )
    text = m.describe_free(free)
    check(
        re.match(rf"{len(free)} free takes, about \d+\.\d min", text) is not None, text
    )
    check(text.count("\n") == len(free), "one line per take")
    check("take 4 negative" in text and "normal talk" in text, text)
    quick_minutes = float(
        re.search(r"about ([\d.]+) min", m.describe_free(m.plan_free(True)))[1]
    )
    full_minutes = float(re.search(r"about ([\d.]+) min", text)[1])
    check(
        quick_minutes < full_minutes / 2,
        f"quick {quick_minutes} vs full {full_minutes}",
    )
    guided = m.plan(False)
    first = m.describe(guided).splitlines()[0]
    clips = sum(b["count"] for b in guided)
    check(first.startswith(f"{len(guided)} blocks, {clips} clips ("), first)
    check(all("take_s" not in b for b in guided), "the guided plan has no takes")


def test_a_take_is_one_block_with_a_start_beep_and_a_double_beep():
    b = m.plan_free(True)[0]
    speech = b"\x00\x00" * RATE  # one second of "instruction"
    audio_out, offsets = m.build_block(b, speech, RATE)
    check(len(offsets) == 1, f"one offset per take: {offsets}")
    check(
        near(offsets[0], 1.0 + b["lead_s"] + m.BEEP_S, 0.001),
        f"start beep ends at {offsets}",
    )
    want = offsets[0] + b["take_s"] + 2 * m.BEEP_S + m.DOUBLE_BEEP_GAP_S + 0.3
    check(
        near(len(audio_out) / 2 / RATE, want, 0.001),
        f"length {len(audio_out) / 2 / RATE} vs {want}",
    )


def session_dir(free):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="wake-session-test-"))
    return m.new_session(tmp, "tv-on", free)


def rows(session):
    with open(session / "labels.csv", newline="") as f:
        return list(csv.DictReader(f))


def test_a_free_session_writes_takes_clips_and_labels():
    session = session_dir(True)
    check(
        (session / "takes").is_dir() and (session / "clips").is_dir(),
        "takes/ and clips/",
    )
    calls = audio(
        [(0.4, 0), (0.6, LOUD), (1.0, 0), (0.5, LOUD), (1.0, 0), (3.2, LOUD), (0.4, 0)],
        QUIET,
    )
    pcm = (
        b"\x00\x00" * RATE * 2 + calls + audio([(0.4, 0), (1.0, LOUD), (0.5, 0)], QUIET)
    )
    free = m.plan_free(True)
    b1, b2 = (
        dict(free[0], take_s=len(calls) / 2 / RATE + m.TAKE_TRIM_S),
        dict(free[3], take_s=1.9),
    )
    start1 = 2.0 - m.TAKE_TRIM_S
    start2 = 2.0 + len(calls) / 2 / RATE - m.TAKE_TRIM_S
    n = m.cut_takes(session, pcm, [(b1, start1), (b2, start2)], "tv-on")
    got = rows(session)
    check(n == len(got) and n >= 4, f"{n} clips, {len(got)} rows")
    check(list(got[0]) == m.LABEL_COLUMNS, f"columns {list(got[0])}")
    check(
        m.LABEL_COLUMNS[-2:] == ["take", "note"], "take and note are the last columns"
    )
    check(
        [r["take"] for r in got[:4]] == ["1", "1", "1", "2"],
        f"takes {[r['take'] for r in got]}",
    )
    check(
        [r["note"] for r in got[:3]] == ["", "", "long"],
        f"notes {[r['note'] for r in got]}",
    )
    check(got[0]["file"] == "clips/001-positive-desk+tv-on-iris.wav", got[0]["file"])
    check(got[0]["condition"] == "desk+tv-on" and got[3]["label"] == "negative", got)
    for r in got:
        check((session / r["file"]).is_file(), f"{r['file']} was not written")
    names = sorted(p.name for p in (session / "takes").iterdir())
    check(
        names
        == ["1-positive-desk+tv-on-iris.wav", "2-negative-desk+tv-on-normal-talk.wav"],
        names,
    )


def test_a_guided_session_leaves_take_and_note_empty():
    session = session_dir(False)
    check(not (session / "takes").exists(), "a guided session has no takes/")
    block = {"label": "positive", "phrase": "Iris", "condition": "desk", "window": 2.0}
    pcm = audio([(6.0, 0)], QUIET)
    m.cut_clips(session, pcm, [(block, 1.0), (block, 3.0)], "")
    got = rows(session)
    check(list(got[0]) == m.LABEL_COLUMNS, f"columns {list(got[0])}")
    check(all(r["take"] == "" and r["note"] == "" for r in got), f"rows {got}")
    check(got[1]["file"] == "clips/002-positive-desk-iris.wav", got[1]["file"])


# every test_ function, in the order they are written: a new test cannot be left out
TESTS = [
    f for name, f in list(globals().items()) if name.startswith("test_") and callable(f)
]
for test in TESTS:
    test()
print("ok: segmentation of a take, both plans and what each mode writes")
