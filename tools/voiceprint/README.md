# tools/voiceprint

`build.py` makes a voiceprint set for the voiceprint scorer: another speaker model, a voiceprint
per recording condition and a map onto the default score scale. It writes a new folder and
never changes the live voiceprint. The format and what the scorer does with it are in
[Voiceprint sets](../../docs/voice/corpus-and-eval.md#voiceprint-sets-off-by-default).

The recordings and the set never enter the repository.

## The model

`3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx` (CAM++ from
[3D-Speaker](https://github.com/modelscope/3D-Speaker), Apache-2.0), from the sherpa-onnx
[`speaker-recongition-models`](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models)
release (the tag is spelt that way), sha256
`53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b`.

Models exported by WeSpeaker do not work through sherpa-onnx's feature front end: do not put
one in a set.

## Build

`--enroll` is the owner's takes, `--cohort` is audio of the room **without** him (a TV, other
voices; his voice in it spoils both the mean and the map), `--calibrate-pos` is other takes of
him, and `--like` names the voiceprint in use.

```
V=~/.local/share/iris/voiceprint M=~/.local/share/iris/models
uv run tools/voiceprint/build.py \
  --model campplus.onnx \
  --enroll $V/enroll-free --cohort <room audio> --calibrate-pos <takes> \
  --like $M/nemo_en_speakerverification_speakernet.onnx $V/enroll-free $V/cohort-mean.txt \
  --out $V/set-campp
```

Then score the same files with and without it, and compare. Use audio that `build.py` did not
get, from several days, and count each kind apart: his takes, the TV alone, the room without him.

```
ENROLL_DIR=$V/enroll-free COHORT_MEAN=$V/cohort-mean.txt VOICEPRINT_SET=$V/set-campp \
  iris-corpus --score $M/nemo_en_speakerverification_speakernet.onnx <file.wav>...
```

Do not switch a set on while it lets more of the TV or of the room through at 0.12 or at 0.30
than the default voiceprint does. `--margin 0.1` builds a set whose every score is 0.1 lower,
which makes all the [thresholds that read it](../../docs/voice/corpus-and-eval.md#voiceprint-sets-off-by-default)
stricter together, with no change to the relay or to presence; lowering `offset` in `set.txt`
does the same to a set already built. Count his missed takes again after it.

## Switch on, and back

```
systemctl --user edit iris-voiceprint.service    # add the two lines below
    [Service]
    Environment=VOICEPRINT_SET=%h/.local/share/iris/voiceprint/set-campp
systemctl --user restart iris-voiceprint.service
journalctl --user -u iris-voiceprint.service -n 3   # must say "READY set"
```

While it loads (every take is embedded at start, which takes several times as long as the default
voiceprint) the scorer gives no answer, and the gate lets most requests through. That is so at
every restart, a deploy included. To go back, `systemctl --user revert iris-voiceprint.service`
and restart it.

## Tests

```
uv run --with numpy==2.3.5 python -m unittest discover -s tools/voiceprint
```

Without numpy the tests are skipped.
