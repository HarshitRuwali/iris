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

## Checking against ONNX Runtime

`examples/kokoro.rs --compare <dir>` speaks with the model's random noise silenced and prints the
signal to error ratio of the durations, the pitch, the energy, the decoder's output and the audio
against reference dumps (raw `f32`) of the original graph.
