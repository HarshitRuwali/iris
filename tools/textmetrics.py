"""Text normalisation and error counting shared by the tools, standard library only.

One definition of what counts as a word and of how errors are counted, so the error rates
the tools print (`voice-eval/score.py`, `asr-finetune/ft.py`, `reading/cut_lines.py`) can be
compared. Each tool adds its own folder and that folder's parent to the end of `sys.path`
and then does `import textmetrics`: the parent is `tools/` in this repository, and the own
folder is where this file sits when `asr-finetune` is copied to the training host (copy
`textmetrics.py` beside `ft.py` and `prep.py`; `run-gpu.sh` checks for it).
"""

import re

ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
TENS = [
    "_",
    "_",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
]

MARKER = re.compile(r"\[[^\]]*\]")  # a `[wait one second]` style direction
NOT_WORD = re.compile(r"[^\w\s]|_")


def under_thousand(n):
    """English words for 0 < n < 1000."""
    parts = []
    if n >= 100:
        parts.append(ONES[n // 100] + " hundred")
        n %= 100
    if n >= 20:
        parts.append(TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10]))
    elif n:
        parts.append(ONES[n])
    return " ".join(parts)


def spell(n):
    """English words for 0 <= n < 1,000,000 (the training text spells numbers this way)."""
    if n == 0:
        return ONES[0]
    high, low = divmod(n, 1000)
    parts = [under_thousand(high) + " thousand"] if high else []
    if low:
        parts.append(under_thousand(low))
    return " ".join(parts)


def number_words(n):
    """English words for 0 to 99, else the digits (what `normalize` does with a number)."""
    return spell(n) if n < 100 else str(n)


def normalize(text):
    """The words of `text` as the error rates count them: `[...]` directions dropped, lower
    case, apostrophes (straight or curly) removed so "don't" is "dont", every other
    punctuation mark and underscore a word break, and a number from 0 to 99 spelled out
    ("25" is "twenty five"; larger numbers stay digits). Letters of any script are kept."""
    t = MARKER.sub(" ", text).lower().replace("’", "'").replace("'", "")
    out = []
    for w in NOT_WORD.sub(" ", t).split():
        out.extend(
            number_words(int(w)).split() if w.isdecimal() and len(w) < 19 else [w]
        )
    return out


def edit_distance(a, b):
    """Levenshtein distance between two sequences (words, or characters of a string)."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j - 1] + (x != y), prev[j] + 1, cur[j - 1] + 1))
        prev = cur
    return prev[-1]


def word_errors(ref, hyp):
    """(word errors, reference length) of two word lists; the error rate of many lines is
    the sum of the first over the sum of the second, not the mean of the rates."""
    return edit_distance(ref, hyp), len(ref)
