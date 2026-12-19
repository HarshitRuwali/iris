# room-label

Nightly teacher labelling of the room clips. The listener writes every utterance it decodes
to a day directory of `~/.local/share/iris/room/` (`YYYY-MM-DD/<ms>.wav` and `<ms>.json`, the
live recogniser's text in the JSON; the day is the UTC date). Clips recorded while Iris was
speaking (`"speaking": true`) are left out: her synthetic voice is not training data for his
recogniser. The live model's own transcripts are a poor training target (fine-tunes trained on
them failed), so each night the new clips are transcribed again by two stronger, slower
recognisers on the GPU host:

- **canary-1b-v2** (NeMo, English, with punctuation)
- **whisper-large-v3** (transformers, fp16, English, no timestamps)

## Privacy rule

The room audio is private. It goes to the GPU host over SSH and nowhere else: never to a
hosted or cloud service, never into this repository, never into the vault. The audio is deleted from
the GPU host as soon as the job ends: `label.py` removes the batch's audio in a `finally` step,
on success and on failure, best effort when the ssh connection itself broke (the next run
sweeps any `*.wav` left in the batches folder before it starts). Only the open teacher models are
downloaded, from Hugging Face.

## What a run does

`label.py` (standard library only), on this machine:

1. Skips the night when `~/.config/iris/room-label-paused` exists, and refuses to overlap
   another run (lock file in the labels directory).
2. Picks the clips with `audio_s` of at least 0.4 s that have no label yet and are not in the
   skip file (oldest first), up to `--max-hours` of audio (default 1). It reads the json only
   of clips that are not labelled yet, so a fully labelled day costs one directory listing.
   The GPU host's model is stopped for at most `--gpu-budget` seconds (default 1200): a
   teacher still running then is killed, the run fails and the model is started again.
3. Copies them with a manifest to `~/build/iris-room-label/batches/<stamp>/` on the GPU host
   and starts `run-gpu.sh` there with `sudo -n systemd-run` (with `TimeoutStopSec=360`, so the
   exit trap's wait of up to 300 s for the model to load again is not cut by the unit's
   default stop timeout).
4. `run-gpu.sh` checks the batch and downloads the models first (no GPU), then stops
   `llama-server`, runs `teach.py` in a `python:3.11` container (the NeMo venv of the
   asr-finetune work is mounted read-only; nothing is installed on the host), and starts
   `llama-server` again in an exit trap, so a crash or a stop of the unit still restores it.
   The GPU is held for the transcription only; while it is stopped the assistant falls back
   to its simpler rules.
5. Polls for the job's `status.json`, copies back the result, appends it to `labels.jsonl`,
   deletes the batch audio on the GPU host and reports `llama-server`'s state. Exit status 3
   means a failure that left it not active.

The jump host and GPU host names are not in the repository: set `ROOM_LABEL_GPU_HOST` (and
`ROOM_LABEL_VIA` for a host reached through a jump host, `ROOM_LABEL_VENV` to move the NeMo
venv) in `~/.config/iris/env` or pass `--gpu-host`, `--via`, `--venv`.

## Run it by hand

```
python3 -I tools/room-label/label.py --dry-run                 # what would be labelled
python3 -I tools/room-label/label.py --max-hours 0.5           # a short run
python3 -I tools/room-label/label.py --wav-dir DIR --max-clips 30 --labels-dir /tmp/labels   # a plain dir of wavs
python3 -I tools/room-label/test_label.py                      # tests
```

`label.py` needs `teach.py`, `run-gpu.sh` and `textmetrics.py` beside it or (for
`textmetrics.py`) in the parent folder, as in this repository. A first run downloads the
models into `~/build/iris-room-label/hf` on the GPU host (cache kept there; a night's run reuses it).

Skip a clip that fails the batch check: `teach.py check` writes the ids of every bad clip to
`bad.json` in the batch, and `label.py` appends them to `~/.local/share/iris/room-labels/skip.txt`
(one id per line, `#` starts a comment) when the job fails, so the next night leaves them out.
Add an id by hand to the same file, or pass another file with `--skip-ids FILE`, to leave a clip
out for good.

Pause: `touch ~/.config/iris/room-label-paused`; resume: remove it. The units are
`deploy/voice/iris-room-label.service` and `.timer` (04:00 local, `Persistent=false`, so a
missed night is not made up later while the model serves the assistant).

## Outputs

In `~/.local/share/iris/room-labels/` (mode 0700):

- `labels.jsonl`: one line per clip, `{"id", "canary", "whisper", "live", "agree", "wer_between", "secs"}`.
  `id` is the clip's millisecond stem, `agree` means both teachers wrote the same words after
  `textmetrics.normalize`, `wer_between` is whisper's word error rate against canary, `secs` is
  the clip length.
- `skip.txt`: clip ids that are never picked (see above).
- `runs.jsonl`: one line per run (clips, audio seconds, agreement count, model load and run times).

## What the labels are for

- **Training data:** clips where the teachers agree (`agree: true`) are the trusted transcripts
  for fine-tuning the speech model.
- **Review:** clips where they disagree (`agree: false`, sorted by `wer_between`) are the ones
  worth a human listen before use; the live text is kept beside them for comparison.
- Whisper writes text on silence, so empty or one-word agreements on very short or quiet
  clips deserve a check before they are trained on.
