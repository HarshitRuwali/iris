# iris-tts

The program reads no environment variables. `iris-tts --help` prints both command lines:

- **Serve:** `iris-tts --serve <socket-path> <model-dir> [--speaker N] [--threads N]
  [--engine sherpa|native]` (defaults: speaker 21, 2 threads, engine sherpa; `--threads` is
  1 to 64). It loads the Kokoro model
  once, warms it up, then listens on a Unix socket created with mode 0600. The socket
  appears only when the model is loaded and warm, about two seconds after the start, so the
  relay uses its fallback until then. A socket file left by a dead server is replaced; a
  live socket, or a path that is not a socket, is never overwritten and the server exits.
  It serves one connection at a time and drops a client that is silent for 10 s. This is
  what `iris-tts.service` runs. The unit's `IRIS_TTS_MODEL` is a systemd variable that its
  `ExecStart` expands; override it with `systemctl --user edit iris-tts`.
- **One shot:** `iris-tts <model-dir> <out.wav> <speaker-id> <threads> <text...>` loads the
  model, speaks the words of `<text>` (joined with spaces) once and writes the WAV. It is
  the interface of the old `iris-spike-tts` spike, which generated twice to time a warm
  model; this one generates once. `make-clips.sh`, `smoke-test.sh` and the relay's fallback
  call it.

## Engines

`--engine` picks what computes the model in serve mode. The text front end, the voices, the
shortening of pauses and the WAV format are the same for both.

| Engine | What it is |
|---|---|
| `sherpa` (default) | sherpa-onnx with ONNX Runtime. Runs any Kokoro model it supports, `model.int8.onnx` first when it is there. |
| `native` | `libs/iris-kokoro`: the same network and the same weights, read from `model.onnx`, on hand-written AVX2 kernels. Needs a CPU with AVX2, FMA and F16C and kokoro-multi-lang-v1_0. |

When `native` cannot load (another CPU, another model), the server says so in its log
(`engine=native failed, using sherpa: ...`) and goes on with `sherpa`. To switch the service:

```bash
systemctl --user edit iris-tts     # add: [Service] / Environment=IRIS_TTS_ENGINE=native
systemctl --user restart iris-tts
journalctl --user -u iris-tts -n 4 # "engine=native" in the model line
```

`systemctl --user revert iris-tts` and a restart go back. One-shot mode always uses `sherpa`.

### Keep it in memory

A server that waits for an hour between replies is the first thing a machine short of memory
swaps out, and then the next reply waits for half a gigabyte to come back from the disk: seconds
instead of a fraction of one, with either engine. `systemctl --user status iris-tts` shows it
(`swap:` on the `Memory:` line). To rule it out, add a line to the same drop-in:

```ini
[Service]
MemorySwapMax=0
```

It costs what the server occupies, about 550 MB that other programs can no longer push out.

### How they compare

The two engines do not produce equal samples: the model adds random breath noise, so no two
runs of either engine do. With that noise silenced they agree to about 65 dB. How they were
compared, and the measured times, are in [libs/iris-kokoro](../../../libs/iris-kokoro/README.md).

## Protocol

The protocol is one connection, one JSON request line, one JSON reply line, then the
connection closes. A request is at most 64 KiB, including the newline.

| Request field | Required | Rule |
|---|---|---|
| `text` | yes | A string that is not blank, has no NUL character and is at most 4000 characters. |
| `out` | yes | An absolute path to a file whose directory exists. The WAV is written to a hidden temporary file beside it and renamed, so a reader never sees half of it. |
| `speaker` | no | A whole number from 0 to the model's speaker count minus 1. Default: the server's `--speaker`. |
| `speed` | no | A number from 0.5 to 2.0. Default: 1.0. |

`null` counts as absent for the optional fields, and unknown fields are ignored. The reply
is `{"ok":true,"audio_s":2.10,"synth_s":0.41}` (length of the WAV and time spent making it,
in seconds) or `{"ok":false,"error":"..."}`. Error messages are fixed strings that never
repeat the request. The server's journal (`journalctl --user -u iris-tts`) has one line per
request with the length of the text and the timings, never the text. The protocol and the
socket handler are unit tested against a fake engine by `cargo test -p iris-tts`; the
end-to-end test in `services/iris-tts/tests/serve.rs` runs only when `IRIS_TTS_TEST_MODEL`
names a Kokoro model directory, and says so when it skips.
