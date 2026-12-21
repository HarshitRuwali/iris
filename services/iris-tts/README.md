# iris-tts

Rust speech server: Kokoro through sherpa-onnx, or with `--engine native` on the kernels in
[libs/iris-kokoro](../../libs/iris-kokoro/README.md) (off by default). `iris-tts --serve` keeps
the model loaded and answers one JSON line per request on a private Unix socket, so a reply does
not pay a model load. Without `--serve` it is the one-shot command line the old `iris-spike-tts`
spike had, used by `make-clips.sh`, `smoke-test.sh` and as the relay's fallback.

The program reads no environment variables. `iris-tts --help` prints both command lines.

- Command lines and the socket protocol: [docs/voice/config/iris-tts.md](../../docs/voice/config/iris-tts.md)
- Where it sits in the loop: [docs/voice/pieces.md](../../docs/voice/pieces.md)
