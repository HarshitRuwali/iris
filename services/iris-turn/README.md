# iris-turn

`iris-turn`: answers whether a request is finished speaking, for the listener's optional
`TURN` check. It keeps Pipecat's Smart Turn v3.2 model (about 9 MB ONNX) loaded and answers one request
per connection on `$XDG_RUNTIME_DIR/iris-turn.sock`: the last 8 s of audio in, one line
`P <probability>` out. It is one Python file, `iris_turn.py` (numpy and onnxruntime, which the
unit gets from uv at pinned versions), installed as `~/.local/bin/iris-turn` and run by
`iris-turn.service` (`deploy/voice/iris-turn.service`). `iris-turn score <model> <wav>...`
prints the score of saved files.

- How the check works, its settings and why it ships off: [docs/voice/turn.md](../../docs/voice/turn.md)
- Install: `deploy/voice/install.sh turn`, then `deploy/voice/fetch-models.sh smartturn`; the unit
  is enabled by hand.
- Tests: `python3 -I services/iris-turn/tests/test_turn.py`; found by name, so CI runs them with
  `tests/run-tests.sh python`. The feature tests need numpy and skip without it.
- Measuring it on saved audio: `tools/turn-replay/replay.py`.
