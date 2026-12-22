# Evaluation

`tools/voice-eval/` judges a change to the wake word, the speech model or the matcher by
numbers. `replay.sh` runs a recorded take through the installed `iris-listen` with nothing
wired to act (no acknowledgement clip, no saved audio, no relay, no music). It takes the
models, the vocabulary and every other listener setting from `deploy/voice/iris-listen.service`,
so it measures what the unit runs; `replay.sh --print-config` shows each setting and where it
came from. `score.py`
compares its events with a ground-truth script: wake recall, false wakes on talk and on
mentions of her name, the relay matcher's intent for each woken command, and WER per kind of
line. The recordings, scripts and outputs stay in `~/.local/share/iris/eval/` (mode 0700),
never in the repository. Commands, script format and method are in
[tools/voice-eval/README.md](../../tools/voice-eval/README.md).

`repair_eval.py` judges the fast tier's repair of a transcript instead: it replays the requests
in `~/.local/share/iris/voice-notes/` through the prompt as it was and the prompt with the
[repair context](fast-tier.md#repair-with-context), against the local model at `IRIS_FAST_URL`
only, and writes the per-request raw text, both repairs and whether the cap accepted each to
`~/.local/share/iris/eval/repair-<time>/` (see [its section of the README](../../tools/voice-eval/README.md#repair-eval)).

## Speech corpus

`iris-corpus` (a second binary of `services/iris-listen`, unit `iris-corpus.service`) keeps
his own everyday speech from the desk mic as training audio for the speech recogniser. It
reads the same microphone as `iris-listen`, next to it, and touches nothing in the voice loop.

- The Silero VAD cuts the stream into stretches of speech (at most 20 s each). A stretch
  shorter than `CORPUS_MIN_S` (1.5 s) is dropped.
- Every other stretch gets a NeMo speakernet embedding (sherpa-onnx), L2-normalised, minus
  the cohort mean in `COHORT_MEAN` (the mean embedding of LibriSpeech and room captures),
  normalised again, and is compared (cosine) with the voiceprint: the same centred mean of
  the `.wav` files in `ENROLL_DIR`. Above `CORPUS_THRESHOLD` (0.55) it is written to
  `CORPUS_DIR/clips/<unix ms>.wav` (mode 0600) with a line in `CORPUS_DIR/index.jsonl`
  (`ms`, `s`, `score`). Anything else (other people, the far end of a call on the speaker,
  the TV, music, Iris herself) is dropped in memory and never written.
- No transcript is made. Once an hour it logs counts only (`HOUR kept= kept_s= other=
  short= paused= full= hist=`, the histogram of scores in tenths), so the threshold can be
  tuned without keeping rejected audio.
- Clips older than `CORPUS_KEEP_DAYS` (30) are deleted at start and hourly; above
  `CORPUS_MAX_GB` (5) nothing new is kept. While `CORPUS_PAUSE_FILE`
  (`~/.config/iris/corpus-paused`) exists nothing is kept either.
- `iris-corpus --score <model.onnx> <file.wav>...` prints the score of whole files with the
  same voiceprint (needs `ENROLL_DIR` and `COHORT_MEAN`), for tuning.
- `iris-corpus --serve <model.onnx> <socket>` loads the voiceprint once and answers on a Unix
  socket (mode 0600): one absolute WAV path under `VOICEPRINT_ROOT` (default
  `~/.local/share/iris`) per connection, one line back with the score, `none` (too short to
  embed) or `error <reason>`. Clients are served one at a time, each with 2 s to send its
  line (the whole line, not each byte) and 2 s to take the answer; one that does not is
  closed with no reply and the next is served, so a client that connects and says nothing
  cannot hold up the relay's voiceprint check. The socket is bound under a hidden name, made
  0600 and renamed into place; a stale socket is replaced, and a path that is anything else
  (a file, a directory, a symlink) is left alone and the server exits. Unit `iris-voiceprint.service`, socket
  `$XDG_RUNTIME_DIR/iris-voiceprint.sock`; about 20 to 100 ms a clip once loaded. The voice
  relay uses it to drop requests that are not his voice in a busy room, see
  [The voiceprint gate](voiceprint-gate.md).

The voiceprint is a free-running take of him just talking (3 minutes, 31 stretches, 145 s of
speech, recorded on the desk mic on 2026-11-26), in `voiceprint/enroll-free/`. Built from half
of those stretches, it scored the other half 0.56 to 0.86, five of his earlier follow-ups 0.56
to 0.68 and Kokoro voices about 0. A 5-minute take of the TV alone on the desk mic (2026-11-26, nobody talking; 36 stretches
of 1.5 s or more, in `voiceprint/tv/`) scored 0 or below on every stretch. The threshold is
0.55: far above the TV, and kept there rather than lower because other people in the room or
the far end of a call may score closer to him than the TV does.

Two more 3-minute takes the same night, him talking over music (Soloist) and over the TV
(`voiceprint/music-talk/`, `voiceprint/tv-talk/`): with the free-take voiceprint 24 of 31 and
9 of 23 stretches passed 0.55. Their stretches above 0.55 (34) were added to `enroll-free/`, so
the voiceprint covers music and TV in the background. Checked on a split (half of the noisy
stretches enrolled, the other half scored): mean score 0.59 to 0.62, the same 18 of 26 above
0.55; every stretch of the TV-only take still scores below 0.1.

What was learnt on the way, so it is not repeated:

- A voiceprint from name clips only (the 75 "Iris" / "Hey Iris" clips of the 2026-11-23
  session, `voiceprint/enroll/`) matches his wake calls (0.54 to 0.60) but not his ordinary
  sentences (0.31 to 0.41, and 0.10 to 0.45 on the free take): it kept nothing in its first
  hour live.
- The 76 "room" captures of the speaker-verification baseline are not all other voices: with
  the free-take voiceprint about 13 score above 0.5, and those score 0.40 to 0.73 against each
  other and against his take while the rest score about 0 against them, so they are him
  talking near the TV. They cannot calibrate a threshold.
- `voice-samples/` follow-ups also hold TV and other voices: adding them to the voiceprint made
  it worse. Enrollment must be audio known to be his alone.

Some of his speech is lost below the threshold; that is the intended trade, because only the
owner's voice may be kept. The `HOUR` histograms are the live check.

Install: `deploy/voice/install.sh corpus` copies the binary and the two units (the collector and the voiceprint scorer), never enables them. The
model is `nemo_en_speakerverification_speakernet.onnx` from the sherpa-onnx
`speaker-recongition-models` release (sha256 `d204dc8aac0014b8543f05fc8e310510c7022bc65b6452c203ec205ef7a66b23`)
in the models directory `M`. Then:

```
systemctl --user enable --now iris-corpus.service
journalctl --user -u iris-corpus -f        # READY, LISTENING, then an HOUR line every hour
```

## The repairs store

Every time the words acted on differ from the words heard, the voice relay keeps the pair as a
labelled training example: the recording and what he meant. It is local only, append only and
never uploaded, and it is never pruned by age (the audio stays as long as he keeps it).

- **Where.** `IRIS_REPAIR_LOG_DIR` (default `~/.local/share/iris/corpus/repairs`, folders mode
  0700, files 0600): `repairs.jsonl` and a copy of each session's recording as `<heard_ms>.wav`
  (a copy: the spool deletes its own). While `~/.config/iris/corpus-paused`
  (`CORPUS_PAUSE_FILE`, the file `iris-corpus` honours) exists nothing is written. The writes
  are made by a small writer thread, never under the relay lock; a failure is logged once per
  kind and never breaks a request. The audio is capped at `IRIS_REPAIR_LOG_MAX_GB` (default 5):
  above it records are still written, with an empty `wav`, and the relay logs it once.
- **Only his voice.** Like `iris-corpus`, the store keeps only his voice. The writer thread
  asks the voiceprint scorer about the recording (reusing a score already known for the
  session); a recording that is not his voice, or that the scorer gave no answer for, gets no
  audio and no record at all.
- **What is a repair (`how`).** `repair`: the fast tier repaired the words to a local command.
  `alias`: the matcher read an alias or a bent command ("lamb off" as "lamp off"), the
  relay's own or the listener's, and it ran. `ask`: "Did you mean ...?" was asked. `acted`: an
  ask acted on at once while music plays. `do`: the fast tier's `=> do` ran a local command or
  went to Hermes. (`playlist`, a fuzzy playlist match, is reserved for the playlist change and
  is not written by this branch.) A follow-up the focus read ("again") is not a repair.
- **Fields.** `heard_ms`, `wav`, `heard` (the raw transcript), `understood` (what he meant,
  often a paraphrase: the guess or command words), `label_text`, `intent`, `how`, `outcome`,
  `music` (`playing`, `paused`, `none`: the player when the request was decided, not after the
  action), `voice_score` (when the scorer was asked), `origin`, `label_ok`.
- **Outcome.** `ran` (the local handler ran and did not decline it, or Hermes answered a `do`),
  `confirmed` (his yes in his voice), `refused` (a no, another voice, or a yes that was not
  verified), `no_answer` (the question timed out or was superseded, or Hermes answered a `do`
  with [IGNORE]), `failed` (the handler or the Hermes run failed) and `corrected`. A correction
  is a second line with `"amend": true` for the same `heard_ms`: his stop, no, undo or don't, or
  a different command of the same family (music transport, volume, lamp, timers), within
  `IRIS_UNDO_S` (default 8) seconds of a repair that ran. A `do` handed to Hermes has the intent
  `hermes` and is never a label.
- **The label.** `label_text` is set only when `understood` is close to the words said: it
  leaves words out, changes at most three words or a third of them, or is an alias rewrite. A
  paraphrase ("make the lamp brighter" for "brighter the lump") says what he meant, not what he
  said, so its `label_text` is empty. `label_ok` is true when the outcome is `ran` or `confirmed`,
  there is a `label_text` and it was not corrected.
- **Report and export.** `python3 -I tools/voice-eval/repairs_report.py [--dir DIR]` prints the
  counts by `how`, `outcome`, `intent` and `music` and the share with `label_ok`. With
  `--export MANIFEST` it writes the `label_ok` pairs as a NeMo manifest (`audio_filepath`,
  `duration`, `text`, the format `tools/asr-finetune/prep.py` reads; the text is `label_text`,
  spelled as the training manifests spell it), mode 0600. It changes nothing in the store and
  uploads nothing.

## Recording a reading take

`deploy/voice/record-reading.py` records one continuous take of a reading script: Iris says
the take is starting and beeps, he reads the script aloud at his own pace, and the take ends
when `<take dir>/stop` is created (or on SIGTERM, or after `--max-min`). For the length of the
take it stops `iris-listen` (every "Iris" in the script would wake her) and `iris-corpus` (a
held-out take must never reach the training corpus), and starts both again at the end. Run it
as a transient unit so it outlives the shell:

```
systemd-run --user --unit iris-read-take -p KillMode=mixed -p UMask=0077 \
  python3 -I deploy/voice/record-reading.py --script <script.jsonl>
touch <take dir>/stop                                # ends the take
```

A script is the voice-eval JSONL (`text`, `kind`, `expect`, optional `cmd` and `lang`); the
take goes to `<script dir>/takes/<UTC stamp>-<condition>/` as `take.wav` and `meta.json`.
`eval/read-v1/` holds the held-out test script, never trained on; `train/read-t<N>/` hold
the training scripts. Score a take with the voice-eval harness
(`tools/voice-eval/replay.sh`, then `tools/voice-eval/score.py`).

`tools/reading/cut_lines.py <take dir> <script.jsonl>` cuts a take into training clips with
exact labels: it splits the take at its pauses, transcribes each piece with
`iris-listen --transcribe`, aligns the transcripts with the script in reading order, and
keeps a clip only when it covers whole script lines, so the label is the script text and
never the recogniser's guess. It writes `clips/*.wav` and `manifest.jsonl` into the take
folder. `tools/asr-finetune/prep.py` stages those clips (and the read-v1 and asr-bench
evaluation sets) for fine-tuning on the GPU host with `tools/asr-finetune/ft.py`, which
`tools/asr-finetune/run-gpu.sh` drives: it stops `llama-server` for the GPU, trains a few
settings of the top encoder layers, scores each against the held-out training script (`dev`)
and the asr-bench clips, picks one, scores it once on read-v1, exports it to sherpa-onnx int8
and always starts `llama-server` again. The tokenizer is unchanged, so `tokens.txt`, the BPE
vocabulary and the "Iris" hotword stay valid; check `tokens.txt` matches before installing.
`run-gpu.sh` expects `tools/textmetrics.py` beside `ft.py` in its work directory: every tool
normalises text and counts word errors with that one module, so their numbers compare.

Reading takes alone are not enough to train on. Most lines of the first takes began with
"Iris", and the model tuned on them wrote the name on TV and on noise: on the asr-bench clips
it woke 85 times where the labels hold no wake, against the live model's 17, although it
scored better on read-v1. `tools/asr-finetune/room.py` adds everyday room clips to the stage:
`room.py pick <work dir>` chooses saved captures the bench does not use (`voice-samples/`, and
`debug-empty/`, the captures the listener returned nothing for), `bench.py decode` labels them
with the live recogniser, and `room.py stage <work dir> <stage dir> --hyp <name>` adds most of
them to the training manifest and holds the rest out as the `room-dev` part. Empty labels
are capped at a tenth of the training room clips (`--max-empty`): an empty label is often
speech the live model missed, and a run where half of them were empty learned to drop speech
(71 clips of speech lost on the bench against the live model's 23). Training then
holds the model to the live recogniser's own output on room audio. `run-gpu.sh` (with
`STAGE_NAME` naming that stage) scores `room-dev` for every setting, and
`tools/asr-finetune/choose.py` refuses a setting that writes the name, or writes text on an
empty clip, on more held-out room clips than the untuned model does (a slack of 2). Before
installing a tuned model, run it through `tools/asr-bench` too and compare the `false wk`
column with the live model's: read-v1 alone cannot show a false-wake regression.

### Adapter fine-tune on far-field copies of the owner's speech

`tools/asr-finetune/ft.py lora` trains low-rank adapters (`lora.py`) on the top encoder layers
instead of unfreezing them, with the transducer loss plus an encoder-output tie to the base
model (`--kd`). Its training set comes from `farfield.py`: the `iris-corpus` clips the bench
does not use are labelled by the recogniser's own decode of the clean clip, kept only where a
second recogniser of another family agrees (`--check`, `--max-wer`), and rendered several times
as far-field audio by `augment.py` (synthetic reverberation, a level drop, room noise cut from
the room log by `noise_bank.py`). Room clips labelled by the live recogniser and a small,
capped share of empty-label noise windows are added (`--room`, `--max-empty`).
`run-lora.sh` is the GPU window (same rules as `run-gpu.sh`: GPU lock, `llama-server` stopped
and always started again), `export-lora.sh` exports checkpoints to sherpa-onnx int8 on CPU, and
`halves.py` splits a bench work directory by clip id so settings are chosen on one half and
reported on the other. Judge a checkpoint by decoding the exported int8 model through
`tools/asr-bench`, not by the NeMo scores the GPU window prints.

Both `ft.py` training commands keep the encoder's BatchNorm layers in inference mode
(`pin_batchnorm`). `m.train()` alone switches them to the statistics of the batch, which the
exported model never uses, so the weights would be tuned for a different network.

### Whole-encoder fine-tune with voted labels, then on word errors

`tools/asr-finetune/toplayers.py` trains the encoder layers from `--split` on, the prediction
network and the joint, and scores a held-out part (`dev`) at every checkpoint. The steps, on the
GPU host:

1. `syn.py <kokoro dir> <out dir>` speaks calls by name and near misses ("Yeah, it is.") in the
   Kokoro voices, and `stage5.py ami` writes far-microphone meeting clips with human text.
2. `stage5.py teach` transcribes every clip with one recogniser; run it once per recogniser.
3. `stage5.py build` votes on the labels and writes the stage. A text is kept only when a
   recogniser of another model family agrees, the untuned model never votes on `dev`, and a name
   that only one family heard is dropped. A wake by name that the voice check did not vouch for
   counts as a call only when another recogniser hears the name too; the clear others become
   clips that must not get the name. `--read` adds a `prep.py` folder of scripted reading.
4. `toplayers.py cache` renders the augmented copies (`augment5.py`: speed, level, measured room
   responses, noise) and stores the input of layer `--split`. `--split 0` leaves the whole
   encoder trainable. `--parts` picks the parts: `train`, `dev`, `devpad` (dev with the silence
   of the listener's second try), `read`, and `other` (clips without an agreed text). After a
   change of labels only, `train --stage` reads them from the new stage without a new cache.
5. `toplayers.py train` trains on the transducer loss with a tie to the untuned encoder
   (`--kd`); `--rank 0` trains the weights themselves instead of adapters. Scores are taken with
   a copy of the listener's hotword search at each of `--boosts`. `--margin` pushes down a name
   that this search, at `--margin-boost`, writes where nobody said it. `--mode rl` then
   samples transcripts and lowers the probability of those with more word errors, a wrong or
   missing name, lost speech or text on silence than the clip's average.
6. `export-lora.sh` exports a checkpoint. Decode it through `tools/asr-bench` at several hotword
   boosts: a model that knows the name needs less boost, and the boost is what causes false wakes.

What each step did, on the asr-bench clips: the transducer loss alone taught the model the name, so
it finds more calls at a hotword score of 1 than the untuned model does, with less word error but as
much lost speech. The reinforcement run after it, at a low rate (`--lr 5e-6 --ce 0.3 --boost 2`, a
few hundred steps), halved the lost speech and kept the rest. A higher rate or more steps gained
nothing. Sweep `HOTWORDS_SCORE` again for every tuned model: the score that suits the untuned one
writes the name where nobody said it.

To run a tuned model on the box without changing the unit, which every deploy installs again, make a
folder under `~/.local/share/iris/models/` with two symlinks named like the directories the unit
loads: the keyword spotter's to the original, the recogniser's to the tuned model. A drop-in,
`~/.config/systemd/user/iris-listen.service.d/asr-tuned.conf`, then sets two lines under `[Service]`:
`Environment=M=<that folder>` and `Environment=HOTWORDS_SCORE=<score>`. The installer leaves drop-ins
alone, and `ExecStart` stays the unit's own, so later changes to it still arrive. Run
`systemctl --user daemon-reload` and restart `iris-listen` once; the phone endpoint reads the same
settings when the relay starts. To go back, delete the drop-in and do the same two steps. Decode the
bench on the box itself before switching: int8 results differ between processors by a clip or two.

`python3 -I tools/asr-finetune/test_ft5.py` tests the vote, the risk and the BatchNorm pin (the
last needs torch and is skipped without it).
