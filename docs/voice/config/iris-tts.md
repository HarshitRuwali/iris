# iris-tts

`iris-tts --help` prints both command lines:

- **Serve:** `iris-tts --serve <socket-path> <model-dir> [--speaker N] [--threads N]`
  (defaults: speaker 21, 2 threads; `--threads` is 1 to 64). It loads the Kokoro model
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

**Reply cache and warm list (off by default).** These two environment variables are the only
ones the program reads; both apply to serve mode.

| Variable | Default | Effect |
|---|---|---|
| `IRIS_TTS_CACHE` | `0` (off) | Keep the audio of the last `N` replies (0 to 256; anything else stops the server at start) of at most 120 characters in memory. A request with the same text, speaker and speed is written from that audio in milliseconds instead of being synthesised. |
| `IRIS_TTS_WARM` | unset | With the cache on, a file of replies (one per line, `#` comments) to synthesise after the start and keep for good, outside the `N`. A file that cannot be read is logged and ignored. |

Synthesis is most of the time to first sound of a local command, and some of those replies are
fixed sentences. Only a sentence that was said before, or is on the warm list, gains. A kept
reply is the same recording every time, while each new synthesis of a sentence sounds slightly
different. Nothing is kept on disk, so a restart starts again. The socket
opens as before; the warm list is made one reply at a time while no client is waiting, so a
request that arrives meanwhile waits for at most the reply being made. Making the list uses
the synthesis threads for that long after each start, and the journal says `warm done` at the
end. The startup line carries `cache=N` and a reply from the cache logs `synth_s=0.00`.

`install.sh tts` puts the shipped list (`services/iris-tts/warm.txt`, fixed replies of the
voice relay) at `~/.local/share/iris/tts-warm.txt`. Turn both on with
`systemctl --user edit iris-tts`:

```ini
[Service]
Environment=IRIS_TTS_CACHE=64
Environment=IRIS_TTS_WARM=%h/.local/share/iris/tts-warm.txt
```

They take effect at the next start of `iris-tts.service`; remove the lines to turn them off.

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
