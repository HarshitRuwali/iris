# The voice loop

Iris at the desk: Harshit speaks, Iris answers out loud and in a Matrix room. It runs
on the box as two systemd user services and uses Hermes as the brain. This is the
working loop that was set up on 2026-10-13/14; the code here is its home in the repo.
`irisd` (the planned long-term voice edge, see `bins/irisd`) is still a stub and will
replace both programs later.

## Pieces

| Piece | Path | Job |
|---|---|---|
| `iris-listen` | `crates/iris-listen` | Rust listener. Reads the mic stream, transcribes every utterance with Parakeet (sherpa-onnx), recognises the wake phrase, writes finished sessions to the spool directory, plays acknowledgement clips, detects barge-in. |
| `iris-voice-relay` | `python/voice-relay/iris_voice_relay.py` | Python relay (stdlib only). Takes sessions from the spool, starts Hermes runs, speaks replies with Kokoro, posts to the Matrix room, handles yes/no questions. |
| units | `deploy/voice/iris-listen.service`, `deploy/voice/iris-voice-relay.service` | systemd user units as installed on the box. |
| keywords | `deploy/voice/keywords-iris.txt` | Keyword spotter keywords. The listener builds the spotter at start and keeps feeding it (see data flow), so the file must exist. |
| installer | `deploy/voice/install.sh` | Builds and installs everything above. |
| clips | `deploy/voice/make-clips.sh` | Regenerates the acknowledgement and "on it" clips. |
| room | `deploy/voice/create-voice-notes-room.py` | Creates the encrypted Matrix room once. |

## Data flow

```
EMEET mic -> pw-record -> iris-listen -> voice-spool/<ms>.wav + <ms>.json
                              |                      |
                              | ack clip (pw-play)   v
                              |             iris-voice-relay -> Hermes /v1/runs (one run per request)
                              |                      |
                              |  .arm / .barge       +-> spoken reply (Kokoro -> pw-play, EMEET speaker)
                              +<---------------------+-> Matrix room "Iris voice notes" (hermes send)
```

