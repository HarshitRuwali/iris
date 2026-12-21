# iris-judge

Python (standard library only), with a Rust build of the same program in `src/`, installed
beside it and off by default ([The Rust judge](../../docs/voice/wake-free.md#the-rust-judge)).
Reads the utterances `iris-listen` logs to `ROOM_DIR` that the
wake rule ignored, asks a local model whether each was meant for Iris, and spools the ones that
were as judged wake sessions for the relay. Also a benchmark over `judge-cases.jsonl` and a
daily report and housekeeping (`prune`: disk safety for the room log, log trimming).

- What it does, modes, settings, files and limits: [docs/voice/wake-free.md](../../docs/voice/wake-free.md)
- Installed by `deploy/voice/install.sh judge` as `~/.local/bin/iris-judge`, run by `deploy/voice/iris-judge.service`
- Tests: `python3 -I services/iris-judge/test_iris_judge.py` (run by `tests/run-tests.sh python`)
- Rust: `cargo test -p iris-judge`, which includes the comparison with the Python judge
