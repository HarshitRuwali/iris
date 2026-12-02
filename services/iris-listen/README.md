# iris-listen

Rust listener. Reads the mic stream, transcribes every utterance with Parakeet (sherpa-onnx),
recognises the wake phrase ("Iris", or "Friday" at the start of an utterance) and short media
commands that need none, writes finished sessions to the spool directory, plays acknowledgement
clips, detects barge-in on her name or a stop word, and closes a capture early on a complete
small command.

`data/` holds the keywords, the hotwords and the BPE vocabularies the listener reads at start.

- Wake detection: [docs/voice/wake.md](../../docs/voice/wake.md)
- Environment variables: [docs/voice/config/iris-listen.md](../../docs/voice/config/iris-listen.md)
- Early close: [docs/voice/data-flow.md](../../docs/voice/data-flow.md#early-close)
