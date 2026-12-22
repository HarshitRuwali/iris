# iris-parakeet

The Parakeet Unified recogniser (0.6B, int8) with its encoder on an integrated GPU. The listener
runs it with `ASR_ENGINE=gpu`; see
[docs/voice/config/iris-listen.md](../../docs/voice/config/iris-listen.md).

It reads the files sherpa-onnx uses (`encoder.int8.onnx`, `decoder.int8.onnx`,
`joiner.int8.onnx`, `tokens.txt`) and takes the same hotword file and vocabulary.

| Module | What it does |
|---|---|
| `features` | Log-mel features as kaldi-native-fbank makes them, eight frames per FFT. |
| `encoder` | The subsampling convolutions, 24 conformer layers and the joiner's projection, as about 370 dispatches of the shaders in `shaders/`. |
| `search` | Prediction network, joiner and greedy search on one CPU core. |
| `hotwords` | The bonus for words the listener waits for, with the habits of sherpa-onnx it was tuned with. |
| `gpu` | The small part of Vulkan this needs, loaded at run time through `ash`. |
| `awake` | Keeps the GPU's clock up while an utterance is about to end. |

The shaders are WGSL. `build.rs` compiles them to SPIR-V with `naga`, so building needs no
shader tools.

## Why it is fast

- **Weights stay bytes.** 604 MB are read once per clip, whatever its length up to about ten
  seconds: workgroups that share weights run next to each other and find them in the GPU's cache.
  Reading them is what limits short clips.
- **Half precision, packed.** 32 multiply-adds are 16 instructions; sums move to single
  precision every 128 products. The activations are the same for all lanes of a wave and live in
  scalar registers.
- **Activations are not rounded to bytes** as in the quantised graph, so the result is closer to
  what the weights say, not further away.
- **The GPU is woken in time.** An idle integrated GPU runs at a tenth of its clock and needs
  about 200 ms of work to speed up. `Recogniser::wake` gives it that notice; the listener calls
  it in the silence that ends an utterance.
- **Jobs stay short.** The kernel resets a GPU queue whose job runs for longer than two
  seconds. The work of a clip is cut into jobs of about 30 ms at full clock, so a long clip on a
  slow clock stays far from that limit.

## Needs

A Vulkan 1.2 GPU with half-precision and 8-bit arithmetic and 16-bit storage, and access to its
render node; a CPU with AVX2, FMA and F16C. About 750 MB of GPU memory, which on an integrated
GPU is system memory. Clips up to one minute; longer ones go to sherpa-onnx. On a desktop, access
usually comes from the login on the seat (`getfacl /dev/dri/renderD128`): a user service that
starts without one cannot open the GPU and the listener falls back to sherpa-onnx.

## Checking and timing

```bash
cargo test --release -p iris-parakeet   # every shader against its definition; needs the GPU
cargo run --release -p iris-parakeet --example encoder -- <encoder.int8.onnx> <features.f32> <reference dir>
tools/asr-bench/bench.py decode --out <dir> --name gpu -- target/release/examples/transcribe <model dir>
```

The shader tests also run on Mesa's software Vulkan (`VK_DRIVER_FILES=.../lvp_icd.json`), which is
an independent implementation to check them against.

`encoder` compares the parts of the first two layers and the whole encoder with reference dumps,
and prints the time the GPU spends per kind of work. `transcribe` speaks the protocol of
`iris-listen --transcribe`.

## Measured

On 2026-12-22, on an 8-core Zen 3 laptop CPU with a Vega 8 integrated GPU that was busy with
other work: room clips of 3.9 seconds on average, announced 0.4 s ahead as the listener does,
both engines in turn for each clip, 176 rounds.

| Rest of the machine | sherpa-onnx, p50 / p95 | GPU, p50 / p95 | CPU time per clip |
|---|---|---|---|
| under 2 busy cores | 232 / 755 ms | 58 / 201 ms | 1.19 s and 0.008 s |
| 2 to 4 busy cores | 279 / 690 ms | 73 / 169 ms | 1.43 s and 0.009 s |
| 4 to 8 busy cores | 260 / 631 ms | 70 / 128 ms | 1.28 s and 0.010 s |

Without the announcement a decode takes about twice as long. The process occupies about 80 MB
and 742 MB of GPU memory, instead of 1.2 GB.

## How close it is to sherpa-onnx

`tools/asr-bench` on 396 room clips, 92 of them without speech, with a fine-tuned copy of the
model and a hotword score of 1. The last row is a control: sherpa-onnx once more, after noise of
one bit was added to the audio, which nobody can hear.

| Engine | WER | Lost speech | Text without speech | False wakes | Wakes heard | Names heard |
|---|---|---|---|---|---|---|
| sherpa-onnx | 0.260 | 9 | 49 | 14 | 0.944 | 0.963 |
| GPU | 0.263 | 9 | 57 | 15 | 0.972 | 1.000 |
| sherpa-onnx, one bit of noise | 0.262 | 12 | 50 | 14 | 0.972 | 1.000 |

- **Words.** On clear speech both give the same text. On unclear speech from across a room they
  often choose different words, and neither is right more often. sherpa-onnx does that with
  itself: the bit of noise changes its words in every third or fourth clip of that bench. So
  compare scores over many clips, not transcripts one by one.
- **Text without speech.** The GPU engine writes something down more readily, because it leaves
  out a rounding: the shipped graph rounds every activation to eight bits. The same graph without
  that, run by ONNX Runtime, finds text in the same clips as this engine (91 of the 92, before an
  empty result is tried once more). With the original model and a hotword score of 4 the lean
  shows on both sides: text in 55 clips without speech instead of 50, and 15 utterances lost
  instead of 22.
- **Numbers.** Against the graph without that rounding, what leaves the GPU agrees to 60 dB. The
  shipped graph is 21 dB away from it.
