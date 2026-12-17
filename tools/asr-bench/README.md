# asr-bench

Compares speech recognisers on the voice loop's own saved clips, so a model, runtime,
hotword or padding change is judged by numbers on real room audio instead of by ear. It
scores what matters to the loop: whether the relay's command matcher gets the right intent,
whether the listener's wake rule fires, and whether the command words survive, besides WER.

There are no gold transcripts for the saved clips. The bench builds **silver** labels by
consensus of several strong recognisers, flags the clips they dispute, and lists a small set
for a human to confirm. A recorded reading script with exact text (gold) is scored with
the voice-eval harness instead.

## Run it

```
python3 -I tools/asr-bench/bench.py sample  --out <dir>
python3 -I tools/asr-bench/bench.py decode  --out <dir> --name v3 --model <parakeet-dir>
python3 -I tools/asr-bench/bench.py decode  --out <dir> --name other --pad 0.5 -- <protocol command>
python3 -I tools/asr-bench/bench.py silver  --out <dir> --committee a,b,c
python3 -I tools/asr-bench/bench.py score   --out <dir> --committee a,b,c --candidates v3,other
python3 -I tools/asr-bench/bench.py confirm --out <dir> --hyps a,b,c,v3 -n 60
```

Each subcommand's `--help` lists its flags. `<dir>` is a private work directory (created
mode 0700; the tool refuses a path inside this repository), for example
`~/.local/share/iris/eval/asr-bench`.

- **sample** reads `voice-samples/index.jsonl`, `wake-misses/` and the segmented takes under
  `voiceprint/*-seg/` from the data directory (`--data`, default `~/.local/share/iris`) and
  writes `manifest.jsonl`: a seeded, stratified pick of command clips (by length and by
  whether the live transcript matched a local intent), wake clips (by the listener's wake
  strength on the live transcript: `name` or `weak`), every missed wake and up to
  `--segments` segments per take. Clip ids are hashes of the paths.
- **decode** runs one recogniser over the manifest and writes `hyp/<name>.jsonl` (text,
  wall seconds and CPU seconds of the recogniser process per clip) and `hyp/<name>.meta.jsonl`
  (the command, padding and the recogniser's `READY` line). `--model <dir>` runs
  `iris-listen --transcribe <dir>` (`--listen` names the binary); `--env K=V` passes
  `HOTWORDS_FILE`, `BPE_VOCAB` and `HOTWORDS_SCORE`, which are otherwise removed from its
  environment. Anything after `--` is used as the command instead. `--pad S` adds S seconds
  of digital silence to each side of every clip. The recogniser runs at `--nice 15` by
  default, since it shares the CPU with the live voice loop; one warm-up request is not timed.
- **silver** writes `silver.jsonl`: for each clip the committee's medoid transcript (the one
  closest to all the others) and a tier: `agree` (at least half the committee wrote exactly
  it, after normalisation), `close` (within 25 % word distance on average) or `disputed`.
- **score** prints one table per source (`all`, `command`, `wake`, `miss`, `take`) and writes
  `score.json`. A candidate that is also in the committee is scored against the silver of the
  *other* members (leave-one-out; `--no-leave-out` turns that off). `--labels` takes a filled-in
  `confirm.jsonl`; a confirmed label replaces the silver one.
- **confirm** writes `confirm.jsonl`: the clips most worth a listen (disputed first, then
  clips where the recognisers disagree on the intent), with the distinct transcripts as
  options and `label: null` to fill in.

## Protocol

A recogniser is any command that speaks the listener's `--transcribe` protocol: per request
one line with a byte count, then that many bytes of 16 kHz mono s16le PCM; it answers one
line `TEXT <transcript>`. Other lines (a `READY` banner, logs) are skipped. Adapters in
`runners/`:

