# tools/wake-model

An acoustic wake-word model for the owner's "Iris", built offline from the owner's own recordings and
compared with the transcript rule in `services/iris-listen/src/wake.rs`. This folder is research
tooling: nothing here is installed, started or read by a service, and the design for using a model
in the listener is only a proposal ([docs/voice/wake.md](../../docs/voice/wake.md#proposed-an-acoustic-wake-model)).

The recordings, the labels and the trained models never enter the repository. They live under
`~/.local/share/iris/wake-model/` (mode 0700) and, for training, in a scratch folder on the GPU
host that `gpu.py clean` empties.

## How it works

1. **Front end** (frozen). openWakeWord's two ONNX models (Apache-2.0): a mel spectrogram, then a
   96-number embedding of every 0.76 s of mel frames, one every 80 ms.
2. **Head** (trained). A small temporal convolution over the last 16 embeddings (1.96 s) that says
   how likely the window ends with a call of the name. A clip scores as its best window, and a
   positive clip only has to fire somewhere, so no word timing is needed (`heads.py`).
   - `generic`: embeddings only.
   - `speaker`: embeddings plus the voiceprint score of the clip, so it can learn that the owner's
     voice is evidence (the voiceprint is the scorer behind the voiceprint gate).
3. **Training data** is augmented with a synthetic room, distance, speed, level, noise and speech
   from the room log mixed in at 0 to 20 dB, the same way for positives and negatives
   (`features.py`).
4. **Evaluation** is out-of-fold: the clips are grouped by day (room log: three-hour blocks, guided
   session: one group), the groups are dealt into four folds, and every fold is scored by a head
   trained on the other three. The held-out reading take (`eval/read-v1`) is never trained on.

## Labels

`wakelib.label` decides every label and gives the rule's name as the reason; its docstring is the
specification and `test_wakelib.py` pins it. In short:

| label | meaning |
|---|---|
| `pos` | the owner calling the name: a name wake with a plausible voiceprint, a guided session positive, a weak wake the teacher heard as the name, or a short clip just before one of his wakes that has two independent signs |
| `neg_his` | his voice, no name |
| `neg_other` | other voices, TV, music, room, no name |
| `tv_name` | dialogue-length clip with the name in another voice (probable) |
| `skip` | cannot be settled; never trained on and never counted as an error |

The teacher is a second recogniser (Whisper large-v3, run on the GPU host) used only to read what
a clip holds. `dataset.py` prints the counts per source and reason (`dataset.py stats`).
`bench.py review` writes the clips most worth hearing (the loudest false accepts, the calls
scored lowest) for a check by ear; that file stays in the work folder.

Known limits of the labels: a call the live rule missed and that he did not repeat is in no set; a
call said in a noisy room has a voiceprint score that cannot tell him from the TV, so such clips are
`skip` when the doubt is large; and `tv_name` is a rule of thumb, not a verified set.

## Commands

All paths below assume `W=~/.local/share/iris/wake-model` and the GPU host reachable as
`WAKE_MODEL_GPU_HOST` through the jump host `WAKE_MODEL_VIA` (see `gpu.py --help`).

```
# local environment (numpy and onnxruntime, for the benchmark and the tests)
uv venv --python 3.11 $W/venv
uv pip install --python $W/venv/bin/python -r tools/wake-model/requirements-local.lock
# the two openWakeWord models, sha256 in tools/wake-model/models.sha256
mkdir -p $W/models && for f in melspectrogram embedding_model; do
  curl -sSL -o $W/models/$f.onnx https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/$f.onnx; done
(cd $W/models && sha256sum -c "$OLDPWD/tools/wake-model/models.sha256")

# dataset (this machine, niced; the voiceprint step calls the live scorer once per clip)
python3 -I tools/wake-model/dataset.py inventory
systemd-run --user -p Nice=15 python3 -I tools/wake-model/dataset.py vp
python3 -I tools/wake-model/prepare.py flac
python3 -I tools/wake-model/prepare.py teach

# GPU host: environment once, then the teacher (takes the GPU for minutes, restores the model server)
python3 -I tools/wake-model/gpu.py setup
python3 -I tools/wake-model/gpu.py teach --batch $W/batch-teach --audio $W/audio
python3 -I tools/wake-model/dataset.py label        # reads $W/teacher.jsonl; copy it there first
python3 -I tools/wake-model/prepare.py features

# features (CPU on the GPU host), training (GPU), results
python3 -I tools/wake-model/gpu.py features --batch $W/batch-features --audio $W/audio --models $W/models
python3 -I tools/wake-model/gpu.py train --batch $W/batch-features
python3 -I tools/wake-model/gpu.py clean            # deletes the copied audio and caches on the GPU host

# benchmark (this machine)
$W/venv/bin/python -I tools/wake-model/bench.py table  --work $W --results $W/batch-features/results
$W/venv/bin/python -I tools/wake-model/bench.py cost   --work $W --results $W/batch-features/results
$W/venv/bin/python -I tools/wake-model/bench.py review --work $W --results $W/batch-features/results
```

`gpu.py` and `run-gpu.sh` follow the pattern of the other GPU jobs: the job is a transient system
unit on the GPU host, waits while another job holds the GPU, stops the model server for the run, and
starts it again from an EXIT trap even on failure; the status file is the last thing written.

## Pinned environments

`requirements-gpu.in` and `requirements-local.in` list the top-level packages and the `.lock` files
are their `uv pip compile` output (`--python-version 3.11 --python-platform
x86_64-unknown-linux-gnu`). Rebuild a lock after changing an `.in` file and rerun
`gpu.py setup`.

## Tests

`test_wakelib.py` (label rules, split, metrics, subsets) has no dependencies. `test_features.py`
needs numpy for the augmentation and numpy-head tests, and onnxruntime plus
`IRIS_TEST_WAKE_MODELS=<folder with the two models>` for the test that the streaming front end equals the
offline one; each skips when its inputs are missing. Run them with the rest of the repository's
Python tests: `tests/run-tests.sh python`.
