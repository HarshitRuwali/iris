# Hermes setup and install

## The agent behind the relay

The relay speaks one runs API (`POST /v1/runs`, `GET /v1/runs/<id>/events`,
`POST /v1/runs/<id>/stop`, `GET /v1/runs/<id>`, `POST /v1/runs/<id>/approval`). Hermes
serves it, and so does `iris-claude-runs`, a second backend that runs the same requests on
the Claude Agent SDK. Which one the relay uses is one setting, `IRIS_AGENT` (`hermes` or
`claude`), put in `~/.config/iris/env` or a `systemctl --user edit iris-voice-relay`
drop-in; unset it to go back. The wire format the relay reads, the install and the rollback
are in [the service's README](../../services/iris-claude-runs/README.md) and
[its contract](../../services/iris-claude-runs/CONTRACT.md). The rest of these pages say
"Hermes" where either backend answers.

## Hermes configuration

The relay talks to Hermes, so Hermes needs:

- the API server on `127.0.0.1:8642` (`HERMES_API`), with `API_SERVER_KEY` in
  `~/.hermes/.env`;
- the `a2a` toolset in `platform_toolsets.api_server`, so a voice run can reach Argus over
  A2A (`[hermes-api-server, a2a]` is what was set by hand on the box). Nothing in this repo sets or checks it, and `install.sh`
  leaves the Hermes config alone. The Spotify toolset is enabled the same way, see
  [Music](music.md#music);
- the `t3code` MCP server (`mcp_servers.t3code`, OAuth) when coding work asked for by
  voice should start a T3 Code thread; the sign-in, its renewal and the `t3-code` skill are
  in `docs/hermes-t3code.md`;
- the `t3-status` skill and the `t3-digest` timer for "where are we on <project>" questions,
  answered from a file refreshed every five minutes (`hermes/jobs/t3-digest/README.md`);
  `install.sh hermes-skills` and `install.sh t3-digest` install them, and the timer is enabled by hand;
- the `iris-google` skill, which answers calendar questions and adds a Google Task to every
  "remind me" reminder through the `iris-google` command once an account is signed in
  (`skills/iris-setup-google`); Gmail reads stay with `iris-mail`; the Hermes `google-workspace`
  skill should be in `skills.disabled`, since it uses the REST path Google stops allowing for
  AI agents from 2027-02-01;
- the `matrix-outbox` plugin enabled (`hermes plugins enable matrix-outbox`, then restart
  `hermes-gateway`), so every Matrix post goes through the gateway's live session, see
  [Matrix sends](matrix-sends.md#matrix-sends);
- the voice notes room id in both `MATRIX_ALLOWED_ROOMS` and
  `MATRIX_FREE_RESPONSE_ROOMS` in `~/.hermes/.env` (comma separated), then restart
  `hermes-gateway`.

## Install

On the box, from a checkout of this repo (needs a Rust toolchain on the box):

1. `deploy/voice/install.sh --list` names the components (the listener, the speech server,
   the relay, the lamp, memory, weekly learning, Soloist, the Hermes skills and plugins, the T3 helpers, the T3 digest, presence, notifications and
   Iris's runbook), and `deploy/voice/install.sh --dry-run all` prints every command a full
   install would run, with the destination of each file. Then `deploy/voice/install.sh all`
   installs everything, or, for one part, `deploy/voice/install.sh lamp` (several can be named together).
   Each
   component is one drop-in in `deploy/voice/components/`, the one place that says what it
   installs. A run builds only the Rust packages the chosen components need (a Rust
   toolchain on the box), copies a file only when it differs from the installed one (one
   `installed` or `unchanged` line per file; the runbook is written to a temporary file and
   moved into place, so a reader never sees half of it), and runs `sync` (a power cut once
   truncated a freshly copied file) and `systemctl --user daemon-reload` when anything
   changed. The data directory, `voice-samples/` and `wake-misses/` are created private (mode
   0700), because they hold recordings. Hermes files go under `$HERMES_HOME` (default
   `~/.hermes`), among them this document, joined with the pages it links, as
   `~/.hermes/docs/voice-loop.md` (Iris's runbook). It never enables a unit, and starts or restarts nothing unless you pass
   `--restart`, which restarts only the services of the chosen components whose files changed
   in that run (`iris-lamp`, `iris-corpus`, `iris-voiceprint` and `iris-turn` only when they are already
   running). A real run stops unless the checkout is on `master` with a clean tree
   (`--force-branch` overrides that) and records the commit it installed, per component, in
   `~/.local/share/iris/deployed.json`; `deploy/voice/install.sh --check` compares what is
   installed with this checkout and prints `same`, `differs` or `missing` per file, without
   writing anything. `--build-only` runs the pre-install checks and the one cargo build and stops:
   nothing is installed, recorded or restarted, so a later `--dry-run` compares the new binaries
   (`iris-autodeploy` builds first for that reason; it does not combine with `--restart`,
   `--dry-run`, `--list` or `--check`). Hermes plugins are only copied: enabling one is a manual step (see
   [Matrix sends](matrix-sends.md#matrix-sends) and [Work room](work-room.md#work-room)).
2. The speech models: `deploy/voice/fetch-models.sh` downloads them, checks each against
   its sha256 and installs it (`--list` shows what is there, `--dry-run` what a run would
   get; the table is `deploy/voice/models.tsv`; `all` adds the extra models: the speaker
   embeddings and the end-of-turn model of the optional [`TURN` check](turn.md)). The rest of this step says what each one
   is. `~/.local/share/iris/models` holds Parakeet Unified
   (`sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming`, a separate download with
   its sha256 under [Parakeet Unified](wake.md#parakeet-unified); `install.sh listen` warns when it is
   missing, prints the commands, and stops if the unit's `BPE_VOCAB` file is not committed),
   Parakeet TDT v3 (`sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`, kept for the rollback) and
   Kokoro (`kokoro-multi-lang-v1_0`), which came from the A4-S2 feasibility download, and
   the keyword spotter
   `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`, which is a separate download from the
   official sherpa-onnx release (commands and sha256 under
   [The keyword spotter](wake.md#the-keyword-spotter); `install.sh listen` warns when the directory is
   missing and prints the same commands, and `iris-listen` will not start without it). The
   old `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01` is no longer used. The voice activity model is a separate
   file (`VAD_MODEL` in the unit): `curl -L -o ~/.local/share/iris/models/silero_vad.onnx
   https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx`.
   `install.sh listen` warns when it is missing, and `iris-listen` will not start without it.
   The Kokoro binary is `~/.local/bin/iris-tts`, built from `services/iris-tts` by
   `install.sh tts`. `iris-tts.service` keeps the Kokoro model loaded (`IRIS_TTS_MODEL` in the
   unit); `install.sh tts` warns when that directory is missing, because `iris-tts` exits at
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
5. The microphone and the speaker are set in `~/.config/iris/env` (`SRC` and `IRIS_SINK`,
   PipeWire node names; the template is `deploy/voice/iris.env.example`). The units are
   user units: `loginctl enable-linger` keeps them running without a login.
   `systemctl --user enable --now iris-tts iris-listen iris-voice-relay` starts the three
   services (once). `install.sh tts` installs `iris-tts.service` but never enables it, so this
   is the step that does. To upgrade later, run `deploy/voice/install.sh --restart all`, which
   restarts the services whose files changed, once each. The Soloist units are enabled separately, see
   [Music](music.md#music). A speakerphone whose mixer reports a bogus dB range (the EMEET
   OfficeCore M0 Plus) goes silent at any volume under 100 % unless `deploy/voice/install.sh speaker`
   has installed its WirePlumber rule and WirePlumber was restarted once
   (`systemctl --user restart wireplumber`; the listener drops and returns by itself within about
   30 s); `iris-deploy-check` warns when it is missing ([Deploy check](deploy-check.md#deploy-check)).
   Never restart `iris-listen` twice in a row: the EMEET firmware hangs on
   rapid stream open/close.
6. Check: `systemctl --user status iris-tts iris-listen iris-voice-relay`, and
   `deploy/voice/smoke-test.sh <tts-bin> <kokoro-model-dir>` after every listener change.
   It covers the wiring in `main.rs` that the unit tests in `lib.rs` cannot reach.
   After every deploy, once the services are up, run `iris-deploy-check` (see
   [Deploy check](deploy-check.md#deploy-check)). To have a merge to `master` deployed by itself
   once CI is green, set up [Auto-deploy](autodeploy.md).
