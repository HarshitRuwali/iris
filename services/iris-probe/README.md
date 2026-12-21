# iris-probe

`iris-probe run [--suite PATH] [--only ID]... [--driver matrix|voice] [--post] [--dry-run]`,
`iris-probe check` and `iris-probe history [-n N]`: asks Iris the questions of a suite the way a
person does (as a dedicated Matrix account, or as a silent test session in the voice spool), judges
the answers, remembers each run and posts a short scorecard to Matrix through the matrix-outbox
socket. `iris-probe --help` prints the options and the environment.

Exit status: 0 every case passed, 1 a case failed or a check did not hold, 2 usage or
configuration error. It never prints or logs the access token.

| File | Job |
|---|---|
| `src/suite.rs` | The suite (TOML) and its defaults. |
| `src/matrix.rs` | The Matrix driver: the credentials file, `/sync`, replays, edits, the end of a case. |
| `src/voice.rs` | The voice driver: the test session in the spool and the relay's journal lines. |
| `src/eval.rs` | Judging a case: `must`, `must_not`, first reply, noise, `expect_later`, `local`. |
| `src/history.rs` | The run history and the comparison with the last run. |
| `src/scorecard.rs` | The scorecard text, capped at 600 characters. |
| `suites/example.toml`, `suites/smoke.toml` | A generic example suite and a three-case smoke suite. |

`cargo test -p iris-probe` runs the crate's tests against fixtures, a temporary spool and a local fake
homeserver; nothing touches the live room or spool. `deploy/voice/install.sh probe` builds and installs
the command with its service and timer.

- Setup, the suite format and reading the scorecard: [docs/voice/probe.md](../../docs/voice/probe.md)
