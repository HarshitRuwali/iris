# iris-scenarios

Black-box scenarios for the voice relay. The relay's own tests load its Python module and patch
its insides, so they cannot drive another implementation. This crate runs a relay as a process in
a sandbox, feeds it what the listener, the agent gateway and the fast tier would, records
everything it does, and compares that with a transcript recorded from the Python relay. The same
scenarios run against the Rust relay (`cargo test -p iris-relay-live`): a scenario states behaviour,
not an implementation.

- **The sandbox** (`sandbox`): a temporary home with the data, spool, background-job, runtime and
  command directories. The relay gets an environment built from nothing, with every variable it
  reads set, every path inside the sandbox and every address `127.0.0.1` on a port of the
  sandbox's own fakes. The directory is removed when the sandbox is dropped, also on failure.
- **The fakes**: the agent gateway (`gateway`: runs, streamed events, statuses, failures, a slow
  start, an approval the run waits for), the fast tier (`fast`: streamed chat completions, errors,
  delays), the speech and voiceprint sockets (`sockets`), the control-file side of the listener
  (`watch`), and one shim per command the relay runs (`shim`: `pw-play`, `soloist`, `playerctl`,
  `iris-lamp`, `iris-matrix-send`, the synthesiser, `hermes`, `iris-listen`, `python3`), each
  answering from the scenario's script. The two HTTP fakes sit on `std::net::TcpListener` (see
  `http` for why no HTTP crate is used).
- **The relay** (`relay`): started from a command template (default: the Python relay with
  `python3 -I -B`), ready at its `relay up, ` journal line, stopped with SIGTERM, and a failure of
  the scenario when it crashed, did not exit within five seconds, or ended some other way.
- **The record** (`recorder`, `normalise`, `transcript`): one ordered record of every effect, on
  named lanes (`matrix`, `audio`, `tts`, `cmd`, `gateway:<run>`, `fast`, `voiceprint`, `ctl:<file>`,
  `journal`, `fs`). The rules that make it repeatable are in one module, `normalise`. The expected
  transcript is compared lane by lane: the order within a lane counts, the order between lanes does
  not (the relay's threads race), and the journal is compared as sorted lines, each as often as it was
  written.
- **The scenarios** (`scenarios/<name>.json`, run by `runner`): setup, timed steps, and the
  expected transcript. The format is documented in `src/scenario.rs`.

Run them from the repository root:

    cargo test -p iris-scenarios                  # every scenario against the Python relay
    cargo build -p iris-scenarios
    target/debug/iris-scenarios run               # the same, with diffs; names pick scenarios
    target/debug/iris-scenarios run --repeat 20   # shows a scenario is deterministic
    target/debug/iris-scenarios run --relay-cmd 'python3 -I -B path/to/relay.py'
    target/debug/iris-scenarios record NAME       # write NAME's transcript from the relay under test
    target/debug/iris-scenarios list

Other options: `--jobs N` (scenarios at once; also `IRIS_SCENARIOS_JOBS`), `--dir DIR` (also
`IRIS_SCENARIOS_DIR`), `--trace` (the effects in arrival order, also shown for a failure) and
`--skip-slow`. `IRIS_RELAY_CMD` sets the relay command when `--relay-cmd` is not given.

`record` is for the reference relay, once; read the result before keeping it. A change to the
relay's behaviour updates the scenario that covers it in the same change.

The guide to the scenarios, to recording them and to the rules: [docs/voice/development.md](../../docs/voice/development.md#the-relay-scenarios).
