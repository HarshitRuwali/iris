# iris-kokoro

The Kokoro speech model (kokoro-multi-lang-v1_0) on [iris-kernels](../iris-kernels/README.md).
`iris-tts --engine native` runs it; see
[docs/voice/config/iris-tts.md](../../docs/voice/config/iris-tts.md) for how to switch it on.

It computes the same network from the same `model.onnx` as ONNX Runtime does. What differs:

- **Vocoder** (nine tenths of the work): its 48 long convolutions run in the frequency domain.
  The normalisation, the style and the snake activation in front of each one are applied while
  its tasks load their input, and the statistics the next normalisation needs come out of the
  same pass, instead of a dozen passes over the data per convolution.
- **Precision:** the vocoder's and the decoder's weights are kept in half precision, which
  halves their memory traffic. Phoneme encoder and prosody stay in single precision, so every
  sound lasts exactly as long as before.
- **Excitation:** the phase of the harmonics is summed in double precision.

Text handling is not here: the engine takes token ids and a style vector.

## Measured

On 2026-12-22, on an 8-core Zen 3 laptop CPU that was busy with other work: from the request to
the finished file through the service's socket, six threads, 24 sentences as long as real
replies, both engines in turn for each one, 244 rounds.

| Rest of the machine | ONNX Runtime, p50 / p95 | Native, p50 / p95 | CPU time per sentence |
|---|---|---|---|
| under 2 busy cores | 474 / 1098 ms | 180 / 336 ms | 3.28 s and 1.08 s |
| 2 to 4 busy cores | 521 / 1530 ms | 194 / 465 ms | 3.73 s and 1.20 s |
| 4 to 8 busy cores | 624 / 1718 ms | 242 / 508 ms | 4.60 s and 1.47 s |
| over 8 busy cores | 953 / 2426 ms | 371 / 887 ms | 6.49 s and 1.87 s |

Both occupy about the same memory. The sound is as close as two runs of the same engine, which
differ because the model adds random noise: every sentence lasts equally long, the log-mel
distance is 0.417 dB between the engines and 0.416 dB between two runs of ONNX Runtime, and a
recogniser understands the same words. Nobody has compared them by ear yet.

## Checking against ONNX Runtime

`examples/kokoro.rs --compare <dir>` speaks with the model's random noise silenced and prints the
signal to error ratio of the durations, the pitch, the energy, the decoder's output and the audio
against reference dumps (raw `f32`) of the original graph.
