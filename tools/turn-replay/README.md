# turn-replay

Measures the semantic end-of-turn check (`TURN`, see [docs/voice/turn.md](../../docs/voice/turn.md))
on saved voice audio: how much earlier requests would close than with the fixed timers, how many it
would cut in the middle, and how long the scorer takes. It replays the captures through the
listener's own pause detection (Silero VAD, 100 ms chunks) and the Smart Turn model.

```
replay.py collect <dir>... --model smart-turn-v3.2-cpu.onnx --vad-model silero_vad.onnx --out <file>
replay.py analyse <file> [--index <index.jsonl or notes dir>] [--intents-dir <relay dir>] --grid
replay.py latency <dir> --model smart-turn-v3.2-cpu.onnx
```

`collect` needs numpy, onnxruntime and sherpa-onnx (run it with uv, for example
`uv run --no-project --with numpy --with onnxruntime --with sherpa-onnx python -I tools/turn-replay/replay.py ...`);
`analyse` is standard library only. Each subcommand's `--help` lists its flags. The inputs are the
listener's saved captures (`<ms>-wake.wav`, `<ms>-command.wav`) or the relay's saved sessions
(`<ms>.wav`, with `--sessions`). The `collect` output holds numbers only, no audio and no text; keep it
outside the repository. Audio never leaves the machine.

Tests: `python3 -I tools/turn-replay/test_replay.py`.
