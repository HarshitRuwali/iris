# iris-judge

Python (standard library only). Reads the utterances `iris-listen` logs to `ROOM_DIR` that the
wake rule ignored, takes the plain requests among them by a rule, asks a local model whether each
of the others was meant for Iris, and spools the ones that were as judged wake sessions for the relay. Also a benchmark over `judge-cases.jsonl` and a
daily report and housekeeping (`prune`: disk safety for the room log, log trimming).

- What it does, modes, settings, files and limits: [docs/voice/wake-free.md](../../docs/voice/wake-free.md)
- Installed by `deploy/voice/install.sh judge` as `~/.local/bin/iris-judge`, run by `deploy/voice/iris-judge.service`
- Tests: `python3 -I services/iris-judge/test_iris_judge.py` (run by `tests/run-tests.sh python`)
