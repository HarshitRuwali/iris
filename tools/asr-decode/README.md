# asr-decode

Our own decoder for the Parakeet Unified (RNN-T) model the voice loop already uses: the same
encoder, prediction network and joiner ONNX files that sherpa-onnx loads, driven by a search we
control. It speaks the listener's `--transcribe` protocol, so `tools/asr-bench` scores it like any
other recogniser. Nothing here is wired into the live listener; see "Using it from the listener".

## What it adds

Each piece is a switch on `transcribe.py`; with none of them on it is a plain greedy decode.

| Piece | Switch | What it does |
|---|---|---|
| Multi-symbol beam search | `--beam N`, `--max-sym N` | Time-synchronous RNN-T search that may emit several tokens in one frame and merges hypotheses with equal tokens. |
| Context biasing | `--hotwords FILE`, `--bias-boost`, `BIAS` request line | An Aho-Corasick tree over the BPE tokens of a word list. A matched token earns its word's boost, a broken partial match gives it back. The file takes sherpa's format (`word :boost` lines); a request can add words of its own. |
| Language-model fusion | `--lm FILE --lm-weight W` (`--lm-alpha`, `--lm-norm`, `--tok-bonus`) | A token n-gram built by `build_lm.py`, a mix of a domain model and a generic prior, added to the acoustic score of each emitted token. |
| Confidence and N-best | `--nbest N` | Extra lines before `TEXT`: `CONF <beam posterior> <mean token probability>` and one `NBEST <rank> <score> <text>` per further hypothesis. The bench skips them. |
| Speed-ups | `--blank-skip P`, `--margin M`, `--threads N`, `--no-spin` | Skip the search in frames where the blank is near certain, drop in-frame expansions far below the best path, and size or quiet the onnxruntime thread pool. |

`--log FILE` appends one JSON line per request (confidence, N-best, seconds).

## Run it

```
uv run --with onnxruntime --with numpy python tools/asr-decode/transcribe.py \
    --model <parakeet unified int8 dir> --bpe-vocab <bpe.vocab> \
    --hotwords <hotwords file> --beam 1 --max-sym 3 --blank-skip 0.98 --margin 6
```

Score it with the bench by giving the same command after `--`:

```
python3 -I tools/asr-bench/bench.py decode --out <private dir> --name own -- <command above>
```

`sweep.py` runs many settings over the bench clips from cached encoder outputs (the encoder is the
slow part and does not depend on the search); `--help` lists its flags. Its `secs` column is the
search time only.

## Language model

```
uv run --with numpy --with pyarrow python tools/asr-decode/build_lm.py --model <dir> --out lm.pkl \
    --massive <MASSIVE en-US parquet> --generic <text parquet or file>
```

The domain side is the repository's own phrases (`libs/iris-intents/tests/fixtures/cases.json`
matching groups, `REFERENCE` in `services/iris-voice-relay/iris_intents.py`, the lamp looks and
party modes, timer phrases) with the wake name in front, plus the public MASSIVE en-US assistant
utterances. The generic side is any public English text. Saved room audio, the speech corpus and the
bench clips and their transcripts are never inputs. Tokens are case-folded and punctuation pieces
are neutral, so the model's cased, punctuated output maps onto the lower-case n-gram.

## Tests

```
uv run --with numpy python -I tools/asr-decode/test_decoder.py
```

Model-free: BPE segmentation, the bias tree, the n-gram and the feature extractor. The search itself
is checked by running the bench with a real model.

## Using it from the listener

The listener already talks to a recogniser process through the `--transcribe` protocol (one byte
count line, raw 16 kHz s16le PCM, one `TEXT` line back). It could start `transcribe.py` once at
boot and keep it warm, with the retry on an empty decode already inside the script. A port into the
Rust listener would use the `ort` crate for the three sessions, a 128-bin log-mel front end (the
numpy code in `decoder.py` is the reference), and the same search and bias tree, which are about two
hundred lines.
