#!/usr/bin/env python3
"""Tests for the reading take tools: the take span of record-reading.py, the line cutting of
cut_lines.py and the text and WER helpers of asr-finetune. Hand-written fixtures only.

  python3 -I tools/reading/test_reading.py
"""

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rr = load("record_reading", "deploy/voice/record-reading.py")
cl = load("cut_lines", "tools/reading/cut_lines.py")
prep = load("prep", "tools/asr-finetune/prep.py")
ft = load("ft", "tools/asr-finetune/ft.py")
textmetrics = ft.textmetrics


def layout(lines):
    words, of, starts, ends = [], [], [], []
    for n, text in enumerate(lines):
        ws = textmetrics.normalize(text)
        starts.append(len(words))
        words += ws
        of += [n] * len(ws)
        ends.append(len(words))
    return words, (of, starts, ends)


def test_take_span_starts_after_the_beep_and_trims_the_stop():
    assert rr.take_span(2.0, 12.0, 16000) == (
        64000,
        int((12.0 - rr.TAIL_TRIM_S) * 16000) * 2,
    )
    assert rr.take_span(2.0, 2.1, 16000) == (64000, 64000)


def test_pieces_split_at_pauses_only():
    loud, quiet = [1000.0], [10.0]
    gap = int(cl.MIN_GAP_S / cl.FRAME_S)
    short = int(0.2 / cl.FRAME_S)
    levels = (
        quiet * 50
        + loud * 40
        + quiet * short
        + loud * 40
        + quiet * gap
        + loud * 30
        + quiet * 50
    )
    spans = cl.pieces(levels)
    assert len(spans) == 2, spans
    assert abs(spans[0][0] - 1.0) < 1e-6


def test_a_clip_is_kept_only_when_it_covers_whole_lines():
    words, lay = layout(["Iris, turn on the lamp.", "The Proxmox node needs an SSD."])
    hyps = ["Iris turn on the", "lamp", "the proxmox node", "needs an assistive"]
    hyp_words, hyp_piece = [], []
    for k, h in enumerate(hyps):
        ws = textmetrics.normalize(h)
        hyp_words += ws
        hyp_piece += [k] * len(ws)
    owned = cl.assign_ref(hyp_words, hyp_piece, words, len(hyps))
    spans = [(0.0, 1.0), (1.5, 2.0), (3.0, 4.0), (4.6, 5.5)]
    why = {"no words": 0, "part of a line": 0, "too different": 0}
    found = cl.groups(spans, hyps, owned, lay, why)
    assert [g[3] for g in found] == [[0], [1]], found
    assert found[0][:2] == (0.0, 2.0)
    assert why["part of a line"] == 0


def test_a_group_starting_inside_a_line_is_dropped():
    _words, lay = layout(["one two three", "four five"])
    owned = [(1, 3), (3, 5)]
    why = {"no words": 0, "part of a line": 0, "too different": 0}
    found = cl.groups([(0, 1), (2, 3)], ["two three", "four five"], owned, lay, why)
    assert [g[3] for g in found] == [[1]]
    assert why["part of a line"] == 1


def test_training_text_spells_numbers_and_known_tokens():
    assert (
        prep.spoken("Set 25 minutes on the A5000, T3 too.")
        == "Set twenty five minutes on the A five thousand, T three too."
    )
    assert prep.words_for(1999) == "one thousand nine hundred ninety nine"
    assert prep.words_for(40) == "forty"


def test_wer_ignores_case_and_punctuation():
    norm = textmetrics.normalize
    assert norm("Iris, set a Timer!") == ["iris", "set", "a", "timer"]
    assert textmetrics.edit_distance(norm("set a timer"), norm("said a timer")) == 1
    assert textmetrics.edit_distance([], ["a"]) == 1
    # ft.py scores with the shared function (it was imported without a torch install)
    assert ft.textmetrics is textmetrics


tests = [
    v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)
]
for t in tests:
    t()
print(f"ok: {len(tests)} tests")
