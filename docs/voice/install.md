# Hermes setup and install

## Hermes configuration

The relay talks to Hermes, so Hermes needs:

- the API server on `127.0.0.1:8642` (`HERMES_API`), with `API_SERVER_KEY` in
  `~/.hermes/.env`;
- the `a2a` toolset in `platform_toolsets.api_server`, so a voice run can reach Argus over
  A2A (`docs/history/fleet-reshape.md` records the need; `[hermes-api-server, a2a]` is what was
  set by hand on the box). Nothing in this repo sets or checks it, and `install.sh`
  leaves the Hermes config alone. The Spotify toolset is enabled the same way, see
  [Music](music.md#music);
- the `t3code` MCP server (`mcp_servers.t3code`, OAuth) when coding work asked for by
  voice should start a T3 Code thread; the sign-in, its renewal and the `t3-code` skill are
  in `docs/hermes-t3code.md`;
- the `matrix-outbox` plugin enabled (`hermes plugins enable matrix-outbox`, then restart
  `hermes-gateway`), so every Matrix post goes through the gateway's live session, see
  [Matrix sends](matrix-sends.md#matrix-sends);
- the voice notes room id in both `MATRIX_ALLOWED_ROOMS` and
  `MATRIX_FREE_RESPONSE_ROOMS` in `~/.hermes/.env` (comma separated), then restart
  `hermes-gateway`.

## Install

On the box, from a checkout of this repo (needs a Rust toolchain on the box):

1. `deploy/voice/install.sh` (`--dry-run` first to see the commands). It builds
   `iris-listen` and `iris-tts`, installs them, the relay, `iris_weather.py`, `iris-morning`, `iris-latency` and `iris-learn`
   to `~/.local/bin/` (with `iris_work.py`), the keywords, hotwords and BPE vocabulary files to `~/.local/share/iris/`,
   the units (including `iris-tts.service`, `iris-morning.service` and its timer, and `iris-learn.service` and
   its timer) to
   `~/.config/systemd/user/`, `iris-lamp` (the desk lamp, see [Lamp](lamp.md#lamp)) and its unit, the
   Hermes skills `iris-background` (`bg_task.py`, `SKILL.md`,
   `NOTICE` and a copy of `iris_work.py`), `t3-code` (`SKILL.md`, see `docs/hermes-t3code.md`)
   and `iris-lamp` (`SKILL.md`) to
   `~/.hermes/skills/<name>/` and this document to
   `~/.hermes/docs/voice-loop.md` (Iris's runbook, written to a temporary file and moved
   into place, so a reader never sees half of it), runs `sync` (a power cut once
   truncated a freshly copied file) and `systemctl --user daemon-reload`. The
   data directory, `voice-samples/` and `wake-misses/` are created private (mode 0700), because they hold
   recordings. It never enables a unit, and starts or restarts nothing unless you pass
   `--restart` (which restarts `iris-lamp` only when it is already running).
2. The speech models: `~/Developer/feasibility/models` holds Parakeet Unified
   (`sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming`, a separate download with
   its sha256 under [Parakeet Unified](wake.md#parakeet-unified); `install.sh` warns when it is
   missing, prints the commands, and stops if the unit's `BPE_VOCAB` file is not committed),
   Parakeet TDT v3 (`sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`, kept for the rollback) and
   Kokoro (`kokoro-multi-lang-v1_0`), which came from the A4-S2 feasibility download, and
   the keyword spotter
   `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`, which is a separate download from the
   official sherpa-onnx release (commands and sha256 under
   [The keyword spotter](wake.md#the-keyword-spotter); `install.sh` warns when the directory is
   missing and prints the same commands, and `iris-listen` will not start without it). The
   old `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01` is no longer used. The voice activity model is a separate
   file (`VAD_MODEL` in the unit): `curl -L -o ~/Developer/feasibility/models/silero_vad.onnx
   https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx`.
   `install.sh` warns when it is missing, and `iris-listen` will not start without it.
   The Kokoro binary is `~/.local/bin/iris-tts`, built from `services/iris-tts` by
   `install.sh`. `iris-tts.service` keeps the Kokoro model loaded (`IRIS_TTS_MODEL` in the
   unit); `install.sh` warns when that directory is missing, because `iris-tts` exits at
   start without it and systemd keeps retrying. Point the units elsewhere with
   `systemctl --user edit` (`M` for the listener, `IRIS_TTS_MODEL` for `iris-tts`; the
   relay's `IRIS_TTS_MODEL` and `IRIS_TTS_BIN` matter only for its fallback).
3. `deploy/voice/make-clips.sh <tts-bin> <kokoro-model-dir>` (`<tts-bin>` is
   `~/.local/bin/iris-tts`, in its one-shot form) renders the acknowledgement
   clips (`ack/`, played after a bare wake), the "on it" clips (`working/`, played
   when a run is still working after 3.5 s) and one clip per kind of tool (`progress/`,
   played when a run starts its first tool of that kind); the last two play only with
   `IRIS_WAIT_CLIPS=1`. It replaces the old clips only
   if every clip rendered. Needs `ffmpeg`.
4. `deploy/voice/create-voice-notes-room.py` is a dry run; add `--apply` to create the
   encrypted private room as @iris, invite the first `MATRIX_ALLOWED_USERS` entry (or
   `--invite`), and save the room id to `~/.local/share/iris/voice-notes-room`. Then add
   the id to Hermes as described above.
5. `systemctl --user enable --now iris-tts iris-listen iris-voice-relay` starts the three
   services (once). `install.sh` installs `iris-tts.service` but never enables it, so this
   is the step that does. To upgrade later, run `deploy/voice/install.sh --restart`, which
   restarts the three services once. The Soloist units are enabled separately, see
   [Music](music.md#music). Never restart `iris-listen` twice in a row: the EMEET firmware hangs on
   rapid stream open/close.
6. Check: `systemctl --user status iris-tts iris-listen iris-voice-relay`, and
   `deploy/voice/smoke-test.sh <tts-bin> <kokoro-model-dir>` after every listener change.
   It covers the wiring in `main.rs` that the unit tests in `lib.rs` cannot reach.
