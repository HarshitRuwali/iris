# scorecard

One page of numbers for the voice loop with a target beside each, so a change to the wake, the voice check, the
recogniser or the answer path is judged by the same figures before and after.

```
python3 -I tools/scorecard/scorecard.py --since "7 days ago"
python3 -I tools/scorecard/scorecard.py --bench <dir>/score.json --model <candidate> --json
```

The live figures are read from the user journals of `iris-listen` and `iris-voice-relay`; no transcript is printed.
The bench figures come from the `score.json` that [asr-bench](../asr-bench/README.md) writes. What each metric means is
in the header of `scorecard.py`, and the targets are its `TARGETS` table. `--json` prints one object to keep and compare.

"Wakes refused" alone does not say whether the voice check was right. Read it with "refused, tried again": a person who
is ignored repeats the call, a television does not.

Tests: `python3 -I tools/scorecard/test_scorecard.py`.