| Runner | Runtime | Notes |
|---|---|---|
| `iris-listen --transcribe` (`--model`) | sherpa-onnx, as the listener runs it | Parakeet transducers; hotwords through `--env` |
| `runners/transcribe_cpp_runner.py` | transcribe.cpp (handy-computer), GGUF | offline, `--stream L,C,R` buffered streaming or `--stream native`, `--language`, `--vocab` biasing, `--backend cpu` or `vulkan`; needs the release's Python wheel and `TRANSCRIBE_LIBRARY` |
| `runners/whisper_runner.py` | faster-whisper | for silver labels; drops segments that look like silence hallucinations; run in the `runners/Containerfile` image on a compute host |
| `tools/asr-decode/transcribe.py` | onnxruntime, own RNN-T search | Parakeet Unified encoder, decoder and joiner with multi-symbol search, context biasing, optional n-gram fusion; see its README |

## Metrics

| Column | Meaning |
|---|---|
| WER, WER agr | word error rate against the labels, on all clips and on `agree` clips only (lower case, digits spelled out, common contractions expanded, punctuation dropped) |
| cmd words | share of the command words in the label (`lamp`, `pause`, `songs`, `off`, `volume`, ...; `COMMAND_WORDS` in `bench.py`) that the candidate also wrote |
| lost, invent | clips with speech that came back empty; clips without speech that came back with text |
| intent, intent= | of the clips whose label is not `disputed` and matches a local intent in the relay's `iris_intents.match`, the share where the candidate's text matches the same intent (by name; `=` also needs the same arguments). The text matched is what the relay would get: the command after the wake phrase when the listener's wake rule fires. A wake or missed-wake clip whose wake the candidate misses counts as wrong. |
| spurious | clips (not `disputed`) whose label matches no local intent but the candidate's text does (an action nobody asked for) |
| wake, name, false wk | the listener's wake rule (`iris-listen --match`) on the label and on the candidate: recall where the label wakes, recall where the label holds the name itself (not a sound-alike), and wakes where the label does not wake |
| p50 s, p95 s, cpu s | wall seconds per clip from request to `TEXT`, and CPU seconds used by the recogniser per clip |

`--intents-dir` chooses the `iris_intents.py` to import (default: this checkout's relay; use
the installed copy to score what is deployed). The wake rule is the listener's own, asked
through `iris-listen --match` (transcripts on stdin, one decision per line; see
[Match mode](../../docs/voice/config/iris-listen.md#match-mode)): `--listen` names the binary
(default `~/.local/bin/iris-listen`, the deployed one; for the rule in this checkout build it
with `cargo build --release -p iris-listen` and pass `target/release/iris-listen`). The mode
loads no model, so scoring needs no recogniser and no environment. `--listen` is also the
binary `decode --model` runs for `--transcribe`.

## Limits

- Silver labels inherit the committee's shared mistakes; report scores on `agree` clips too,
  and confirm a sample by ear before trusting a small difference.
- Pick an odd committee of independent model families, and keep the candidates you compare
  out of it. Two models of one family repeat each other's errors and outvote the rest (two
  Whisper models both write "Thank you." on the same noise, which the matcher reads as the
  `thanks` intent); an even committee ties.
- The saved clips are biased: wake clips were kept because the live recogniser woke on them,
  and missed wakes only when a wake followed. Wake recall on them favours the live model.
- Per-clip decoding does not exercise the listener's VAD, follow windows or session logic;
  the voice-eval harness (a separate tool that replays whole takes through the real listener) covers that.

## Privacy

Clips and transcripts are the owner's voice and room. They stay in the private work
directory on the voice box; a copy taken to a compute host for silver labelling goes to a
private directory there and is deleted after the run. Never put clips, transcripts,
`hyp/`, `silver.jsonl`, `confirm.jsonl` or `score.json` in this repository, the vault, a PR
or a log. The tests use generated silence and hand-written text only.

## Tests

```
python3 -I tools/asr-bench/test_bench.py
```

CI runs it in the `python` job, found by its name. The wake-rule tests use a stub that speaks
the `--match` protocol; to check the real rule as well, build `iris-listen` and run
`IRIS_LISTEN_BIN=<path to iris-listen> python3 -I tools/asr-bench/test_bench.py`.