1. `pw-record` pipes s16le mono 16 kHz PCM into `iris-listen`.
2. With `WAKE_TEXT=1` (the production setting) every chunk louder than the noise floor
   plus 15 dB starts a capture, which is transcribed. If the transcript starts with a wake
   phrase ("Iris", "Hey Iris" and the spellings Parakeet produces for Harshit's voice), or
   the word "Iris" appears anywhere in it, a session opens; anything else is dropped. As the
   first word his "Iris" is often heard as a common phrase ("I see", "I miss"), mid-sentence
   it comes through, so a sentence that only names her is sent whole and Hermes answers
   `[IGNORE]` if he was talking about her rather than to her. The keyword spotter is not switched off: every
   chunk that does not start such a capture still feeds it, and a keyword hit starts a
   capture tagged `HEARD`, which is transcribed and routed the same way. A bare wake phrase
   plays a short acknowledgement clip and waits for the command.
3. Follow-up utterances join the session until `FOLLOW_S` of silence. Then the session
   is written to the spool.
4. The relay takes the session and starts a Hermes run at once (`POST /v1/runs`, its own
   session `iris-voice-<ms>`), in parallel with runs still going (up to 4; more wait for
   a slot). Each run gets the recent conversation as `conversation_history` and the
   list of other requests in flight.
5. Replies are spoken one at a time, in request order. A later reply waits for an earlier
   request only while that request is younger than 20 s, counted from when it started;
   after that it is spoken without waiting. Every reply is also posted to the room, with
   his words and the recording.
6. The relay touches `.arm` while Iris speaks and right after, and each time a run's event
   stream has been silent for a second, so he can talk without the wake word for `ARM_S`
   after the last touch. That same one-second silence starts the "on it" clip, once per
   run, when the run is 6 s old.

## The spool directory

`SPOOL_DIR` (production: `~/.local/share/iris/voice-spool`) is the protocol between the
two programs.

| File | Written by | Meaning |
|---|---|---|
| `<ms>.wav` | listener | The session's audio. Written first. |
| `<ms>.json` | listener | `{"text": ..., "audio": "<ms>.wav"}`. Written via `.<ms>.json.tmp` and a rename, so the relay never sees a half-written session. A person testing the relay may add `"test": true`: that run is silent, uses its own session and is never posted. |
| `.arm` | relay | "Take the next utterance without the wake word." The listener deletes it and opens the answer window (`ARM_S`). Polled twice a second. |
| `.speaking` | relay | Exists while Iris talks. The listener then watches for barge-in. |
| `.barge` | listener | Real words were heard while `.speaking` existed. The relay stops talking and deletes it. |

The relay moves each processed session (`.wav` and `.json`) to `voice-notes/` and clears
stale `.speaking` and `.barge` files at start (a power cut can leave them).

## Configuration

### iris-listen

Arguments: `<kws-dir> <keywords.txt> <parakeet-dir>`, stdin is the PCM stream. All
settings are environment variables; the production values are in
`deploy/voice/iris-listen.service`. "Set" means present with any value.

| Variable | Default | Meaning |
|---|---|---|
| `WAKE_TEXT` | unset | Wake on the transcript instead of the keyword spotter; utterances without a wake phrase are dropped. Implies `LISTEN_ALL`. |
| `LISTEN_ALL` | unset | Debug: also transcribe any loud sound, no wake word needed. |
| `LEVELS` | unset | Print a per-second sound level line when above the noise floor. |
| `LISTEN_DEBUG` | unset | Print partial barge-in transcripts and spotter timestamps. |
| `WAKE_DEBUG` | unset | Also print the transcript of utterances without a wake phrase. |
| `EMPTY_DIR` | unset | Debug: keep utterances that transcribed to nothing here. |
| `SAVE_DIR` | unset | Keep audio and transcript of every utterance that woke Iris (see "What is kept"). |
| `SPOOL_DIR` | unset | The spool directory. Without it no sessions are written. |
| `ACK_WAV` | unset | A clip, or a directory of clips, played after a bare wake phrase. Needs `ACK_SINK`. |
| `ACK_SINK` | unset | PipeWire sink for the acknowledgement clip. |
| `ACK_DEAF_S` | `0.4` | Seconds the mic ignores sound after the clip ends, so the clip is not taken as a command. |
| `ARM_S` | `15.0` | Answer window, in seconds, after `.arm` is touched. |
| `FOLLOW_S` | `8.0` | Seconds of silence after the last command that end a session. |
| `MAX_UTTERANCE_S` | `30.0` | Longest single utterance. |
| `KWS_THRESHOLD` | `0.25` | Keyword spotter threshold (sherpa-onnx default). |
| `KWS_SCORE` | `1.0` | Keyword spotter boosting score (sherpa-onnx default). |

The unit also sets two shell variables that are not read by the program: `SRC` (the
PipeWire source `pw-record` captures) and `M` (the model directory, `~/feasibility/models`
today). Override either with `systemctl --user edit iris-listen`.

Event lines (journal). `READY`, `LISTENING` and `EOF` have no timestamp; all others start
with `t=<seconds>`:

| Line | Meaning |
|---|---|
| `READY` | Models loaded, with the spotter threshold and score. |
| `LISTENING` | A capture ended; waiting for the next. |
| `WAKE` | A wake phrase (with `command=...`, or `(waiting for command)` for a bare wake) or a spotter keyword hit (`keyword=...`). |
| `COMMAND` | Speech inside an open session or answer window. |
| `SESSION` | A session written to the spool, or `SESSION empty (wake only)`. |
| `ARMED` | The relay touched `.arm`; the next utterance needs no wake word. |
| `BARGE-IN` | Real words heard while Iris was speaking. |
| `NOTHING after wake` | A spotter capture heard no speech for 4 s. |
| `ignored` | Speech without a wake phrase, dropped (`WAKE_DEBUG` adds the text). |
| `HEARD`, `SPEECH` | An utterance and its text when `WAKE_TEXT` is unset (spotter capture, or `LISTEN_ALL` loud capture). |
| `sound` | The per-second level line (`LEVELS`). |
| `dbg` | Partial barge-in transcripts and spotter timestamps (`LISTEN_DEBUG`). |
| `EOF` | stdin closed. |

### iris-voice-relay

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_DATA_DIR` | `~/.local/share/iris` | State directory: `voice-spool/`, `voice-notes/`, `working/`, `voice-notes-room`. Overriding it also means changing `SPOOL_DIR`, `SAVE_DIR`, `ACK_WAV` and the keywords path in `iris-listen.service` to match, or listener and relay no longer share a spool. |
| `HERMES_API` | `http://127.0.0.1:8642` | Hermes API server base URL. |
| `HERMES_ENV_FILE` | `~/.hermes/.env` | File holding `API_SERVER_KEY`. |
| `HERMES_BIN` | `~/.local/bin/hermes` | The `hermes` CLI, used for `hermes send` to the room. |
| `IRIS_TTS_BIN` | `~/feasibility/target/release/iris-spike-tts` | Kokoro text-to-speech binary. |
| `IRIS_TTS_MODEL` | `~/feasibility/models/kokoro-multi-lang-v1_0` | Kokoro model directory. |
| `IRIS_SINK` | the EMEET analog stereo sink | PipeWire sink replies are played on. |

The API key and the room id are read on first use (at start, in `main`), never at import,
and the key is never printed. Fixed in the code: at most 4 parallel runs, 24 messages of
history per run, a yes/no question lapses as "no" after 120 s, a later reply holds back
for an earlier request only while that request is younger than 20 s.

The background threads survive failures: a failed Matrix post, text-to-speech or player
start is logged and the next one proceeds; a run watcher that errors still frees its slot
(Iris says she lost track of the run) and starts any waiting request; a spool file that
cannot be read is moved to `voice-notes/` as `<name>.json.bad` and reported once.

## The rules Harshit set

- Ask "Yes or no?" only for critical actions: deleting or overwriting data, anything
  hard to undo, restarting or stopping services or hosts, infrastructure, network, DNS,
  firewall or security changes, pushing, merging or deploying code, messages to other
  people, spending money. Routine things (music, volume, timers, lookups, checks,
  notes) just happen. The wording lives in `INSTRUCTIONS` in the relay.
- A natural yes or no counts, full sentences too ("Yes, you may reset the gateway"). Any
  negation wins over a yes: "Yes, but don't restart it" is a no. While a question is
  open only a clear yes or no answers it; anything else is handled as new input, she
  reminds him once, and the question lapses as no after 2 minutes. Run
  `python3 -I python/voice-relay/test_yes_no.py` to check the classifier, and
  `python3 -I python/voice-relay/test_threads.py` to check that the background threads
  survive failures.
- He can talk while she works or speaks. Talking over a reply stops it (barge-in): the
  listener transcribes the first seconds of speech while `.speaking` exists and touches
  `.barge` once there are real words, not filler. His words arrive as the next session.
- The mic stays open, so background audio (TV, a video, lyrics, other people) can reach
  Hermes. When it is clearly not addressed to her the reply is exactly `[IGNORE]`: nothing
  is spoken, and the room gets a one-line note.
- Calls: he mutes the EMEET with its button; the mic then hears silence.
- Never restart the Hermes gateway from a voice run (it kills the run). Ask Argus over A2A.

## Hermes configuration

The relay talks to Hermes, so Hermes needs:

- the API server on `127.0.0.1:8642` (`HERMES_API`), with `API_SERVER_KEY` in
  `~/.hermes/.env`;
- `platform_toolsets.api_server: [hermes-api-server, a2a]` in the Hermes config, so voice
  runs have the API server tools and can reach Argus over A2A;
- the voice notes room id in both `MATRIX_ALLOWED_ROOMS` and
  `MATRIX_FREE_RESPONSE_ROOMS` in `~/.hermes/.env` (comma separated), then restart
  `hermes-gateway`.

## Install

On the box, from a checkout of this repo (needs a Rust toolchain on the box):

1. `deploy/voice/install.sh` (`--dry-run` first to see the commands). It builds
   `iris-listen`, installs it and the relay to `~/.local/bin/`, the keywords file to
   `~/.local/share/iris/`, the units to `~/.config/systemd/user/`, runs `sync` (a power
   cut once truncated a freshly copied file) and `systemctl --user daemon-reload`. The
   data directory and `voice-samples/` are created private (mode 0700), because they hold
   recordings. It starts nothing unless you pass `--restart`.
2. The speech models: `~/feasibility/models` holds the sherpa-onnx keyword spotter
   (`sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01`), Parakeet
   (`sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`) and Kokoro (`kokoro-multi-lang-v1_0`).
   They came from the A4-S2 feasibility download; the Kokoro binary is
   `~/feasibility/target/release/iris-spike-tts`. Point the units elsewhere with
   `systemctl --user edit` (`M` for the listener, `IRIS_TTS_BIN` and `IRIS_TTS_MODEL` for
   the relay).
3. `deploy/voice/make-clips.sh <tts-bin> <kokoro-model-dir>` renders the acknowledgement
   clips (`ack/`, played after a bare wake) and the "on it" clips (`working/`, played
   when a run takes longer than 6 s). It replaces the old clips only if every clip
   rendered. Needs `ffmpeg`.
4. `deploy/voice/create-voice-notes-room.py` is a dry run; add `--apply` to create the
   encrypted private room as @iris, invite the first `MATRIX_ALLOWED_USERS` entry (or
   `--invite`), and save the room id to `~/.local/share/iris/voice-notes-room`. Then add
   the id to Hermes as described above.
5. `systemctl --user enable --now iris-listen iris-voice-relay`. This is the only start
   command. To upgrade later, run `deploy/voice/install.sh --restart`, which restarts both
   services once. Never restart `iris-listen` twice in a row: the EMEET firmware hangs on
   rapid stream open/close.

## What is kept, and where

Under `~/.local/share/iris/`:

| Path | Content | Kept because |
|---|---|---|
| `voice-samples/` | `<ms>-wake.wav` / `<ms>-command.wav` and `index.jsonl` (`file`, `kind`, `text`) for each utterance that woke Iris | Harshit asked to keep them, to train a wake-word model on his voice later. |
| `voice-notes/` | every processed session: `<ms>.wav` and `<ms>.json` | The recording posted to the room; nothing prunes it yet. |
| `voice-spool/` | sessions waiting for the relay, and the control files | Transient. |
| `ack/`, `working/` | the generated clips | Regenerate with `make-clips.sh`. |
| `voice-notes-room` | the room id | Read by the relay. |

Privacy: speech is transcribed on the box. Only utterances that contain a wake phrase are
ever saved (`SAVE_DIR`); everything else is transcribed in memory and dropped, except for
the `EMPTY_DIR` debug switch, which stays unset. A session's text is sent to Hermes and
its audio and transcript go to the encrypted room.

## Troubleshooting

- Status: `systemctl --user status iris-listen iris-voice-relay`. Logs:
  `journalctl --user -u iris-listen -u iris-voice-relay`.
- Mic silent: `wpctl get-volume @DEFAULT_AUDIO_SOURCE@` and look for `[MUTED]`.
- The EMEET firmware hangs on rapid stream open/close. Press the power button on the
  device, then rebind xhci `0000:04:00.3`. Do not restart `iris-listen` in a loop (the
  unit uses `RestartSec=30` for this reason).
- Stale `voice-spool/.speaking` or `.barge` after a power cut: the relay clears them on
  start.
- A session that is not spoken or answered: look in `voice-notes/` for `<ms>.json.bad`, a
  spool file the relay could not read; the journal has the reason.
- No `WAKE` lines for a spoken "Iris": set `WAKE_DEBUG=1` to see the transcript Parakeet
  produced, and add the spelling to `WAKE` in `crates/iris-listen/src/lib.rs` (with a test).
- The relay exits with "API_SERVER_KEY missing" or "No such file ... voice-notes-room":
  the Hermes env file or step 4 of the install is incomplete.

## Known limits

- TV or other speech can still pass the wake check (the transcript has to start with a
  wake phrase, but a loose spelling of a bare "Iris" can wake her; a false hit costs one
  acknowledgement) and background audio after a session opens reaches Hermes, which
  then has to answer `[IGNORE]`. Speaker identification, to accept only Harshit's voice,
  is pending (`python/speaker-id`).
- Garbled filler can barge: noise that Parakeet transcribes as real words while she
  speaks stops her.
- `voice-notes/` and `voice-samples/` grow without limit.
- The Kokoro binary and the models are still the feasibility build under `~/feasibility`.
