# iris-tts

Rust speech server: Kokoro through sherpa-onnx. `iris-tts --serve` keeps the model loaded and
answers one JSON line per request on a private Unix socket, so a reply does not pay a model
load. Without `--serve` it is the one-shot command line the old `iris-spike-tts` spike had,
used by `make-clips.sh`, `smoke-test.sh` and as the relay's fallback.

The environment variables are `IRIS_TTS_CACHE` (the reply cache) and `IRIS_TTS_WARM` (replies to
make ready after a start, such as `warm.txt`); both are off by default.
`iris-tts --help` prints both command lines.

- Command lines and the socket protocol: [docs/voice/config/iris-tts.md](../../docs/voice/config/iris-tts.md)
- Where it sits in the loop: [docs/voice/pieces.md](../../docs/voice/pieces.md)
