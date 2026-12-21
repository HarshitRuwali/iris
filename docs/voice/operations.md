# Operations

## What is kept, and where

Under `~/.local/share/iris/`:

| Path | Content | Kept because |
|---|---|---|
| `voice-samples/` | `<ms>-wake.wav` / `<ms>-command.wav` and `index.jsonl` (`file`, `kind`, `text`) for each utterance that woke Iris and each follow-up in his own wake or follow conversation (`command`). Speech heard only in the answer window and a lone `heard` command are not saved. | The owner asked to keep them, to train a wake-word model on his voice later. |
| `voice-notes/` | every session the relay handled: `<ms>.wav` and `<ms>.json` (with the transcript) | The recording posted to the room. No retention timer yet: nothing prunes it. A session the relay drops is deleted (both files), and the recording of an `[IGNORE]` run is deleted but its json stays (unless the request followed an acknowledged bare wake: it is posted, so both files stay). An unreadable spool file is kept as `<name>.json.bad`. |
| `voice-spool/` | sessions waiting for the relay, and the control files | Transient. |
| `ack/`, `working/`, `progress/` | the generated clips | Regenerate with `make-clips.sh`; the texts are in `services/iris-voice-relay/phrases/`. |
| `wake-misses/` | `<ms>-miss.wav`: the empty captures (they transcribed to nothing) that came up to `MISS_WINDOW_S` before a wake, written only when a wake follows (`MISS_DIR`, [Missed wakes](wake.md#missed-wakes-and-the-busy-count)). At most `MISS_KEEP` files, the oldest pruned. No transcript, no index. | To study what the recognizer made of a wake that was missed, and to train on it. |
| `wake-sessions/` | guided recording sessions from `record-wake-session.py`: `session.wav`, `clips/`, `labels.csv` | Wake-word training and a held-out test on his voice. Mode 0700; never copied into a repo or the vault. |
| `eval/`, `train/` | reading scripts and their takes from `record-reading.py` (`eval/read-v1/` is the held-out test), with `clips/` and `manifest.jsonl` from `cut_lines.py` | Measuring and fine-tuning the speech model on his voice. Mode 0700; never copied into a repo or the vault. |
| `corpus/` | `clips/<ms>.wav` and `index.jsonl` (`ms`, `s`, `score`, no text) from `iris-corpus`: only stretches that match his voiceprint ([Speech corpus](corpus-and-eval.md#speech-corpus)). Deleted after `CORPUS_KEEP_DAYS` (30). | Training the speech recogniser on his voice. Mode 0700, files 0600; never copied into a repo or the vault. |
| `echo-capture/` | `<ms>-music.wav` (stereo: microphone, speaker reference) and `<ms>-music.json` from `iris-echo-capture`, written only while music plays ([Echo cancellation](echo-cancel.md)). Deleted after 7 days; at most 2 GB. | Scoring an echo canceller offline. Everything in the room is in it, not only the owner. Mode 0700, files 0600; never copied into a repo or the vault. The unit is never enabled by the installer. |
| `room/` | `YYYY-MM-DD/<ms>.wav` and `<ms>.json` (text, route, `speaking`) for every utterance the listener decodes, in any voice, including the TV and Iris's own replies heard back (`"speaking": true`). Local only; the day is the UTC date. Nothing is deleted by age: `iris-judge prune` (daily) removes the oldest whole days only while the folder is over `IRIS_ROOM_MAX_GB` or the disk is under `IRIS_ROOM_MIN_FREE_GB` free, never today's ([Wake-free listening](wake-free.md#retention)). | The owner keeps all room audio for training the speech recogniser, and the judge reads it ([Wake-free listening](wake-free.md)). |
| `judge/` | `log.jsonl` (one line per judged candidate, with the transcript of those sent to the local model), `outcomes.jsonl` (what the relay did with each judged session) and `report.md` (counts, no transcripts). Mode 0700. | Review of the judge and its daily report. Trimmed to `IRIS_JUDGE_LOG_DAYS` (30) days. |
| `room-labels/` | `labels.jsonl` (the two teacher transcripts and the live text per room clip), `runs.jsonl`, `skip.txt`. Mode 0700; no audio. | Training transcripts for the speech recogniser ([room-label](../../tools/room-label/README.md)). |
| `voiceprint/` | `enroll-free/*.wav` (the voiceprint: stretches of his free take and of his talk over music and over the TV), `free/`, `music-talk/`, `tv-talk/` (those takes, with `*-seg/` cuts), `tv/` and `tv-seg/` (a take of the TV alone, the impostor check), `enroll/*.wav` (name clips, no longer used) and `cohort-mean.txt` | Read by `iris-corpus`; the TV take checks the threshold. Mode 0700. |
| `voice-notes-room` | the room id | Read by the relay. |
| `work-room` | the work room's id, mode 0600; absent until `make-work-room.py` writes it | Read by the relay on each work post, see [Work room](work-room.md#work-room). |
| `context/work-terms.json` | the words that mark a session as work, written by the t3-digest job | Read by the relay when it changes; absent, only the built-in terms apply. See [Work room](work-room.md#work-room). |
| `presence.json` | `home`, `away` or `unknown`, since when and why, the override and the last sightings (mode 0600) | Written by `iris-presence` every 2 minutes; read by `iris-morning` (an `away` older than 6 hours is not believed). See [Presence](presence.md#presence). |
| `notify-state.json` | what `iris-notify` has announced, seen running and not yet delivered | Mode 0600. Without it every meeting in the next 15 minutes is announced again. See [Notifications](notifications.md#notifications). |
| `alerts.jsonl` | one line per alert message: time, room name, title, `firing` or `resolved` | Written by the alerts-log plugin when it is enabled; read by `iris-notify`. Rotated to `alerts.jsonl.1` at 1 MiB. |
| `work-runs/` | one empty marker file per Hermes session that used a work tool | Written by the `work-mark` plugin, read and deleted by the relay when the run ends. |
| `work-environments.json` | the ids of the work T3 environments (ids only) | Written by the `work-mark` plugin from `t3_environment_links` results. |
| `aliases.learned.json` | the whole misheard utterances `iris-learn` found to mean a local command (`heard`, `to`, `while_playing`, `count`, `added`; no audio) | Read by `iris_intents.py`, which reloads it when it changes; written only by `iris-learn`, never by `install.sh`. See [Learned aliases](fast-path.md#learned-aliases). |
| `lamp-state.json` | the lamp's last commanded power, look, mode and brightness (mode 0600) | The lamp cannot report its state, so `iris-lamp on` and `status` read it back. |

Privacy: speech is transcribed on the box. On the box, audio is kept in eight places
only:

- `room/`, for training: every utterance the listener decodes, in every voice (his, other
  people's, the TV, and Iris's own replies heard back), as wav and json, until `iris-judge
  prune` frees disk space (oldest whole days first, only over the size or free-space limits).
  Each night `iris-room-label` copies the new clips to the private GPU host over SSH for
  transcription and deletes them there when the job ends; nothing goes to a hosted service.
- `voice-spool/`, briefly: a session waits there for the relay. A lone `heard` command and
  speech in the answer window (an `armed` session) are spooled too, before the relay
  decides what to do with them.
- `voice-notes/`, for every session the relay handled, until someone deletes it (there is
  no retention timer yet). A session it drops, and the recording of an `[IGNORE]` run
  (other than one that followed an acknowledged bare wake), are deleted.
- `voice-samples/`, for training: utterances that woke Iris and follow-ups in his own wake
  or follow conversation (`SAVE_DIR`). Speech heard only in the answer window is never
  saved there, and nothing is saved while [call mode](call-mode.md) is on.
- `wake-sessions/`, for training: the guided sessions he records on purpose with
  `record-wake-session.py`.
- `eval/` and `train/`, for measuring and training the speech model: the reading takes he
  records on purpose with `record-reading.py`.
- `wake-misses/`, for studying missed wakes: up to three empty captures held in memory
  (never on disk) are written there only when a wake follows within `MISS_WINDOW_S`; at most
  `MISS_KEEP` files stay. The directory is `MISS_DIR`, off when it is unset.
- `corpus/`, while `iris-corpus` runs: stretches of speech that match his voiceprint, for up
  to `CORPUS_KEEP_DAYS`. `iris-corpus` itself writes only his voice; other voices reach the
  disk only through `room/`, above.

Everything else (speech without a wake phrase that is neither a follow-up nor a media
command) is dropped by the wake path after transcription, apart from its copy in `room/`
above, and except for the `EMPTY_DIR` debug switch,
which stays unset, and for an empty capture just before a wake (`MISS_DIR`, above). Transcripts also reach the user journal: the listener's `SESSION` lines
(and `HEARD` lines for a lone media command) carry the text, and `WAKE_DEBUG`, also unset,
would add the text of everything dropped. The relay's own log carries lengths and
intent names and timings (the `latency:` lines), not what he said, and `iris-tts` logs
only the length of the text it speaks. A handled session's text is sent to Hermes (which keeps its
own session history, not covered here) and its audio and transcript go to the encrypted room.

## Reading the latency lines

`iris-latency` (`services/iris-voice-relay/iris_latency.py`, stdlib only) turns the relay's
`latency:` lines into one table, so each change to the loop is measured the same way. It
reads journal text on stdin or runs `journalctl --user -u iris-voice-relay -o short-precise`
itself when given `--since`:

```
iris-latency --since "2 hours ago"
journalctl --user -u iris-voice-relay -o short-precise | iris-latency
```

There is one row per path (`local`, `fast`, `lookup`, `hermes`, and `unknown` for lines an
older relay wrote before `path` existed) and a last row for all of them. Each row gives the
count `n` and the P50 and P95 of `first_audio`, `listen`, `fast`, `synth` and `run`, in
seconds, by linear interpolation. A field a line does not carry (a `-`, or an older relay's
line) is left out of the figures, and a column no line of that row carries is blank.
`--help` shows the flags. It prints no transcript (the lines have none); with no latency line
in the input it exits 1.

Where the time before the relay goes: `listen` is the listener's wait (the `END_SILENCE_S`
timer, the decode and the `DISPATCH_S` pause; an early close replaces the timer and the
pause with the `EARLY_CONFIRM_S` silence), and the `SESSION` line splits it as
`silence_s`, `decode_s` and `wait_s` (see the `SESSION` row of the event table under
[iris-listen](config/iris-listen.md#iris-listen); the json's `heard_ms` and `spooled_ms` are in
[The spool directory](data-flow.md#the-spool-directory)).

## Troubleshooting

- Status: `systemctl --user status iris-tts iris-listen iris-voice-relay`. Logs:
  `journalctl --user -u iris-tts -u iris-listen -u iris-voice-relay`.
- Speech starts late: read the relay's `latency:` lines (see step 7 of
  [Data flow](data-flow.md#data-flow); `iris-latency --since "1 hour ago"` tabulates them per path) to
  see whether the time went to the listener (`listen`), the fast tier (`fast`), Hermes
  (`first_text`) or the synthesiser (`synth`). A `synth` of several seconds, or `tts socket failed` and
  `tts socket refused` lines, mean the resident server was not used and the relay spawned
  `IRIS_TTS_BIN`, which loads the model every time. When the socket file is simply missing
  the relay falls back without a log line. Check `systemctl --user status iris-tts`: the
  server is not enabled by `install.sh`, and exits at start without its model.
- Mic silent: `wpctl get-volume @DEFAULT_AUDIO_SOURCE@` and look for `[MUTED]`.
- She answers in the journal, `wpctl get-volume` shows an audible sink, and nothing is heard (replies
  arrive in Matrix with `(speaker muted) `, or `iris-notify` posted `Speaker silent`): the card's own
  hardware level is at 0. The EMEET OfficeCore M0 Plus reports a bogus dB range (0 to 0.39 dB), so
  PipeWire sets its hardware PCM to 0 for any sink volume under 100 %. `iris-deploy-check` says
  `WARN speaker: ...` with the fix. The fix is the WirePlumber rule
  `deploy/voice/wireplumber/51-emeet-soft-volume.conf` (`api.alsa.soft-mixer = true`, matched by
  model), installed by `deploy/voice/install.sh speaker`: once it is in place run
  `systemctl --user restart wireplumber` (the installer never does; the listener exits with
  "no target node available" and systemd brings it back within about 30 s), then check the volume with
  `wpctl get-volume <sink id>` (`wpctl` takes the numeric id from `wpctl status -n`, not the node name
  that `IRIS_SINK` holds). Until the rule is active `wpctl set-volume <sink id> 1.0` brings the sound
  back.
  `wpctl inspect <device id>` showing `api.alsa.soft-mixer = "true"` confirms the rule is active.
- The EMEET firmware hangs on rapid stream open/close. Press the power button on the
  device, or unplug it and plug it in again. Do not restart `iris-listen` in a loop (the
  unit uses `RestartSec=30` for this reason).
- Stale `voice-spool/.speaking` or `.barge` after a power cut: the relay clears them on
  start.
- A session that is not spoken or answered: look in `voice-notes/` for `<ms>.json.bad`, a
  spool file the relay could not read; the journal has the reason.
- She says "Sorry, something went wrong reaching Hermes.": a gateway or network error (the
  journal's `error:` line names it: the Hermes API is down or slow). "Sorry, something went
  wrong." is a failure on the relay's side, a bad spool file or a bug: the `error:` line is
  followed by the traceback. A fast tier hand-over that fails logs `fast: hand over failed:
  <exception name>` and the request goes to Hermes as he said it.
- `HOTWORDS off (...)` at start: hotword boosting is not on and Parakeet decodes greedy. The
  reason names the unset variable or the missing file; `install.sh listen` copies both files to
  `~/.local/share/iris/` and the unit points at them.
- The listener dies at start with a sherpa-onnx error about tokens or model files: a line in
  the keywords file holds a token that is not in the spotter's `tokens.txt` (the old BPE
  keywords do not fit the phone model), or `KWS_STEM` does not match the files in the spotter
  directory.
- A spoken "Iris" that logs a `KWS` line but no `WAKE`: the transcript decides, so look at
  it as below. A `WAKE` with `SHADOW ... kws=no`: the spotter missed it, which only matters
  for weak wakes under `enforce`.
- No `WAKE` lines for a spoken "Iris": set `WAKE_DEBUG=1` to see the transcript Parakeet
  produced, and add the spelling to `WAKE` in `services/iris-listen/src/wake.rs` (with a
  row in its transcript table). Unset it afterwards: it writes whatever the TV said into the journal.
- A short music command with no wake word does nothing: the listener needs a media word
  (song, songs, music, track, spotify, player, playback, volume, louder, quieter, softer,
  playlist), at most `HEARD_MAX_WORDS` words (four more with "playlist") and `HEARD_MAX_S` seconds, and no open wake window or
  session (inside one it is an ordinary follow-up). The relay then needs a player or volume word and one of
  the music and volume intents; its journal says `heard session dropped (...)` when it
  throws one away.
- A "yes" with no wake word is ignored: it has to answer a question of Iris's own, arrive
  within 20 s of the question being spoken and be at most 6 words. A Hermes approval, and
  a question whose prompt has not been spoken yet, are not answered that way: say
  "Iris, yes" after she has asked.
- The relay exits with "API_SERVER_KEY missing" or "No such file ... voice-notes-room":
  the Hermes env file or step 4 of the install is incomplete.

## Known limits

- TV or other speech can still wake her: the transcript has to start with a wake phrase
  or have her name (Iris) alone, first or last (not in the middle of a sentence), or start
  with "Friday" under the start-only rule, and a loose spelling (one edit) of a bare "Iris"
  counts; a false hit on a sound-alike is silent (no acknowledgement, no music ducking, it
  only opens the follow window), and a false hit on the name itself followed by speech that Hermes
  ignores also costs a spoken "Sorry, I didn't catch that." and a post of that recording
  (so does, with `IRIS_WAIT_CLIPS=1`, any false wake whose run lasted long enough for the
  "on it" clip). The
  sound-alike (weak) wakes need the spotter only under `KWS_MODE=enforce`; the unit runs
  `shadow`, so they still wake her. Background audio inside the window after a wake
  reaches Hermes, which then has to answer `[IGNORE]`. Without a wake word, a short TV
  line that holds a media word ("turn the music up") can still move the player, and a
  short "yes" or "no" from the TV in the 20 s after one of her own questions can answer
  it (a Hermes approval needs "Iris, yes" and cannot be answered that way). Speaker
  identification, to accept only the owner's voice, is not built.
- The acknowledgement is cut from a transcript by its words. A clip the recogniser reads as
  something that is not on the list (a word more than one edit from the clip's), or a command
  said while the clip plays so that the two blur together, comes through as the command, or as
  a wrong one.
- A barge-in needs her name or a stop word in the partial transcript, so a TV that says
  "stop" or "wait" over her reply, or Parakeet hearing one of those words in noise, still
  stops her; talking over her without them does not.
- The wake numbers (hotword boosting, the spotter's recall, the five pronunciation lines)
  come from 29 automatically labelled calls of one speaker on another CPU; the spotter's
  variants were chosen from those same clips. Nothing here is validated on the box until a
  guided recording session has been run.
- `voice-notes/` and `voice-samples/` grow without limit.
- Timers and reminders are kept in the relay's memory only: a relay restart drops them
  without a word.
- The fast tier's model decides on its own whether a request is a plain question, a
  lookup, Hermes's or not meant for her. One it wrongly keeps is answered from general
  knowledge; one it wrongly sends to Hermes costs half a second. A wrong drop loses the
  request, and the guards only narrow where that can happen: a drop can only hit a
  follow-up window session of four words or more that holds none of her names. Every
  `wake` session, the command after a bare wake and any shorter follow-up reaches Hermes
  whatever the model says. Its repair of the transcript can be wrong too, which is why
  Hermes also gets his raw words after it, and why a repair that rewrites more than a few
  words is discarded. It never answers `[IGNORE]`: background speech it does not drop
  reaches Hermes as before.
- A sentence streamed before an `[IGNORE]` token is seen has already been spoken: a
  reply that puts a reason in front of the token is silenced from there on, not from its
  first word.
- The speech models (and the VAD model) are still the feasibility download under
  `~/.local/share/iris/models`; the Kokoro binary is now `iris-tts`, built from this repo.
