//! iris-listen: the voice edge of the desk assistant. Reads the microphone stream,
//! transcribes each utterance, wakes on "Iris" (or "Friday", only at the start of an
//! utterance) and writes finished voice sessions to a spool directory for `iris-voice-relay`.
//!
//! Usage:
//! `pw-record --raw --rate 16000 --channels 1 --format s16 - | iris-listen <kws-dir> <keywords.txt> <parakeet-dir>`
//!
//! stdin is s16le mono 16 kHz. Prints one line per event on stdout.
//!
//! `iris-listen --transcribe <parakeet-dir>` is the other mode: no microphone, no spotter,
//! only Parakeet (with the same hotword settings as below), for a caller that already has
//! the audio.
//! It prints `READY <hotwords line>` once the model is loaded, then answers each request on
//! stdin (a byte count line, then that much s16le mono 16 kHz PCM) with one `TEXT <words>`
//! line; see `serve_transcripts` in `lib.rs`. An empty decode is retried once with 0.5 s of
//! silence on each side (`retry=1` on stderr). Nothing is written to disk.
//!
//! `iris-listen --match` is a third mode, for measuring the wake rule: no models, no audio, no
//! environment. It reads transcripts from stdin, one per line, and prints one tab separated line
//! per transcript: `wake` or `none`, the rule, the strength, where her name stood (`alone`,
//! `first`, `last`; `mid` on a `none` line when it stood in the middle of a sentence) and the
//! command, each `-` when empty (`match_line` in `lib.rs`).
//!
//! Two detectors run side by side. The keyword spotter (`<kws-dir>`, `<keywords.txt>`) is
//! always built and fed every chunk, during captures too; a hit logs a `KWS` line and is
//! remembered with its audio time, but never starts a capture. With `WAKE_TEXT` (the
//! production setting, which implies `LISTEN_ALL`) a chunk louder than the noise floor + 15 dB
//! starts a capture (the floor stays between -75 and -50 dBFS, so the trigger is between -60 and
//! -35 dBFS, and it drifts up 0.5 dB per second of audio while the level stays up, on every chunk
//! without speech, inside a capture too), which is transcribed (Parakeet, with
//! hotword boosting for "Iris" when `HOTWORDS_FILE` and `BPE_VOCAB` are set; a capture the VAD
//! heard speech in whose decode comes back empty is decoded once more with 0.5 s of digital
//! silence on each side, and the `WAKE`, `COMMAND`, `ignored` and `SPEECH` lines then carry
//! ` retry=1`). Without
//! `WAKE_TEXT` that only logs the transcript (a debug mode, loud sounds only with `LISTEN_ALL`),
//! with it the transcript decides: a wake phrase opens a session; speech without one is a
//! follow-up when it comes inside the window a wake (or the relay's `.follow` or `.arm`) opened, or is the
//! next phrase of a wake or follow session that has not been written out yet; a short media
//! command with no wake phrase and no such session ("stop the song") is spooled alone as
//! `heard`; anything else is dropped.
//!
//! A wake is `name` (the word "iris" alone, first or last in the utterance, never in the
//! middle of a sentence, or "Friday" at the start) or `weak` (a sound-alike such as "here it is"
//! or "alice", the loose spelling of a short utterance within one edit of "iris", the bare "it
//! is"). A weak wake plays no acknowledgement and turns no music down; a bare one still opens
//! the follow window. `KWS_MODE` says what the spotter does with a weak wake: nothing (`off`), log
//! whether it heard the keyword (`shadow`), or require a keyword hit (`enforce`). A hit
//! belongs to an utterance when it falls from 0.3 s before the capture to 0.8 s after it
//! (`KWS_LEAD_S`, `KWS_TAIL_S` in `lib.rs`); at the end of every capture the spotter is fed
//! 0.8 s of silence so a hit for the last word is collected before the transcript is routed.
//!
//! Environment variables (all optional; "set" means present with any value):
//!
//! | Variable | Default | Meaning |
//! |---|---|---|
//! | `WAKE_TEXT` | unset | Wake on the transcript. An utterance without a wake phrase is dropped, unless it is a follow-up (inside an open window, or the next phrase of a wake or follow session still open) or a lone media command (`heard`, below). Implies `LISTEN_ALL`. Unset, nothing is spooled (debug): with `LISTEN_ALL` it logs transcripts as `SPEECH`, without it only `KWS` hits. |
//! | `LISTEN_ALL` | unset | Debug: also transcribe any loud sound, no wake word needed. |
//! | `LEVELS` | unset | Print a per-second sound level line when it is above the noise floor. |
//! | `LISTEN_DEBUG` | unset | Print partial transcripts (barge-in and the early close) and spotter timestamps. |
//! | `WAKE_DEBUG` | unset | Also print the transcript of utterances without a wake phrase. |
//! | `EMPTY_DIR` | unset | Debug: keep utterances that transcribed to nothing in this directory. |
//! | `SAVE_DIR` | unset | Keep audio and transcript of every utterance that woke Iris and of the follow-ups in his own wake or follow conversation (the command after a bare wake, the rest of a long request), for training a wake-word model. Speech heard only in the relay's answer window, lone media commands (`heard`) and everything dropped are never saved. |
//! | `ROOM_DIR` | unset | Keep every decoded utterance of the room, whatever its route, for local readers (the judge and the relay's room context). Each is written into a day directory `ROOM_DIR/<YYYY-MM-DD>/` (the UTC date of `heard_ms`, created with mode 0700 when missing) as `<ms>.wav` (16 kHz mono) and then `<ms>.json`, one line with `text` (trimmed, possibly empty), `route` (`wake`, `bare`, `follow`, `heard`, `ignored` or `barge`: a whole stop or hold phrase consumed by `STOP_HOLD`), `name_at` (`alone`, `first`, `last` or empty), `name_mid`, `speaking` (`true` when `.speaking` existed in `SPOOL_DIR` at any chunk of the capture from its first chunk on, so her own voice may be in the audio; the half-second lead-in before the capture and the room's echo after `.speaking` goes are not covered; always `false` without `SPOOL_DIR`), `heard_ms`, `audio_s` and `wav` (the recording's file name, in the same day directory), where `<ms>` is `heard_ms`, or the next free millisecond when the name is taken; both go through a temp file and a hard link that never replaces a file, the json last and whole. The root is created with mode 0700 too. The files are written on a writer thread after the utterance has been acted on, never before a wake is spooled. Nothing is written in call mode or for an utterance dropped by it. A failed write logs `ROOM failed (<error>)` without the transcript and never stops the listener. Never sent anywhere; pruning is the reader's job. Unset: off. |
//! | `MISS_DIR` | unset (the unit sets `%h/.local/share/iris/wake-misses`) | Keep the audio of missed wake tries here. Captures that transcribed to nothing (text empty after trimming; a capture the VAD heard no speech in is not decoded and not counted) are held in memory only, the last 3 of them with the time they ended: a fourth pushes the oldest out, and a wake empties the memory. When a wake follows (bare, or with a command), those that ended within `MISS_WINDOW_S` before the wake's capture began are written here as `<unix ms>-miss.wav`, then the directory is pruned to the newest `MISS_KEEP` `*-miss.wav` files; the writing and pruning run on a small writer thread, never in the audio loop. Nothing is written when no wake follows, and none for a weak wake (a sound-alike or "it is") with 2 or more non-empty utterances without a wake phrase in the `WAKE_BUSY_S` before it, which is most likely the TV or a call and not his own try (empty captures do not count toward that); the memory is still emptied. Room audio is not stored unless `ROOM_DIR` is set, see `docs/voice/wake-free.md`. Unset: off. |
//! | `MISS_KEEP` | `200` | Most `*-miss.wav` files left in `MISS_DIR`; the oldest go first. Other files in the directory are never touched. A whole number of 1 or more; anything else stops the listener at start. |
//! | `MISS_WINDOW_S` | `10.0` | How many seconds before the start of a wake's capture an empty capture must have ended to be kept as a missed try at that wake. A number above 0; anything else stops the listener at start. |
//! | `SPOOL_DIR` | unset | Write each finished session here as `<ms>.wav` then `<ms>.json`, each through a temp file of its own (`.<pid>-<n>.<ext>.tmp`) and then given its name by a hard link that never replaces an existing file: if the name is taken the next millisecond is used, and the json always comes last and whole; a recording that cannot be written does not stop the json, a json that cannot be written is logged as `SPOOL failed (<what>: <error>)` and no `SESSION` line follows (`text`, `audio`, `origin`: `wake`, `follow`, `armed` or `heard`, and `bare`: `true` only for a session opened by a bare name wake ("Iris" alone, not a sound-alike) whose acknowledgement clip played and whose command came after it; the key is absent otherwise; then, for a `wake` session only, `wake`: `"name"` or `"weak"` (how firm the wake match was, as in the `SHADOW` line) and `busy`: the number of utterances without a wake phrase that ended in the `WAKE_BUSY_S` before the wake's capture began (the first wake of the session; a name wake in the session outranks a weak one), written with `EARLY` on or off and never for `follow`, `armed` or `heard`; then `name_at` for a wake by her name: `"alone"`, `"first"` or `"last"` (where the name stood, the first wake's, so a bare name followed by its command later is `alone`; absent for a sound-alike and for "Friday"); then `heard_ms` and `spooled_ms`, unix milliseconds when his speech ended and when the file was written; then `early`: `true` only for a session spooled at once after an early close (`EARLY`), and `intent`: `{"name": ..., "args": {...}}` when the relay's own matcher would run the text locally for this session's origin (its intent and argument names; an exact match only, and with a bare "play" only for `wake`, with only the music and volume commands that carry a media word for `armed` and `heard`), early or not; with `EARLY=0` neither `early` nor `intent` is written, but a `wake` session still carries `wake` and `busy`); also holds the `.arm`, `.follow`, `.speaking`, `.barge`, `.mic-silent`, `.mic-state` and `.duck` and `.call-wake` control files, and the relay's `.pending` (read, see `DUCK`) and `.call` (read, see Call mode below). |
//! | `ACK_WAV` | unset | A short clip, or a directory of clips, played after a bare name wake ("Iris" alone, or "Friday"); a weak wake (a sound-alike) plays none. Needs `ACK_SINK` too. |
//! | `ACK_SINK` | unset | PipeWire sink the acknowledgement clip is played on. |
//! | `ACK_TAIL_S` | `0.4` | Seconds after the acknowledgement clip ends in which sound still counts as overlapping it (the player's start-up, the room's echo). The mic is never deaf while the clip plays: speech he starts over the clip or just after it is the command, and the clip's own words at the start of such a capture's transcript ("Yeah?", "Sup?", ...) are cut off; a capture with nothing left is the clip itself and is dropped (`ignored (acknowledgement)`). Replaces `ACK_DEAF_S`, which made the mic ignore sound after the clip and so cut the start off a command said without waiting for it. |
//! | `ARM_S` | `15.0` | Answer window in seconds after the relay touches `.arm`, in which speech needs no wake word. A short media command in it is still spooled alone as `heard`. If his own wake or follow window is already open, `.arm` only lengthens it (to this many seconds from the touch, if later) and it stays a follow window, so his follow-up keeps its `follow` origin. |
//! | `DISPATCH_S` | `1.0` | Seconds after the end of a session's last utterance at which it is written to the spool (an early close skips it, see `EARLY`), never while he is still talking. Until then, speech without a wake phrase joins a wake or follow session even after its window has ended (see `SESSION_MAX_S`). |
//! | `DISPATCH_FINAL_S` | `0.4` | Seconds after the end of a session's last utterance at which it is written to the spool when its text ends a sentence (the last character is `.`, `?` or `!`, not an ellipsis), instead of `DISPATCH_S`; the shorter of the two applies. Parakeet writes the punctuation, so a request still being built has none and keeps the longer wait. A pause between two sentences longer than this splits them into two sessions: the first goes out alone, and the second is a follow-up only while the `FOLLOW_S` window is open (it is not joined to the first, which is gone), and is ignored after it. An `armed` session and a bare yes or no ("Yes.", "No.") keep the full `DISPATCH_S`, so a correction still joins them. Set it to the `DISPATCH_S` value (or higher) to turn it off. |
//! | `FOLLOW_S` | `8.0` | Seconds after a wake phrase (bare or with a command), or after a reply the relay has finished speaking (its `.follow`), in which speech needs no wake word; speech in that window after a dispatch starts a new session. Only a wake phrase, `.follow` or `.arm` opens or extends the window; a follow-up does not, so background speech cannot keep it open. `.follow` never touches an open answer window. Nothing is a follow-up before the first wake, follow or arm. |
//! | `SESSION_MAX_S` | `30.0` | Most seconds of audio a wake or follow session may hold and still take more speech without a wake phrase after its window has ended, so the end of a long request is not cut off while the session waits for `DISPATCH_S`. A session that holds this much stops joining (further speech is routed as if no session were open) and is written out as usual, without waiting for speech that began after the window; a session opened only by the answer window never joins this way. `0` turns it off. |
//! | `HEARD_MAX_WORDS` | `6` | Most words in a lone media command that needs no wake word, four more when it names a playlist (see `heard` below). |
//! | `HEARD_MAX_S` | `4.0` | Longest audio in seconds of such a media command. |
//! | `WAKE_BUSY_S` | `15.0` | The `"busy"` of a wake session counts the utterances without a wake phrase (ignored, lone media commands and empty transcripts; nothing routed as a follow-up counts, which covers speech in a follow or answer window and the next phrase of an open wake or follow session, and neither do captures the VAD heard no speech in) that ended within this many seconds before the start of the wake's capture. The listener also counts the non-empty ones: a weak wake with 2 or more of them keeps no missed captures and does not duck (see `MISS_DIR`, `DUCK`); `busy` in the json still counts the empty ones. A number above 0; anything else stops the listener at start. |
//! | `VAD_MODEL` | unset | Path to `silero_vad.onnx`. When set, the Silero VAD decides whether he is still speaking; otherwise a dB threshold above the noise floor does. |
//! | `END_SILENCE_S` | `0.6` with `VAD_MODEL`, else `0.8` | Seconds without speech that end an utterance. |
//! | `PAUSE_DECODE_S` | unset (off) | Decode ahead of the close: unset, empty or `0` is off. At this many seconds without speech (under `END_SILENCE_S`; `0.2` is the measured value), a capture of a wake or follow conversation, or one that carries a keyword-spotter hit, is decoded as far as it goes, padded with silence to the length it will close at; when it then closes by silence with no speech in between, that text is used, and the utterance's log line carries ` ahead_s=` (the seconds that decode took; `decode_s=` is then only what the close still waited). `heard_ms` is taken from the start of that decode. The text is there sooner, so what acts on the transcript (a bare wake's acknowledgement, stop and hold phrases, a lone media command) acts sooner; a session is still spooled `DISPATCH_S` or `DISPATCH_FINAL_S` of audio after the close, so it gains only the part of the decode longer than that wait. A pause he speaks on after, or an early close, costs one extra decode. The audio loop stands still for the decode, the input buffers meanwhile. The text can differ from a decode of the capture as closed, since the last chunks are silence instead of the room. |
//! | `MAX_UTTERANCE_S` | `20.0` | Longest single utterance in seconds. |
//! | `EARLY` | `1` | Early close; needs `WAKE_TEXT`. `0`, `off`, `false` or `no` turn it off (nothing is decoded early, behaviour as without it), `1`, `on`, `true` or `yes` leave it on, any other value stops the listener at start. While a capture belongs to a wake or follow conversation (a wake or follow session is open or a follow window covers its start), or its partial carries a wake phrase, the capture so far is decoded every `EARLY_POLL_S` of audio, as long as the command text could still grow into one of the listener's small commands (time, date, music transport and volume, play by name or artist, timers, thanks, goodbye, stop talking) and the capture is under `EARLY_MAX_S`. A capture outside a conversation costs no decode of its own: one that carries a keyword-spotter hit is decoded once at 1.2 s for a wake phrase, and the barge-in partial serves too. When a partial is a finished command (exact, every slot filled, no trailing "and", "then", "also", "but", "or", "the", "a", "an", "my" or "some") and `EARLY_CONFIRM_S` of silence follows, the capture closes at once and the session is spooled at once, skipping `DISPATCH_S`, with `"early": true` and `"intent"` in the json. Never closed on early: a lone "play", "stop" or "cancel", a slipped match (a command word one edit off), and any command that fills a free-text slot (`play <name>`, `play songs by <artist>`, the reminder of "remind me ... to <what>"), which the normal end of the utterance handles; decoding stops once the text enters such a slot. |
//! | `STOP_HOLD` | `1` | The kinds of `.barge` and the whole-utterance stop and hold phrases. `0`, `off`, `false` or `no` turn it off (`.barge` empty, logged `BARGE-IN`, no phrase consumed), `1`, `on`, `true` or `yes` leave it on, any other value stops the listener at start. Needs `SPOOL_DIR`. Keep it on or off together with the relay's `IRIS_STOP_HOLD`; the relay is deployed first. While `.speaking` exists (a partial transcript is classified too), or a barge-in was written for the utterance, or `.pending` exists, or an open session with a command is not spooled yet, a finished utterance that is a whole stop or hold phrase is written to `.barge` and not spooled, and a stop drops that session (`SESSION dropped (stop)`); in a busy room, while she is silent, the phrase needs her name. See `docs/voice/behaviour.md`. |
//! | `EARLY_POLL_S` | `0.3` | Seconds of audio between two partial decodes of an open capture. The same decode serves barge-in, so a capture is never decoded twice in one chunk. |
//! | `EARLY_CONFIRM_S` | `0.4` | Seconds without speech (the VAD or level, at least one 100 ms chunk) that confirm a complete command is finished. A pause inside a request shorter than this does not cut it ("set a timer for an hour ... and a half"); one longer than this does, when the words so far are a whole command. |
//! | `EARLY_MAX_S` | `8.0` | A capture this long or longer is no longer decoded for the early close. |
//! | `TURN` | unset (off) | Semantic end-of-turn check; needs `WAKE_TEXT` and `VAD_MODEL`. `1`, `on`, `true` or `yes` turn it on, `0`, `off`, `false` or `no` leave it off, any other value stops the listener at start; with `TURN` off the other `TURN_*` values are not read. At a pause of `TURN_PAUSE_S` inside a wake or follow request (a capture of a conversation, or one that carries a keyword-spotter hit) the last 8 s of the capture go to the `iris-turn` scorer over `TURN_SOCKET`; when it answers P(complete) at or above `TURN_THRESHOLD` the capture closes at once and the session is spooled at once, skipping `END_SILENCE_S` and `DISPATCH_S`, and the `SESSION` line ends ` turn=model p=<score>`. An answer below the threshold, no scorer, a slow one (over `TURN_TIMEOUT_MS`) or a bad reply leaves the timers in charge, as without `TURN` (one `TURN failed (<reason>), the timers decide` line when it starts failing, `TURN ok again` when it works). A bare wake closed this way is not spooled: it waits for its command as before. See [Semantic end of turn](../turn.md). |
//! | `TURN_SOCKET` | `$XDG_RUNTIME_DIR/iris-turn.sock` | The scorer's unix socket (`iris-turn.service`). |
//! | `TURN_PAUSE_S` | `0.3` | Seconds without speech (at least one 100 ms chunk) at which the scorer is asked, once per pause. A number of 0.1 or more. Counted in the VAD's chunks, so a value of `END_SILENCE_S` or more never asks. |
//! | `TURN_THRESHOLD` | `0.98` | P(complete) at or above which the capture closes. A number above 0 and at most 1. |
//! | `TURN_MIN_S` | `3.0` | The capture must be this many seconds long (audio up to the pause, its half second of lead-in included) before the scorer is asked, so a pause right after her name or after the first words is never the end. A number of 0 or more. |
//! | `TURN_TIMEOUT_MS` | `150` | The longest the audio loop waits for the scorer. A whole number from 10 to 300. A scorer that has not answered the previous request is not asked again until it has. |
//! | `DUCK` | `1` | Turn the music down while she listens and thinks. `0`, `off`, `false` or `no` turn it off, `1`, `on`, `true` or `yes` leave it on, any other value stops the listener at start. Needs `SPOOL_DIR` (the record of a duck, `.duck`, lives there); without it nothing is touched. With `DUCK` off and `SPOOL_DIR` set, no duck is made, but a `.duck` left by the previous run is still put back at start (otherwise the music would stay low and the relay would take the stale file for a live duck). A bare name wake (`WAKE ... (waiting for command)`; a weak wake ducks nothing), and a `wake` or `follow` session whose text the relay's matcher would not run locally (the listener asks `relay_intent` itself, whatever `EARLY` is; the `intent` key in the json follows `EARLY`, this does not), so one that goes to the models, run `soloist ctl now --json` on a worker thread, never in the audio loop. If Soloist is playing at more than `DUCK_LEVEL` percent and this listener has not ducked it already, the original volume is written to `SPOOL_DIR/.duck` (through a temp file and a rename), the file is checked once more, and `soloist ctl volume <DUCK_LEVEL>` runs; if the file has gone by then (the relay applied a volume command of his own and deleted it) nothing is set. A session the relay would run locally (a local command) is not ducked, and neither is anything a weak wake opened (a sound-alike, in a quiet room or a busy one: a bare weak wake plays no ack and ducks nothing; a name wake in the session outranks the weak one). Each `soloist` call is killed after 2 s; a failure is logged once as `DUCK failed (<reason>)` and never stops the listener. A call that failed after the daemon applied the volume (a timeout) is checked: if the volume is at `DUCK_LEVEL` the duck stands and its record is kept. |
//! | `DUCK_LEVEL` | `20` | The volume, in percent, the music is turned down to: a whole number from 0 to 99; anything else stops the listener at start (with `DUCK` off a bad value is ignored and the default used, it only says which volume a stale duck is expected at). |
//! | `DUCK_HOLD_S` | `1.0` | Seconds, in a row, with no wake or follow session open, no follow or answer window open (or covering the start of the open capture), no `.speaking` and no `.pending` in `SPOOL_DIR`, after which the volume is given back. A capture with no wake phrase outside any window (lyrics, the TV) does not count. Checked twice a second. A number of 0 or more; anything else stops the listener at start. |
//! | `DUCK_MAX_S` | `90.0` | A duck older than this many seconds is given back whatever is going on. A number above 0; anything else stops the listener at start. |
//! | `SOLOIST_BIN` | `~/.local/bin/soloist` | The Soloist binary, called as `soloist ctl ...`; the relay reads the same variable. To give the volume back the listener reads the original from `.duck`, reads the volume again and runs `soloist ctl volume <original>` only if the current volume is still `DUCK_LEVEL` (within one point, which covers the player's rounding) and `.duck` still exists; if someone changed the volume it is left alone and logged as `UNDUCK skipped (volume changed)`. If `.duck` has gone (the relay applied a volume command of its own and deleted it) the duck is just forgotten. `.duck` is removed once the duck is over, never before: if the player cannot be reached the restore is tried again after 1, 2, 4, 8 and 16 s (`UNDUCK failed (<reason>)`, logged once), and after 6 tries it is given up (`UNDUCK gave up (<reason>), .duck kept`) and the record stays; the next wake that finds the music still at `DUCK_LEVEL` takes it over. A `.duck` found at start is handled the same way before anything else, with `DUCK` on or off. When the input ends (`EOF`) the volume is given back before the process exits, waiting at most 2 s; a crash or a kill leaves the record for the next start. |
//! | `MIC_SILENT_S` | `10.0` | Seconds of digital silence (every sample exactly zero, what a muted or dead microphone delivers) after which the listener logs `MIC SILENT`, runs `MIC_UNMUTE_CMD` and writes `.mic-silent` (a notice the relay consumes) and `.mic-state` (the durable state, kept) in `SPOOL_DIR`. `0` turns the watchdog off. |
//! | `MIC_UNMUTE_CMD` | unset | Opt-in: a command run with `sh -c` (no stdin, output discarded, killed after 5 s) on a thread of its own, so the audio loop keeps reading, when the microphone goes silent, to unmute it, for example `wpctl set-mute @DEFAULT_AUDIO_SOURCE@ 0`. Unset or empty, the default and what the unit sets, the listener only detects and reports: a mute may be deliberate (he mutes the EMEET with its button during calls), so nothing unmutes it unasked. `.mic-silent` says `unmuted` if the command exited 0, else `silent`, and is written when the command ends. The relay only posts a notice about it to the room and never speaks it. |
//! | `KWS_THRESHOLD` | `0.25` (sherpa-onnx) | Keyword spotter trigger threshold for a keywords line without its own `#threshold`. |
//! | `KWS_SCORE` | `1.0` (sherpa-onnx) | Keyword spotter boosting score for a keywords line without its own `:score`. |
//! | `KWS_STEM` | `epoch-13-avg-2-chunk-8-left-64` | The spotter model files are `encoder-<stem>.onnx`, `decoder-<stem>.onnx` and `joiner-<stem>.onnx` in `<kws-dir>`. The old gigaspeech model is `epoch-12-avg-2-chunk-16-left-64`. |
//! | `KWS_MODE` | `off` (the unit sets `shadow`) | What the spotter does with a weak wake: `off` nothing, `shadow` log `SHADOW <name\|weak> wake kws=yes\|no rule=<rule>` for every wake and change nothing, `enforce` a weak wake without a keyword hit is not a wake (the utterance is routed as if it had no wake phrase). A name wake is never affected. Any other value stops the listener at start. |
//! | `HOTWORDS_FILE` | unset | Hotwords file for Parakeet (one phrase per line, optional ` :score`; the shipped file holds `Iris`, casing matters, and the lamp's words at a lower boost). Needs `BPE_VOCAB` too. |
//! | `BPE_VOCAB` | unset | `bpe.vocab` of the Parakeet model that is loaded (the unit sets the Unified one), for encoding the hotwords. With both files present the recognizer uses `modified_beam_search`, `max_active_paths` 1 and `HOTWORDS_SCORE`; if either is unset or missing it decodes greedy and logs one `HOTWORDS off` line. |
//! | `HOTWORDS_SCORE` | `2.5` | Boost for the hotwords. Must be above 0 (the sherpa-onnx Rust default of 0 boosts nothing); 6 and above start turning other words into "Iris". |
//!
//! Event lines on stdout (all start with `t=<seconds>` except `READY`, `HOTWORDS`, `VAD`,
//! `LISTENING`, `EOF` and `dbg`): `READY` (once, with the spotter settings and `KWS_MODE`),
//! `HOTWORDS` (once: `on` or `off (reason)`), `LISTENING` (after each capture), `EOF`, `KWS` (the
//! spotter fired: `keyword=<label>`, at the audio time of the chunk that completed it), `WAKE`
//! (a wake phrase, with or without a command, ending ` name_at=<pos>` for a wake by her name),
//! `SHADOW` (`KWS_MODE=shadow`: the strength of a wake, whether a hit fell in its window and,
//! last, ` rule=<rule>`, the wake rule that matched: `slow_it_is`, `loose_bare`, `phrase`,
//! `name_anywhere` or `friday`, then ` name_at=<pos>` (`alone`, `first` or `last`) for a wake by
//! her name), `ENFORCE`
//! (`KWS_MODE=enforce`: a weak wake with no hit was set aside, ending ` rule=<rule>` too), `COMMAND` (speech without a wake phrase that joined or opened a
//! session), `SESSION` (a session written to the spool, ` origin=wake|follow|armed`, with
//! ` bare=yes` after it when a bare name wake (not a sound-alike) whose acknowledgement clip
//! played opened the session and the command came after it, then ` silence_s=` (`END_SILENCE_S`),
//! ` decode_s=` (the last utterance's Parakeet decode) and ` wait_s=` (the end of his speech to the
//! spool write, so silence, decode and the `DISPATCH_S` pause), or `SESSION empty (wake only)` for a bare wake or an answer window
//! nobody spoke in; ` early=yes` follows `origin` (and `bare=yes`) for an early close, and then ` silence_s=` is the
//! `EARLY_CONFIRM_S` silence that closed it), `EARLY` (`EARLY intent=<name> after_s=<capture seconds>`: a finished
//! command was followed by `EARLY_CONFIRM_S` of silence and the capture was closed; no transcript. `EARLY unconfirmed
//! (...)`: the final transcript was not a finished command after all, so the session waits for `DISPATCH_S` as usual,
//! and its `SESSION` line still gives the `EARLY_CONFIRM_S` the capture waited as ` silence_s=`), `TURN` (once at start:
//! `TURN on pause_s=... threshold=... min_s=... timeout_ms=...` or `TURN off`, and `TURN needs VAD_MODEL` or `TURN needs WAKE_TEXT` when it was asked for
//! without the VAD or `WAKE_TEXT`; later `TURN failed (<reason>), the timers decide` and `TURN ok again`, see `TURN`; a session closed by the
//! model ends its `SESSION` line ` turn=model p=<score>`, never the transcript), `ARMED`
//! (the relay touched `.arm`; `ARMED (answer without wake word)` when that opened the answer
//! window, `ARMED (follow window kept ...)` when his own wake or follow window was open and
//! only got longer), `FOLLOW` (the relay touched `.follow`: a reply was spoken, his follow
//! window is open until the time given; `FOLLOW (answer window kept)` when an answer window
//! was open and stays), `BARGE name|hold|stop` (`BARGE-IN` with `STOP_HOLD` off), `SESSION dropped (stop)`, `ignored` (no wake phrase, no window or session for it, and
//! not a media command, as `ignored (name mid-sentence)` when her name stood in the middle of
//! the sentence; or with `VAD_MODEL` no speech in the capture, which is not even
//! transcribed), `sound` (`LEVELS`), `dbg` (`LISTEN_DEBUG`), `VAD` (once at start when
//! `VAD_MODEL` loaded), `MIC SILENT` (digital silence for `MIC_SILENT_S`, once per episode),
//! `SPOOL failed (<what>: <error>)` (`<what>` is `wav` or `json`: a spool file could not be written, see `SPOOL_DIR`),
//! `MIC UNMUTE ran` or `MIC UNMUTE failed (<reason>)` (`MIC_UNMUTE_CMD`, when its command has ended, with the `t=` of `MIC SILENT`),
//! `MIC OK after <secs>s` (sound again), `DUCK from=<n> to=<level>` (the music was turned down),
//! `UNDUCK to=<n>` or `UNDUCK skipped (volume changed)` (it was given back, or left alone because
//! someone had changed it), `DUCK failed (<reason>)` or `UNDUCK failed (<reason>)` (a `soloist` call
//! failed; once per kind until it works again; the restore is tried again), `UNDUCK gave up
//! (<reason>), .duck kept` (6 failed tries) and `MISS kept=<n>` (a wake followed `n` empty captures,
//! now in `MISS_DIR`). The `t=` of every event is audio time (seconds of PCM read), so a
//! `KWS` line lines up with the `WAKE` and `SHADOW` lines.
//! `HEARD` with `WAKE_TEXT` is a lone media command with no wake phrase, written to the spool
//! at once as its own session and logged like a `SESSION` line, ending ` origin=heard`; it
//! plays no ack and does not touch any window. With `WAKE_TEXT` unset, `SPEECH` is an
//! utterance and its text (after a `LISTEN_ALL` loud capture).
//!
//! A lone media command (`heard`): an utterance with no wake phrase, outside any wake or
//! follow window and with no wake or follow session open (or inside only the relay's answer
//! window), of at most `HEARD_MAX_WORDS` words and `HEARD_MAX_S` seconds that holds one of
//! `song songs music track spotify player playback volume louder quieter softer playlist` ("play"
//! "list" after the, my, a, from, this or that counts as `playlist`, which the speech model often
//! writes as two words). An utterance with `playlist` may hold four more words than `HEARD_MAX_WORDS`: the
//! playlist's name is free text. Inside a wake or follow window, or while a wake or follow
//! session is open, the same words are an ordinary follow-up.
//!
//! Early close (`EARLY`): a small command in a wake or follow conversation ("what time is it",
//! "pause the music", "set a timer for 5 minutes") does not wait for `END_SILENCE_S` and
//! `DISPATCH_S`. The grammar lives in the `iris-intents` crate (the relay's intent and argument names and
//! guards; a command word of five letters or more may be one edit off, which keeps a partial
//! alive but is never closed on nor written as `intent`); `lib.rs` holds the decision
//! (`early_decision`, `EarlyState`). The partial decode is shared with barge-in. The capture
//! closes on a finished command (not one that ends in or has entered a free-text slot) plus
//! `EARLY_CONFIRM_S` of silence, the whole capture is decoded as usual, and if that final text
//! is such a command too the session is spooled at once; if not, it waits for `DISPATCH_S` like
//! any other. Speech after the close starts a new utterance. `intent` in the json follows the
//! relay's `match`, `allowed` and `heard_command`, origin by origin (`relay_intent`).
//!
//! Call mode: while the relay's `.call` (`SPOOL_DIR`; one line, the unix time in seconds at
//! which call mode ends) holds a time in the future, the room may be a phone call on the desk
//! speaker, so the listener acts on nothing but the command `call_end` ("call's over", see
//! the `iris-intents` crate). The file is read at most once a second and twice a second even without
//! speech; absent, unreadable, not a finite number or in the past it is off, and the listener
//! never deletes it. In call mode a wake with any other command, a follow-up, a lone media
//! command and `.arm` or `.follow` are dropped (`CALL dropped wake|follow-up|heard`, never
//! with the transcript; `CALL ignored .arm|.follow`): no ack clip, no duck, no window opened,
//! nothing spooled. A bare wake plays no ack and keeps no audio but still waits for a
//! `call_end` within the usual window. Nothing is saved to disk (`SAVE_DIR`, `EMPTY_DIR`,
//! `MISS_DIR`; the missed-try memory is emptied when call mode starts); the `<ms>.wav` of the
//! spooled `call_end` session is the relay's, as always. A wake whose command STARTS with
//! "I'm on a call" (`call_start`; whatever the far end says after it) is spooled at once, takes
//! no more speech, opens no follow window and saves nothing, and call mode counts as on from
//! then until `.call` is seen, or for `CALL_ASSUME_S` (10 s) if it never is (`CALL assumed
//! on`, then `CALL off`). Only a wake can start call mode, never a follow-up. A dropped wake
//! that said her name touches `.call-wake` (the relay posts a notice to the room). `CALL on until <unix s>` and
//! `CALL off` are logged when call mode is seen to start and to end (`lib.rs`: `call_until`,
//! `CallState`, `call_passes`; here: `call_on`, `on_call_dropped`).
//!
//! Control files in `SPOOL_DIR`: the relay creates `.arm` to open the answer window and
//! `.follow` when a reply has been spoken to the end, to open his follow window (this program
//! deletes both), keeps `.speaking` while Iris talks and `.pending` while a request is in flight
//! (this program only reads both, to keep the music down), keeps `.call` while call mode is on (written
//! by the relay only; this program reads it and never deletes it), and this program creates
//! `.call-wake` when it drops a firm wake in call mode (the relay deletes it) and
//! `.barge` (one line, `name`, `hold` or `stop`, written through `.barge.tmp` and a rename and
//! never weakened) when her name (`iris` anywhere, or `friday` as a wake at the start of the utterance
//! as in "Friday, stop") or a stop word (`stop wait quiet enough cancel pause`) is heard in a
//! partial transcript during that time (`name`), and when a finished utterance is a whole stop or
//! hold phrase while she speaks or a request works (`.pending`), which is then not spooled
//! (`STOP_HOLD`), so the relay stops talking. Other speech, including the looser wake sound-alikes
//! and a TV ("see you Friday"), does not interrupt her. It also creates `.mic-silent` (one
//! line, `unmuted` or `silent`) when the microphone has gone silent; the relay reads and
//! deletes it. `.mic-state` (json: `{"state": "silent", "since": <unix s>, "unmute": "ran"|"failed"|"none"}` or
//! `{"state": "ok", "since": <unix s>}`) is the durable record, written on a change only: `silent` with the
//! `MIC SILENT` line (and again when the unmute command ends), `ok` at the first sound after start and with
//! `MIC OK`; a thread of its own writes it (the audio loop never waits on the disk), a restart during a
//! mute keeps the old `since`, and nothing deletes it, so anything can tell how long the microphone has
//! been silent (`iris-deploy-check`, `iris_spool::read_mic_state`). When it turns the music down (`DUCK`) it writes `.duck`, one line holding the
//! original volume in percent, before it lowers the volume; the relay deletes `.duck` when it
//! applies a volume command of its own (this program then forgets the duck and does not touch
//! the volume), and this program deletes it once the duck is over (a restore that failed keeps it),
//! and puts the volume back from a `.duck` a previous run left, at start, and at `EOF`.

use anyhow::{anyhow, bail, Result};
use iris_listen::duck::{self, DuckCfg, Ducking};
use iris_listen::room::{self, Busy, MissBuf, MissWriter};
use iris_listen::roomlog::{self, RoomWriter};
use iris_listen::spool::{self, SpoolError};
use iris_listen::turn::{self, FailLog, TurnCfg, TurnClient};
use iris_listen::{
    bare_wake_counts, barge_action, barge_words, call_passes, checked_num, db, decode_retrying,
    dispatch_wait, early_enabled, heard_at_ms, held_or_decode, hotwords_score, is_call_start,
    match_line, name_at_field, non_negative, now_ms, partial_barge, pause_decode_chunks, pick_ack,
    plan_bare_wake, plan_hotwords, positive, quiet_chunks, relay_intent, route_utterance_kws,
    save_wav, serve_transcripts, session_due, session_origin, silero_vad_config, skip_decode,
    spool_body, starts_another, stop_hold_enabled, switch_enabled, take_if_due, wav_bytes, AckPlay,
    BargeAction, BargeCtx, BargeKind, CallChange, CallState, Decision, EarlyAction, EarlyCfg,
    EarlyState, Endpoint, Hotwords, Intent, KwsGate, KwsHits, KwsMode, MicStateTracker,
    MicStateWriter, NoiseFloor, OpenSession, Origin, PauseDecode, Route, RouteLimits, SilenceEvent,
    SilenceWatch, SpoolExtra, WakeInfo, WakeStrength, Window, CALL_FILE, CALL_WAKE_FILE, CHUNK_S,
    HOTWORDS_PATHS, KWS_STEM, KWS_TAIL_S, SR,
};
use sherpa_onnx::{
    KeywordResult, KeywordSpotter, KeywordSpotterConfig, OfflineRecognizer,
    OfflineRecognizerConfig, OfflineTransducerModelConfig, OnlineStream, VoiceActivityDetector,
};
use std::collections::VecDeque;
use std::io::{BufRead, Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Samples per read: 100 ms of audio.
const CHUNK: usize = 1600;
/// Seconds of audio kept in the ring buffer for the capture lead-in.
const RING_S: usize = 2;

/// Settings read once from the environment at start.
struct Config {
    wake_text: bool,
    all: bool,
    levels: bool,
    debug: bool,
    wake_debug: bool,
    empty_dir: Option<String>,
    save_dir: Option<String>,
    /// `ROOM_DIR`: where every decoded utterance is logged.
    room_dir: Option<String>,
    /// `MISS_DIR`: where the empty captures just before a wake are kept.
    miss_dir: Option<String>,
    /// `MISS_KEEP`: most `*-miss.wav` files left in `MISS_DIR`.
    miss_keep: usize,
    /// `MISS_WINDOW_S`: how far before a wake's capture an empty capture still counts.
    miss_window_s: f64,
    /// `WAKE_BUSY_S`: how far before a wake's capture an utterance counts for `"busy"`.
    busy_s: f64,
    /// Ducking the music on a wake (`DUCK`, `DUCK_LEVEL`, `DUCK_HOLD_S`, `DUCK_MAX_S`,
    /// `SOLOIST_BIN`) and the mode it runs in; `None` when there is no `SPOOL_DIR` to keep
    /// `.duck` in. With `DUCK` off the mode only puts back a stale `.duck`.
    duck: Option<(DuckCfg, duck::Mode)>,
    spool_dir: Option<String>,
    arm_file: Option<String>,
    /// `.follow` in the spool directory: the relay touches it once a reply was spoken.
    follow_file: Option<String>,
    speaking_file: Option<String>,
    barge_file: Option<String>,
    /// `STOP_HOLD`: the kinds of `.barge` and the whole-utterance stop and hold phrases.
    stop_hold: bool,
    /// `.mic-silent` in the spool directory: the relay reads and deletes it.
    mic_silent_file: Option<String>,
    /// `.mic-state` in the spool directory: the durable state, written on each change.
    mic_state_file: Option<String>,
    /// Seconds of digital silence that raise the alarm (`MIC_SILENT_S`); 0 turns it off.
    mic_silent_s: f64,
    /// `MIC_UNMUTE_CMD`: run with `sh -c` when the microphone goes silent.
    mic_unmute_cmd: Option<String>,
    ack: Option<(String, String)>,
    /// `ACK_TAIL_S`: how long after the clip a sound still counts as overlapping it.
    ack_tail: f64,
    arm_s: f64,
    follow_s: f64,
    dispatch_s: f64,
    /// `DISPATCH_FINAL_S`: the dispatch wait for a session whose text ends a sentence.
    dispatch_final_s: f64,
    /// How speech without a wake phrase is routed: the `heard` limits and `SESSION_MAX_S`.
    limits: RouteLimits,
    vad_model: Option<String>,
    /// Quiet chunks that end an utterance.
    end_quiet: usize,
    /// `END_SILENCE_S` in use, for the `SESSION` line and the end-of-speech time.
    end_silence_s: f64,
    /// `PAUSE_DECODE_S` as the quiet chunk to decode ahead at (`None`: off).
    pause_decode: Option<usize>,
    max_s: f32,
    /// What the keyword spotter does with a weak wake (`KWS_MODE`).
    kws_mode: KwsMode,
    /// Early close: `EARLY` (needs `WAKE_TEXT`), `EARLY_POLL_S`, `EARLY_CONFIRM_S`, `EARLY_MAX_S`.
    early: EarlyCfg,
    /// The semantic end-of-turn check: `TURN`, `TURN_SOCKET`, `TURN_PAUSE_S`, `TURN_THRESHOLD`,
    /// `TURN_MIN_S`, `TURN_TIMEOUT_MS`.
    turn: TurnCfg,
}

/// Take the open session out of `slot` when it is due: `waits` is `(DISPATCH_S,
/// DISPATCH_FINAL_S)`, and [`dispatch_wait`] picks the one that applies to the session (an
/// armed session keeps the full `DISPATCH_S`). `talking` is the audio time at which the open
/// capture began, when it has heard speech: the session waits for it only while what he is
/// saying can still join it ([`iris_listen::can_join_session`]; `session_max_s` is `SESSION_MAX_S`). Kept
/// apart from [`Listener::close_idle_session`] so a test can drive it without a recogniser.
fn take_due_session(
    slot: &mut Option<Session>,
    now: f64,
    window: &Window,
    talking: Option<f64>,
    session_max_s: f64,
    waits: (f64, f64),
) -> Option<Session> {
    // take_if_due checks before taking: a session not yet due must stay in its slot
    take_if_due(slot, |ss| {
        let joins =
            |start| iris_listen::can_join_session(start, window, Some(ss.view()), session_max_s);
        session_due(
            ss.has_text(),
            now,
            ss.last_end,
            window.end(),
            dispatch_wait(&ss.text(), ss.origin() == Origin::Armed, waits.0, waits.1),
            talking.is_some_and(joins),
        )
    })
}

/// The commands and audio of the session that is open: opened by a wake phrase, by speech
/// in a follow or answer window, or by the relay's `.arm`, and written out `DISPATCH_S` after
/// its last utterance (held back while he is still talking).
#[derive(Default)]
struct Session {
    texts: Vec<String>,
    audio: Vec<f32>,
    /// Audio time at which the last command ended.
    last_end: f64,
    /// Some utterance in the session held a wake phrase.
    woke: bool,
    /// Opened by speech in the follow window of an earlier wake or follow session.
    opened_in_follow: bool,
    /// Opened by a bare name wake whose acknowledgement clip played ([`bare_wake_counts`]), so
    /// its command came after the ack. Spooled as `"bare": true`, for the relay to say it
    /// did not catch the command when nothing answers. A sound-alike wake, a wake whose ack
    /// did not play, a wake phrase that carried its command, and every follow, armed or
    /// heard session, is not bare.
    bare: bool,
    /// Unix ms at which the last command's speech ended (see [`Listener::utt_heard_ms`]).
    heard_ms: u64,
    /// Parakeet decode seconds of the last command.
    decode_s: f64,
    /// Commands and bare-wake audio pushed so far, to tell whether an utterance joined it.
    pushes: u32,
    /// Spooled at once after an early close (`"early": true`).
    early: bool,
    /// The silence that closed the last capture, when it was not `END_SILENCE_S` (an early close).
    silence_s: Option<f64>,
    /// P(complete) of the end-of-turn model that closed the last capture (`TURN`), for the log.
    turn_p: Option<f32>,
    /// How the wake that opened it was heard (strength, and how busy the room was); `None`
    /// until a wake phrase joins. Spooled for a `wake` origin only.
    wake: Option<WakeInfo>,
}

impl Session {
    /// A bare wake phrase in this session: keep its audio and, when `counts` (an acknowledged
    /// name wake, see [`bare_wake_counts`]) and the session holds no command yet, mark it
    /// bare. After a command the session was not opened by this wake phrase, so the mark
    /// stays as it was.
    fn bare_wake(&mut self, audio: &[f32], counts: bool) {
        self.audio.extend_from_slice(audio);
        if counts && !self.has_text() {
            self.bare = true;
        }
    }

    /// Add a command and its audio; `now` is when the utterance ended.
    fn push(&mut self, text: String, audio: &[f32], now: f64) {
        self.texts.push(text);
        self.audio.extend_from_slice(audio);
        self.last_end = now;
        self.pushes += 1;
        self.silence_s = None;
        self.turn_p = None;
    }

    /// The text of the whole session, as it is spooled.
    fn text(&self) -> String {
        self.texts.join(" ")
    }

    /// The session's origin, as spooled.
    fn origin(&self) -> Origin {
        session_origin(self.woke, self.opened_in_follow)
    }

    /// The command the whole text is, when the relay would run it for this origin and it is
    /// one an early close may be spooled on: [`Intent::closable`], and not the start of a
    /// different command ([`starts_another`]), whose rest may still come in the next capture.
    fn closable_intent(&self) -> Option<Intent> {
        let text = self.text();
        relay_intent(&text, self.origin()).filter(|i| i.closable() && !starts_another(&text))
    }

    /// After an early close of `silence_s`: remember the silence that closed the capture and,
    /// when the final text is a command that may be spooled at once, mark the session early.
    /// False leaves it to the usual `DISPATCH_S`.
    fn confirm_early(&mut self, silence_s: f64) -> bool {
        self.silence_s = Some(silence_s);
        self.early = self.closable_intent().is_some();
        self.early
    }

    /// After a close by the end-of-turn model (`TURN`): remember the silence that closed the
    /// capture and the score, for the `SESSION` line.
    fn mark_turn(&mut self, silence_s: f64, p: f32) {
        self.silence_s = Some(silence_s);
        self.turn_p = Some(p);
    }

    /// Woken by a weak wake only ([`WakeInfo::silent`]): a name wake in the session outranks it
    /// ([`WakeInfo::merged`]).
    fn silent(&self) -> bool {
        self.wake.is_some_and(|w| w.silent())
    }

    /// Whether spooling this session turns the music down: it goes to the models
    /// ([`duck::duck_for_session`]) and was not woken by a weak wake.
    fn ducks(&self) -> bool {
        duck::duck_for_session(self.origin(), &self.text()) && !self.silent()
    }

    /// A wake phrase joined, heard as `wake` ([`WakeInfo::merged`]).
    fn note_wake(&mut self, wake: WakeInfo) {
        self.wake = Some(WakeInfo::merged(self.wake, wake));
    }

    /// Record when the command just pushed was heard (unix ms) and how long it took to decode.
    fn timed(&mut self, heard_ms: u64, decode_s: f64) {
        self.heard_ms = heard_ms;
        self.decode_s = decode_s;
    }

    /// True once the session holds a command (a bare wake or an answer window does not).
    fn has_text(&self) -> bool {
        self.texts.iter().any(|t| !t.trim().is_empty())
    }

    /// What the router needs to know about this session.
    fn view(&self) -> OpenSession {
        OpenSession {
            woke: self.woke,
            opened_in_follow: self.opened_in_follow,
            audio_s: self.audio.len() as f64 / SR as f64,
        }
    }
}

/// Accumulates one second of chunks for the `LEVELS` debug line.
#[derive(Default)]
struct Meter {
    rms: f64,
    peak: f32,
    n: usize,
}

/// Print one event line on stdout and flush, so the unit's journal sees it at once.
fn log_event(line: &str) {
    let mut out = std::io::stdout().lock();
    let _ = writeln!(out, "{line}");
    let _ = out.flush();
}

/// A numeric environment variable, or `default` when unset or unparsable.
fn env_num<T: std::str::FromStr>(key: &str, default: T) -> T {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}

/// Where settings come from: the environment, or a table in a test.
type Get<'a> = &'a dyn Fn(&str) -> Option<String>;

/// The value of the environment variable `key`, when set.
fn env_get(key: &str) -> Option<String> {
    std::env::var(key).ok()
}

/// A control file path inside the spool directory, when there is one.
fn spool_file(spool_dir: &Option<String>, name: &str) -> Option<String> {
    spool_dir.as_ref().map(|d| format!("{d}/{name}"))
}

/// `KWS_MODE`: `off` (the default), `shadow` or `enforce`; anything else is an error, so a
/// typo cannot leave the gate off without notice.
fn kws_mode_from_env() -> Result<KwsMode> {
    match std::env::var("KWS_MODE") {
        Err(_) => Ok(KwsMode::Off),
        Ok(v) => KwsMode::parse(&v)
            .ok_or_else(|| anyhow!("KWS_MODE must be off, shadow or enforce, got {v:?}")),
    }
}

/// The duck settings from `get`: `DUCK` (on unless `0`, `off`, `false` or `no`; any other
/// value is an error, so a typo cannot leave it on by mistake), `DUCK_LEVEL` (a whole number
/// from 0 to 99), `DUCK_HOLD_S` (0 or more), `DUCK_MAX_S` (above 0) and `SOLOIST_BIN`; a bad
/// value is an error naming the variable. `None` without a spool directory: the record of a duck
/// lives there, and a duck nobody could undo is not made. With `DUCK` off the mode is
/// [`duck::Mode::RecoverOnly`]: a `.duck` left by the previous run is still put back, so only
/// the level matters and a bad value of any of the three is not worth refusing to start for.
fn duck_settings(get: Get, has_spool: bool) -> Result<Option<(DuckCfg, duck::Mode)>, String> {
    let on = switch_enabled("DUCK", get("DUCK").as_deref())?;
    let mode = duck::Mode::of(on, has_spool);
    if mode == duck::Mode::Off {
        return Ok(None);
    }
    let bin = duck::soloist_bin(get("SOLOIST_BIN").as_deref(), get("HOME").as_deref());
    let level = duck::level(get("DUCK_LEVEL").as_deref());
    let cfg = if mode == duck::Mode::On {
        DuckCfg::new(
            level?,
            non_negative(get("DUCK_HOLD_S").as_deref(), "DUCK_HOLD_S", duck::HOLD_S)?,
            positive(get("DUCK_MAX_S").as_deref(), "DUCK_MAX_S", duck::MAX_S)?,
            bin,
        )
    } else {
        DuckCfg::new(level.unwrap_or(duck::LEVEL), duck::HOLD_S, duck::MAX_S, bin)
    };
    Ok(Some((cfg, mode)))
}

/// `MISS_KEEP`, `MISS_WINDOW_S` and `WAKE_BUSY_S`, checked.
#[derive(Debug, PartialEq)]
struct RoomNums {
    miss_keep: usize,
    miss_window_s: f64,
    busy_s: f64,
}

/// The room settings from `get`: `MISS_KEEP` a whole number of 1 or more (0 would delete every
/// kept clip as it is written), `MISS_WINDOW_S` and `WAKE_BUSY_S` above 0. A bad value is an
/// error naming the variable.
fn room_settings(get: Get) -> Result<RoomNums, String> {
    Ok(RoomNums {
        miss_keep: checked_num(
            "MISS_KEEP",
            get("MISS_KEEP").as_deref(),
            room::MISS_KEEP,
            |v| *v >= 1,
            "a whole number of 1 or more",
        )?,
        miss_window_s: positive(
            get("MISS_WINDOW_S").as_deref(),
            "MISS_WINDOW_S",
            room::MISS_WINDOW_S,
        )?,
        busy_s: positive(get("WAKE_BUSY_S").as_deref(), "WAKE_BUSY_S", room::BUSY_S)?,
    })
}

/// Read every setting from the environment and create the output directories.
/// Create each directory that is set (the spool, sample and miss directories).
fn make_dirs(dirs: &[&Option<String>]) -> Result<()> {
    for d in dirs.iter().copied().flatten() {
        std::fs::create_dir_all(d)?;
    }
    Ok(())
}

/// Create `dir` (and its parents) with mode 0700 when it is set and missing: the room log holds
/// everything said in the room.
fn make_private_dir(dir: &Option<String>) -> Result<()> {
    use std::os::unix::fs::DirBuilderExt;
    if let Some(d) = dir {
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(d)?;
    }
    Ok(())
}

fn load_config() -> Result<Config> {
    let wake_text = std::env::var("WAKE_TEXT").is_ok();
    let spool_dir = std::env::var("SPOOL_DIR").ok();
    let save_dir = std::env::var("SAVE_DIR").ok();
    let miss_dir = std::env::var("MISS_DIR").ok().filter(|d| !d.is_empty());
    let room_dir = std::env::var("ROOM_DIR").ok().filter(|d| !d.is_empty());
    make_dirs(&[&spool_dir, &save_dir, &miss_dir])?;
    make_private_dir(&room_dir)?;
    let vad_model = std::env::var("VAD_MODEL").ok();
    let end_silence = env_num("END_SILENCE_S", if vad_model.is_some() { 0.6 } else { 0.8 });
    let early_on = early_enabled(std::env::var("EARLY").ok().as_deref()).map_err(|e| anyhow!(e))?;
    let duck = duck_settings(&env_get, spool_dir.is_some()).map_err(|e| anyhow!(e))?;
    let room = room_settings(&env_get).map_err(|e| anyhow!(e))?;
    Ok(Config {
        wake_text,
        all: wake_text || std::env::var("LISTEN_ALL").is_ok(),
        levels: std::env::var("LEVELS").is_ok(),
        debug: std::env::var("LISTEN_DEBUG").is_ok(),
        wake_debug: std::env::var("WAKE_DEBUG").is_ok(),
        empty_dir: std::env::var("EMPTY_DIR").ok(),
        miss_dir,
        miss_keep: room.miss_keep,
        miss_window_s: room.miss_window_s,
        busy_s: room.busy_s,
        duck,
        arm_file: spool_file(&spool_dir, ".arm"),
        follow_file: spool_file(&spool_dir, ".follow"),
        speaking_file: spool_file(&spool_dir, ".speaking"),
        barge_file: spool_file(&spool_dir, ".barge"),
        mic_silent_file: spool_file(&spool_dir, ".mic-silent"),
        mic_state_file: spool_file(&spool_dir, ".mic-state"),
        mic_silent_s: env_num("MIC_SILENT_S", 10.0),
        mic_unmute_cmd: std::env::var("MIC_UNMUTE_CMD")
            .ok()
            .filter(|c| !c.trim().is_empty()),
        ack: std::env::var("ACK_WAV")
            .ok()
            .zip(std::env::var("ACK_SINK").ok()),
        ack_tail: env_num("ACK_TAIL_S", 0.4),
        arm_s: env_num("ARM_S", 15.0),
        follow_s: env_num("FOLLOW_S", 8.0),
        dispatch_s: env_num("DISPATCH_S", 1.0),
        dispatch_final_s: env_num("DISPATCH_FINAL_S", 0.4),
        limits: RouteLimits {
            heard_max_words: env_num("HEARD_MAX_WORDS", 6),
            heard_max_s: env_num("HEARD_MAX_S", 4.0),
            session_max_s: env_num("SESSION_MAX_S", 30.0),
        },
        end_quiet: quiet_chunks(end_silence),
        pause_decode: pause_decode_chunks(
            env_get("PAUSE_DECODE_S").as_deref(),
            quiet_chunks(end_silence),
        )
        .map_err(|e| anyhow!(e))?,
        end_silence_s: end_silence,
        vad_model,
        max_s: env_num("MAX_UTTERANCE_S", 20.0),
        kws_mode: kws_mode_from_env()?,
        early: EarlyCfg::new(
            early_on && wake_text,
            env_num("EARLY_POLL_S", EarlyCfg::POLL_S),
            env_num("EARLY_CONFIRM_S", EarlyCfg::CONFIRM_S),
            env_num("EARLY_MAX_S", EarlyCfg::MAX_S),
        ),
        stop_hold: stop_hold_enabled(std::env::var("STOP_HOLD").ok().as_deref())
            .map_err(|e| anyhow!(e))?,
        turn: TurnCfg::from_env(
            &env_get,
            std::env::var("XDG_RUNTIME_DIR").ok().as_deref(),
            wake_text,
        )
        .map_err(|e| anyhow!(e))?,
        save_dir,
        room_dir,
        spool_dir,
    })
}

/// The keyword spotter config: the `encoder-`, `decoder-` and `joiner-` files for `stem` and
/// `tokens.txt` in `dir`, one thread on the CPU, and the keywords in `keywords`. The keywords
/// file lists tokens that are in the model's `tokens.txt` (phones for the zh-en model, BPE
/// pieces for the old gigaspeech one), so the spotter needs no lexicon or BPE model of its own.
fn spotter_config(dir: &str, keywords: &str, stem: &str) -> KeywordSpotterConfig {
    let mut kc = KeywordSpotterConfig::default();
    let model = |name: &str| Some(format!("{dir}/{name}-{stem}.onnx"));
    kc.model_config.transducer.encoder = model("encoder");
    kc.model_config.transducer.decoder = model("decoder");
    kc.model_config.transducer.joiner = model("joiner");
    kc.model_config.tokens = Some(format!("{dir}/tokens.txt"));
    kc.model_config.num_threads = 1;
    kc.model_config.provider = Some("cpu".into());
    kc.keywords_file = Some(keywords.to_string());
    kc
}

/// Build the keyword spotter and the `READY` line that reports its settings.
fn build_spotter(dir: &str, keywords: &str, mode: KwsMode) -> Result<(KeywordSpotter, String)> {
    let stem = std::env::var("KWS_STEM").unwrap_or_else(|_| KWS_STEM.to_string());
    let mut kc = spotter_config(dir, keywords, &stem);
    if let Ok(v) = std::env::var("KWS_THRESHOLD") {
        kc.keywords_threshold = v.parse()?;
    }
    if let Ok(v) = std::env::var("KWS_SCORE") {
        kc.keywords_score = v.parse()?;
    }
    let ready = format!(
        "READY threshold={} score={} stem={stem} kws_mode={}",
        kc.keywords_threshold,
        kc.keywords_score,
        mode.as_str()
    );
    let kws =
        KeywordSpotter::create(&kc).ok_or_else(|| anyhow!("KeywordSpotter::create failed"))?;
    Ok((kws, ready))
}

/// The Parakeet recognizer config for the int8 model files in `dir`. With [`Hotwords::On`] it
/// decodes with `modified_beam_search` and `max_active_paths` 1 (4 drops words), the hotwords
/// file, the boost (the Rust default of 0.0 would boost nothing) and the BPE vocabulary; with
/// [`Hotwords::Off`] it keeps greedy decoding.
fn recognizer_config(dir: &str, hotwords: &Hotwords) -> OfflineRecognizerConfig {
    let mut rc = OfflineRecognizerConfig::default();
    rc.model_config.num_threads = 4;
    rc.model_config.provider = Some("cpu".into());
    rc.model_config.transducer = OfflineTransducerModelConfig {
        encoder: Some(format!("{dir}/encoder.int8.onnx")),
        decoder: Some(format!("{dir}/decoder.int8.onnx")),
        joiner: Some(format!("{dir}/joiner.int8.onnx")),
    };
    rc.model_config.tokens = Some(format!("{dir}/tokens.txt"));
    rc.model_config.model_type = Some("nemo_transducer".into());
    if let Hotwords::On { file, vocab, score } = hotwords {
        rc.decoding_method = Some("modified_beam_search".into());
        rc.max_active_paths = HOTWORDS_PATHS;
        rc.hotwords_file = Some(file.clone());
        rc.hotwords_score = *score;
        rc.model_config.modeling_unit = Some("bpe".into());
        rc.model_config.bpe_vocab = Some(vocab.clone());
    }
    rc
}

/// The hotword plan from `HOTWORDS_FILE`, `BPE_VOCAB` and `HOTWORDS_SCORE`.
fn hotwords_from_env() -> Result<Hotwords> {
    let score =
        hotwords_score(std::env::var("HOTWORDS_SCORE").ok().as_deref()).map_err(|e| anyhow!(e))?;
    let (file, vocab) = (
        std::env::var("HOTWORDS_FILE").ok(),
        std::env::var("BPE_VOCAB").ok(),
    );
    Ok(plan_hotwords(
        file.as_deref(),
        vocab.as_deref(),
        score,
        |p| Path::new(p).is_file(),
    ))
}

/// Build the offline Parakeet recognizer from the int8 model files in `dir`.
fn build_recognizer(dir: &str, hotwords: &Hotwords) -> Result<OfflineRecognizer> {
    OfflineRecognizer::create(&recognizer_config(dir, hotwords))
        .ok_or_else(|| anyhow!("OfflineRecognizer::create failed"))
}

/// Build the Silero voice activity detector from `model`. It is only asked whether speech
/// is going on right now, so the silence hold is short and the end-of-utterance wait is
/// counted by the listener (`END_SILENCE_S`).
fn build_vad(model: &str) -> Result<VoiceActivityDetector> {
    VoiceActivityDetector::create(&silero_vad_config(model, 0.1, 0.1, 60.0), 30.0)
        .ok_or_else(|| anyhow!("VoiceActivityDetector::create failed for {model}"))
}

/// Transcribe a complete utterance.
fn transcribe(rec: &OfflineRecognizer, audio: &[f32]) -> String {
    let st = rec.create_stream();
    st.accept_waveform(SR, audio);
    rec.decode(&st);
    st.get_result().map(|r| r.text).unwrap_or_default()
}

/// Convert s16le bytes to samples in -1.0 to 1.0.
// `as_chunks` (what clippy suggests) needs Rust 1.88; the box toolchain may be older.
#[allow(clippy::chunks_exact_to_as_chunks)]
fn decode_pcm(bytes: &[u8]) -> Vec<f32> {
    bytes
        .chunks_exact(2)
        .map(|b| i16::from_le_bytes([b[0], b[1]]) as f32 / 32768.0)
        .collect()
}

/// Root mean square of a chunk.
fn rms_of(s: &[f32]) -> f32 {
    (s.iter().map(|x| x * x).sum::<f32>() / s.len() as f32).sqrt()
}

/// SAVE_DIR: keep the audio and transcript of every utterance that woke Iris and of the
/// follow-ups in his own wake or follow conversation (the command after a bare wake phrase,
/// the rest of a long request), for training a wake-word model on his voice later. Speech
/// heard only in the relay's answer window and lone media commands are never saved.
fn save_sample(dir: &str, kind: &str, text: &str, audio: &[f32]) {
    let Some(name) = save_wav(dir, kind, audio) else {
        return;
    };
    let index = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(format!("{dir}/index.jsonl"));
    if let Ok(mut f) = index {
        let _ = writeln!(
            f,
            "{{\"file\":{name:?},\"kind\":{kind:?},\"text\":{text:?}}}"
        );
    }
}

/// What a spooled json carries beyond its old fields.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Extras {
    /// `EARLY=0`: exactly the json of a listener without the early close.
    Off,
    /// `"intent"`, when the text is one the relay would run for the session's origin.
    Intent,
    /// `"intent"` and `"early": true`: the capture was closed early.
    Early,
}

impl Extras {
    /// What a normally dispatched session carries with `EARLY` on or off.
    fn of(early_on: bool) -> Extras {
        if early_on {
            Extras::Intent
        } else {
            Extras::Off
        }
    }
}

/// What a spooled json says about the session besides its text: the `bare` mark, when his
/// speech ended and how the wake was heard.
#[derive(Clone, Copy, Debug, Default)]
struct SpoolMeta {
    /// Opened by an acknowledged bare name wake, see [`Session::bare`].
    bare: bool,
    /// Unix ms at which his speech ended.
    heard_ms: u64,
    /// `"wake"` and `"busy"`, for a `wake` origin.
    wake: Option<WakeInfo>,
}

/// A session handed to the relay, and when its json was written.
#[derive(Debug)]
struct Spooled {
    /// Unix ms at which the json was written.
    spooled_ms: u64,
    /// Why the recording is missing, when it is: the relay acts on the json without it.
    wav_error: Option<SpoolError>,
}

impl Spooled {
    /// What a session is when there is no `SPOOL_DIR` to write it to: nothing is missing.
    fn unwritten() -> Spooled {
        Spooled {
            spooled_ms: now_ms() as u64,
            wav_error: None,
        }
    }
}

/// SPOOL_DIR: when a session is dispatched (DISPATCH_S after its last command), write
/// `<ms>.wav` and then `<ms>.json` (`{"text": ..., "audio": ..., "origin": ...}`, plus
/// `"bare": true` for a session opened by an acknowledged bare name wake, see [`Session::bare`],
/// then `"wake"` (`name` or `weak`) and `"busy"` for a `wake` session (with `EARLY` on or off),
/// then `"heard_ms"` and `"spooled_ms"`, then `"early": true` after an early close and
/// `"intent"` when the relay's matcher would run the text for `origin`, see [`Extras`]) for
/// iris-voice-relay. The files are written by [`spool::place`]: the .json last and whole, so the
/// relay never sees half a session, and under the first millisecond whose names are both free,
/// so no other writer's file is replaced. `heard_ms` is when his speech ended; the json also
/// records the unix ms of the write, which is returned. A recording that cannot be written does
/// not stop the json (the relay acts without it); a json that cannot be written is an error.
fn write_spool(
    dir: &str,
    text: &str,
    audio: &[f32],
    origin: Origin,
    meta: &SpoolMeta,
    extras: Extras,
) -> Result<Spooled, SpoolError> {
    let intent = (extras != Extras::Off)
        .then(|| relay_intent(text, origin))
        .flatten();
    let extra = SpoolExtra {
        wake: meta.wake,
        early: extras == Extras::Early,
        intent: intent.as_ref(),
    };
    let spooled_ms = now_ms() as u64;
    let render = |ms: u64| {
        let audio_name = format!("{ms}.wav");
        let (bare, heard_ms) = (meta.bare, meta.heard_ms);
        spool_body(
            text,
            &audio_name,
            origin,
            bare,
            heard_ms,
            spooled_ms,
            &extra,
        )
    };
    let placed = spool::place(dir, &wav_bytes(audio), render)?;
    Ok(Spooled {
        spooled_ms,
        wav_error: placed.wav_error,
    })
}

/// The event line for a spool file that could not be written, at audio time `now`:
/// `SPOOL failed (<what>: <error>)`, `what` being `wav` or `json`.
fn spool_failed(now: f64, error: &SpoolError) -> String {
    format!("t={now:.1} SPOOL failed ({error})")
}

/// The event lines for writing a session: the `SPOOL failed` line of a recording that is
/// missing, if it is, and then `done_line(spooled_ms)`, the line that says the session was
/// handed over (`SESSION`, `HEARD`); when the json could not be written there is only the
/// `SPOOL failed` line, because nothing was handed over.
fn spool_report(
    now: f64,
    written: Result<Spooled, SpoolError>,
    done_line: impl FnOnce(u64) -> String,
) -> Vec<String> {
    match written {
        Err(error) => vec![spool_failed(now, &error)],
        Ok(done) => {
            let mut lines: Vec<String> = done
                .wav_error
                .iter()
                .map(|e| spool_failed(now, e))
                .collect();
            lines.push(done_line(done.spooled_ms));
            lines
        }
    }
}

/// Write a due session to the spool (when there is a spool directory) and return the event
/// lines for it ([`spool_report`]), the last of them its `SESSION` line: ` bare=yes` is appended
/// for a session opened by an acknowledged bare name wake, and a session with no command in it
/// (a bare wake nobody followed, an answer window nobody spoke in) is not written at all.
/// ` early=yes` follows when the capture was closed early. The line then ends ` silence_s=`
/// (`silence_s`, the `END_SILENCE_S` in use, or the shorter silence that closed the capture
/// early), ` decode_s=` and ` wait_s=` (end of his speech to the write). `early_on` is `EARLY`:
/// off, the json is the old one, with no `intent` either. A session that could not be written
/// has a `SPOOL failed` line and no `SESSION` line.
fn spool_session(
    dir: Option<&str>,
    sess: &Session,
    now: f64,
    silence_s: f64,
    early_on: bool,
) -> Vec<String> {
    let text = sess.text();
    if text.trim().is_empty() {
        return vec![format!("t={now:.1} SESSION empty (wake only)")];
    }
    let origin = sess.origin();
    let extras = if sess.early {
        Extras::Early
    } else {
        Extras::of(early_on)
    };
    let meta = SpoolMeta {
        bare: sess.bare,
        heard_ms: sess.heard_ms,
        wake: sess.wake,
    };
    let written = match dir {
        Some(d) => write_spool(d, &text, &sess.audio, origin, &meta, extras),
        None => Ok(Spooled::unwritten()),
    };
    let silence_s = sess.silence_s.unwrap_or(silence_s);
    spool_report(now, written, |spooled_ms| {
        let wait_s = spooled_ms.saturating_sub(sess.heard_ms) as f64 / 1000.0;
        format!(
            "t={now:.1} SESSION audio_s={:.1} text={text:?} origin={}{}{} silence_s={silence_s:.2} decode_s={:.2} wait_s={wait_s:.2}{}",
            sess.audio.len() as f32 / SR as f32,
            origin.as_str(),
            if sess.bare { " bare=yes" } else { "" },
            if sess.early { " early=yes" } else { "" },
            sess.decode_s,
            sess.turn_p
                .map_or(String::new(), |p| format!(" turn=model p={p:.2}"))
        )
    })
}

/// Longest a `MIC_UNMUTE_CMD` may run before it is killed, so a stuck `wpctl` cannot keep a
/// thread busy for good. It runs on a thread of its own ([`unmute_in_background`]), never in the
/// audio loop.
const UNMUTE_TIMEOUT: Duration = Duration::from_secs(5);

/// Run `cmd` with `sh -c`, with no stdin and its output thrown away. `Ok` when it exits 0,
/// else the reason as `exit <code>`, `killed by a signal`, `timed out after 5s` (it is
/// killed) or `could not start: <error>`.
fn run_unmute(cmd: &str) -> Result<(), String> {
    let mut child = Command::new("sh")
        .args(["-c", cmd])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("could not start: {e}"))?;
    let start = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) => return Err(exit_reason(status)),
            Ok(None) if start.elapsed() >= UNMUTE_TIMEOUT => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("timed out after {}s", UNMUTE_TIMEOUT.as_secs()));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(20)),
            Err(e) => return Err(format!("could not wait: {e}")),
        }
    }
}

/// Why a finished unmute command counts as failed: its exit code, or a signal.
fn exit_reason(status: std::process::ExitStatus) -> String {
    match status.code() {
        Some(code) => format!("exit {code}"),
        None => "killed by a signal".to_string(),
    }
}

/// A consumed stop drops the open session that is not spooled yet; a hold or a name leaves it.
/// True when a session was dropped.
fn drop_session_on_stop(session: &mut Option<Session>, kind: BargeKind) -> bool {
    kind == BargeKind::Stop && session.take().is_some()
}

/// Write the control file `.mic-silent` (through a temp file and a rename, so the relay never
/// reads half a line): one line, `unmuted` when the unmute command ran and succeeded, else
/// `silent`. The relay reads and deletes it.
fn write_mic_silent(path: &str, unmuted: bool) {
    let tmp = format!("{path}.tmp");
    let body = if unmuted { "unmuted\n" } else { "silent\n" };
    if std::fs::write(&tmp, body).is_ok() {
        let _ = std::fs::rename(&tmp, path);
    }
}

/// Run `cmd` ([`run_unmute`]) on a short-lived thread, then give `log` the `MIC UNMUTE ran` or
/// `MIC UNMUTE failed (<reason>)` line (with the audio time `now` of the silence) and write
/// `.mic-silent` (`unmuted` or `silent`) when there is a `silent_file`. The audio loop is not
/// held: it reads the microphone while the command runs, for as long as [`UNMUTE_TIMEOUT`]. When
/// no thread can be started the command is not run and the failure is logged the same way.
fn unmute_in_background<L>(
    cmd: String,
    now: f64,
    silent_file: Option<String>,
    state: Option<MicStateWriter>,
    log: L,
) -> Option<std::thread::JoinHandle<()>>
where
    L: Fn(&str) + Clone + Send + 'static,
{
    let report = move |log: &L, outcome: Result<(), String>| {
        let line = match &outcome {
            Ok(()) => format!("t={now:.1} MIC UNMUTE ran"),
            Err(why) => format!("t={now:.1} MIC UNMUTE failed ({why})"),
        };
        log(&line);
        if let Some(f) = &silent_file {
            write_mic_silent(f, outcome.is_ok());
        }
        if let Some(w) = &state {
            w.unmute(outcome.is_ok());
        }
    };
    let (worker_log, worker_report) = (log.clone(), report.clone());
    let started = std::thread::Builder::new()
        .name("mic-unmute".to_string())
        .spawn(move || worker_report(&worker_log, run_unmute(&cmd)));
    match started {
        Ok(handle) => Some(handle),
        Err(e) => {
            report(&log, Err(format!("could not start a thread: {e}")));
            None
        }
    }
}

/// Act on a [`SilenceEvent`], giving the event lines to `log`. On `Silent`: the `MIC SILENT`
/// line, then, if `MIC_UNMUTE_CMD` is set, the command is started on a thread of its own and
/// that thread adds `MIC UNMUTE ran` or `MIC UNMUTE failed (<reason>)` and writes `.mic-silent`
/// (when there is a spool directory) for the relay once the command is over; without a command
/// `.mic-silent` says `silent` at once. On `Recovered`: the `MIC OK` line. Returns the thread,
/// if one was started.
fn on_mic_event<L>(
    event: SilenceEvent,
    now: f64,
    cfg: &Config,
    state: Option<&MicStateWriter>,
    log: L,
) -> Option<std::thread::JoinHandle<()>>
where
    L: Fn(&str) + Clone + Send + 'static,
{
    match event {
        SilenceEvent::None => None,
        SilenceEvent::Recovered { secs } => {
            log(&format!("t={now:.1} MIC OK after {secs:.0}s"));
            None
        }
        SilenceEvent::Silent { secs } => {
            log(&format!(
                "t={now:.1} MIC SILENT (digital silence for {secs:.0}s)"
            ));
            let file = cfg.mic_silent_file.clone();
            let Some(cmd) = cfg.mic_unmute_cmd.clone() else {
                file.iter().for_each(|f| write_mic_silent(f, false));
                return None;
            };
            unmute_in_background(cmd, now, file, state.cloned(), log)
        }
    }
}

/// Play a clip on `sink` in the background (reaped, so no zombies). True when the player
/// started.
fn spawn_player(sink: &str, wav: &str) -> bool {
    let child = Command::new("pw-play")
        .args(["--target", sink, wav])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    let Ok(mut child) = child else {
        return false;
    };
    std::thread::spawn(move || {
        let _ = child.wait();
    });
    true
}

/// The listener: audio pipeline state plus the models.
struct Listener {
    cfg: Config,
    rec: OfflineRecognizer,
    kws: KeywordSpotter,
    vad: Option<VoiceActivityDetector>,
    stream: OnlineStream,
    /// Samples read; the follow-up window runs on audio time.
    audio_n: usize,
    /// Running noise floor.
    floor: NoiseFloor,
    /// Digital silence on the input (a muted or dead microphone).
    silence: SilenceWatch,
    /// When `.mic-state` needs writing ([`MicStateTracker`]) and the thread that writes it.
    mic_state: MicStateTracker,
    mic_writer: Option<MicStateWriter>,
    meter: Meter,
    /// Audio of the utterance being captured, if one is open.
    capture: Option<Vec<f32>>,
    end: Endpoint,
    /// Last `RING_S` seconds, for the lead-in of a new capture.
    ring: VecDeque<f32>,
    /// Audio times at which the spotter fired and no utterance has claimed yet.
    hits: KwsHits,
    session: Option<Session>,
    /// Unix ms at which the utterance being routed ended (capture close minus the silence that
    /// closed it) and its decode seconds, for the session it joins.
    utt_heard_ms: u64,
    utt_decode_s: f64,
    /// Where speech needs no wake word: opened by a wake phrase or the relay's `.arm` (which
    /// only lengthens a wake or follow window that is already open).
    window: Window,
    /// The acknowledgement clip last played, to tell a capture that overlaps it.
    ack_play: Option<AckPlay>,
    /// Audio time of the first sound of the open capture (the chunk that started it).
    capture_sound: f64,
    /// Barge-in checkpoints passed for this utterance (at 1.2 s and 2.4 s).
    barge_checks: u8,
    /// `.speaking` was there at some chunk of the open capture (see [`Listener::note_speaking`]).
    speaking_seen: bool,
    /// Early close state of the open capture.
    early: EarlyState,
    /// The final decode done ahead of the close (`PAUSE_DECODE_S`; `None`: off).
    pause_decode: Option<PauseDecode>,
    /// Audio time at which the open capture began (its lead-in included).
    capture_start: f64,
    /// Ends of the recent utterances without a wake phrase, for the `"busy"` of a wake session.
    busy: Busy,
    /// The last empty captures, kept for `MISS_DIR` when a wake follows.
    misses: MissBuf,
    /// Writes them to `MISS_DIR` off the audio thread (`None`: `MISS_DIR` is unset).
    miss_writer: Option<MissWriter>,
    /// Writes the room log off the audio thread (`None`: `ROOM_DIR` is unset).
    room_writer: Option<RoomWriter>,
    /// Turning the music down while she listens and thinks (`None`: off).
    ducking: Option<Ducking>,
    /// Call mode, as read from the relay's `.call` (see [`Listener::call_on`]).
    call: CallState,
    /// `capture_start` of the capture a barge-in was written for, and its kind, so its final transcript is
    /// still taken for a stop or hold phrase after the relay cut her off and `.speaking` went.
    barged_at: Option<(f64, BargeKind)>,
    /// The end-of-turn scorer's client (`None`: `TURN` is off) and its failure log.
    turn: Option<TurnClient>,
    turn_log: FailLog,
}

/// How a wake of `strength` whose capture began at audio time `start` was heard: the
/// utterances without a wake phrase that ended in the `busy_s` before it, and how many of them
/// had words.
fn wake_info(strength: Option<WakeStrength>, busy: &Busy, start: f64, busy_s: f64) -> WakeInfo {
    WakeInfo::of(strength, busy.count(start, busy_s)).with_spoken(busy.count_spoken(start, busy_s))
}

/// The empty captures before a wake that are worth keeping: all of them, unless the wake was
/// heard over other talk ([`WakeInfo::over_other_talk`]), when they are most likely the TV or a
/// call and none is kept.
fn clips_to_keep(info: &WakeInfo, clips: Vec<Vec<f32>>) -> Vec<Vec<f32>> {
    if info.over_other_talk() {
        Vec::new()
    } else {
        clips
    }
}

/// How a capture ended: by the end-of-utterance silence, by `MAX_UTTERANCE_S`, or early.
struct Ended {
    /// Silence closed it (see [`heard_at_ms`]); false for `MAX_UTTERANCE_S`.
    by_silence: bool,
    /// The seconds of silence that closed it: `END_SILENCE_S`, or what an early close waited.
    silence_s: f64,
    /// The command that closed it early.
    early: Option<Intent>,
    /// P(complete) of the end-of-turn model that closed it at a short pause (`TURN`).
    turn: Option<f32>,
}

/// Whether the final transcript of a capture closed early (`ended`) joined the open session,
/// which had `before` commands pushed and has `after` now: only then is there a session to spool
/// at once. A transcript that was dropped or went to a heard command leaves the count alone.
fn joined_after_early(ended: &Ended, before: u32, after: u32) -> bool {
    (ended.early.is_some() || ended.turn.is_some()) && after > before
}

impl Listener {
    fn new(
        cfg: Config,
        rec: OfflineRecognizer,
        kws: KeywordSpotter,
        vad: Option<VoiceActivityDetector>,
    ) -> Self {
        let stream = kws.create_stream();
        let silence = SilenceWatch::new(cfg.mic_silent_s);
        let turn = cfg
            .turn
            .socket
            .clone()
            .and_then(|sock| TurnClient::start(sock, cfg.turn.timeout));
        let ducking = cfg
            .duck
            .clone()
            .zip(cfg.spool_dir.as_deref())
            .map(|((d, mode), spool)| {
                let file = Path::new(spool).join(duck::DUCK_FILE);
                Ducking::start(d, file, log_event, mode == duck::Mode::On)
            });
        let prior = cfg
            .mic_state_file
            .as_deref()
            .and_then(|f| iris_spool::read_mic_state(Path::new(f)));
        let mic_writer = cfg
            .mic_state_file
            .clone()
            .and_then(|f| match MicStateWriter::start(f) {
                Ok((writer, _)) => Some(writer),
                Err(e) => {
                    log_event(&format!("MIC STATE writer not started ({e})"));
                    None
                }
            });
        let miss_writer = cfg
            .miss_dir
            .clone()
            .map(|dir| MissWriter::start(dir, cfg.miss_keep, log_event));
        let room_writer = cfg
            .room_dir
            .clone()
            .map(|dir| RoomWriter::start(dir, log_event));
        let pause_decode = cfg
            .pause_decode
            .map(|at| PauseDecode::new(at, cfg.end_quiet));
        Listener {
            cfg,
            rec,
            kws,
            vad,
            stream,
            audio_n: 0,
            floor: NoiseFloor::new(),
            silence,
            mic_state: MicStateTracker::resume(prior),
            mic_writer,
            meter: Meter::default(),
            capture: None,
            end: Endpoint::default(),
            ring: VecDeque::with_capacity(RING_S * SR as usize),
            hits: KwsHits::default(),
            session: None,
            utt_heard_ms: 0,
            utt_decode_s: 0.0,
            window: Window::closed(),
            ack_play: None,
            capture_sound: 0.0,
            barge_checks: 0,
            speaking_seen: false,
            early: EarlyState::new(0.0),
            pause_decode,
            capture_start: 0.0,
            busy: Busy::default(),
            misses: MissBuf::default(),
            miss_writer,
            room_writer,
            ducking,
            call: CallState::default(),
            barged_at: None,
            turn,
            turn_log: FailLog::default(),
        }
    }

    /// Seconds of audio read so far.
    fn now_s(&self) -> f64 {
        self.audio_n as f64 / SR as f64
    }

    /// Read chunks from stdin until it closes.
    fn run(&mut self) {
        let mut stdin = std::io::stdin().lock();
        let mut buf = vec![0u8; CHUNK * 2];
        while stdin.read_exact(&mut buf).is_ok() {
            self.audio_n += CHUNK;
            let s = decode_pcm(&buf);
            self.step(&s);
        }
        log_event("EOF");
        // the music goes back before the process ends; a crash is left to the next start
        if let Some(d) = &self.ducking {
            d.finish(self.now_s());
        }
    }

    /// Handle one 100 ms chunk. The spotter hears every chunk first, so a keyword hit for this
    /// chunk is known before a capture that ends in it is routed.
    fn step(&mut self, s: &[f32]) {
        let rms = rms_of(s);
        let rdb = db(rms);
        self.watch_mic(s);
        self.update_meter(s, rms);
        // dispatch waits while he is speaking: a capture in progress joins the session
        if self.capture.is_none() {
            self.poll_arm_file();
        }
        self.poll_follow_file();
        self.poll_duck();
        self.poll_call();
        self.close_idle_session();
        self.feed_spotter(s);
        if self.capture.is_some() {
            self.continue_capture(s, rdb);
        } else {
            self.listen_for_sound(s, rdb);
        }
        // Every chunk, during captures too, so the half-second lead-in of a capture that
        // starts right after another one is the audio that really came before it (it used
        // to be stale: the ring was only filled between captures).
        self.remember(s);
    }

    /// No capture is open: follow the noise floor and start a capture on a loud sound.
    fn listen_for_sound(&mut self, s: &[f32], rdb: f32) {
        self.floor.update(rdb);
        self.begin_loud_capture(s, rdb);
    }

    /// Feed the digital-silence watch a chunk (every sample exactly 0.0 counts as silent) and
    /// act on its events.
    fn watch_mic(&mut self, s: &[f32]) {
        let now = self.now_s();
        let all_zero = s.iter().all(|&x| x == 0.0);
        let event = self.silence.feed(all_zero, now);
        // `.mic-state` is decided on a change only and handed to its writer thread, before the
        // unmute command can end: the loop never waits on the disk
        let unix_s = (now_ms() / 1000) as u64;
        if let Some(state) = self.mic_state.on_chunk(event, all_zero, unix_s) {
            if let Some(w) = &self.mic_writer {
                w.state(state);
            }
        }
        // the unmute command runs on a thread of its own: the loop keeps reading
        let _ = on_mic_event(event, now, &self.cfg, self.mic_writer.as_ref(), log_event);
    }

    /// Keep a chunk in the ring buffer, from which a later capture takes its lead-in.
    fn remember(&mut self, s: &[f32]) {
        for x in s {
            if self.ring.len() == RING_S * SR as usize {
                self.ring.pop_front();
            }
            self.ring.push_back(*x);
        }
    }

    /// Add a chunk to the one-second level meter and print it when the second is full.
    fn update_meter(&mut self, s: &[f32], rms: f32) {
        self.meter.rms += (rms * rms) as f64;
        self.meter.peak = s.iter().fold(self.meter.peak, |m, x| m.max(x.abs()));
        self.meter.n += 1;
        if self.meter.n < 10 {
            return;
        }
        let r = db((self.meter.rms / 10.0).sqrt() as f32);
        if self.cfg.levels && r > self.floor.db() + 10.0 {
            log_event(&format!(
                "t={:.0} sound rms={r:.0}dBFS peak={:.0}dBFS floor={:.0}",
                self.now_s(),
                db(self.meter.peak),
                self.floor.db()
            ));
        }
        self.meter = Meter::default();
    }

    /// Add a chunk to the open capture and end it when the speaker stops.
    fn continue_capture(&mut self, s: &[f32], rdb: f32) {
        let speech = self.is_speech(s, rdb);
        // chunks without speech keep feeding the floor: in a capture storm every chunk is
        // inside a capture, and the floor would otherwise move once per capture
        self.floor.update_in_capture(speech, rdb);
        let Some(c) = self.capture.as_mut() else {
            return;
        };
        c.extend_from_slice(s);
        let secs = c.len() as f32 / SR as f32;
        self.note_speaking();
        self.end.push(speech);
        let early = self.tick_partials(secs);
        let turn = if early.is_none() {
            self.turn_verdict()
        } else {
            None
        };
        if let Some(ended) = self.capture_end(secs, early, turn) {
            self.finish_capture(secs, ended);
        } else {
            self.decode_ahead();
        }
    }

    /// `PAUSE_DECODE_S`: decode the open capture once its pause is long enough, ahead of the
    /// close ([`PauseDecode`]). Only a capture of his conversation, or one the spotter hit.
    fn decode_ahead(&mut self) {
        let (conversation, hit) = (
            self.in_conversation(),
            self.hits.any(self.capture_start, self.now_s()),
        );
        let (Some(p), Some(c)) = (self.pause_decode.as_mut(), self.capture.as_ref()) else {
            return;
        };
        let rec = &self.rec;
        let took = p.run(
            c,
            self.end.quiet(),
            self.end.heard(),
            conversation || hit,
            now_ms() as u64,
            |a| transcribe(rec, a),
        );
        if let (Some(s), true) = (took, self.cfg.debug) {
            log_event(&format!("dbg decoded_ahead decode_s={s:.2}"));
        }
    }

    /// Whether the capture ends at this chunk: early (the command `early` is complete and the
    /// silence is confirmed), by the end-of-turn model (`turn`, see [`Listener::turn_verdict`]), by `END_SILENCE_S` of silence, or at `MAX_UTTERANCE_S`.
    fn capture_end(&self, secs: f32, early: Option<Intent>, turn: Option<f32>) -> Option<Ended> {
        if early.is_some() || turn.is_some() {
            let silence_s = self.end.quiet() as f64 * CHUNK_S;
            return Some(Ended {
                by_silence: true,
                silence_s,
                early,
                turn,
            });
        }
        let by_silence = self.end.ended(self.cfg.end_quiet);
        (by_silence || secs >= self.cfg.max_s).then_some(Ended {
            by_silence,
            silence_s: self.cfg.end_silence_s,
            early: None,
            turn: None,
        })
    }

    /// Is he speaking in this chunk: the Silero VAD when there is one, else the level.
    fn is_speech(&self, s: &[f32], rdb: f32) -> bool {
        let Some(v) = &self.vad else {
            return rdb > self.floor.db() + 8.0;
        };
        v.accept_waveform(s);
        // only the live state is used; finished segments would pile up in the queue
        v.clear();
        v.detected()
    }

    /// Start the VAD afresh on the audio a new capture begins with; true when it already
    /// hears speech in that audio.
    fn seed_vad(&self, c: &[f32]) -> bool {
        let Some(v) = &self.vad else {
            return false;
        };
        v.reset();
        v.accept_waveform(c);
        v.clear();
        v.detected()
    }

    /// Decode the open capture so far (a partial transcript) at most once for this chunk, for
    /// whichever of the two users wants one: barge-in ([`Listener::barge_due`]) and the early
    /// close ([`Listener::early_due`]). Returns the command that closes the capture early, if any.
    fn tick_partials(&mut self, secs: f32) -> Option<Intent> {
        let barge = self.barge_due(secs);
        let early = self.early_due(secs);
        if barge || early {
            let partial = self.partial_decode();
            if barge {
                self.try_barge_in(&partial);
            }
            if self.cfg.early.on {
                let conversation = self.in_conversation();
                self.early.record(secs as f64, &partial, conversation);
            }
        }
        self.early_verdict(secs)
    }

    /// The partial transcript of the open capture, lower case; under `LISTEN_DEBUG` it is logged.
    fn partial_decode(&self) -> String {
        let Some(c) = &self.capture else {
            return String::new();
        };
        let partial = self
            .without_ack(transcribe(&self.rec, c))
            .unwrap_or_default()
            .to_lowercase();
        if self.cfg.debug {
            log_event(&format!("dbg partial={partial:?}"));
        }
        partial
    }

    /// Barge-in checkpoints: at 1.2 s and 2.4 s into the utterance. True when this chunk is one
    /// and a partial is wanted: Iris is speaking (the relay keeps `.speaking`).
    fn barge_due(&mut self, secs: f32) -> bool {
        if self.barge_checks >= 2 || secs < 1.2 * (self.barge_checks + 1) as f32 {
            return false;
        }
        self.barge_checks += 1;
        let (Some(sp), Some(_)) = (&self.cfg.speaking_file, &self.cfg.barge_file) else {
            return false;
        };
        Path::new(sp).exists()
    }

    /// Barge-in: once a partial transcript of the utterance holds her name (Iris), starts with a
    /// "Friday" wake or holds a stop word, write `.barge` so the relay stops talking: kind `stop`
    /// when the partial already is a whole stop phrase or leads with one, `hold` for a whole hold
    /// phrase, else `name` (she stops talking, nothing is cancelled). The utterance is often
    /// still open at the first checkpoint ("Stop." is shorter than the lead-in and the closing
    /// silence), so the final transcript alone would come after the relay let the request go.
    /// Other speech (a TV) does not
    /// interrupt her. With `STOP_HOLD` off the kind is always `name`.
    fn try_barge_in(&mut self, partial: &str) {
        if self.cfg.barge_file.is_none() {
            return;
        }
        let kind = if self.cfg.stop_hold {
            partial_barge(partial)
        } else {
            barge_words(partial).then_some(BargeKind::Name)
        };
        let Some(kind) = kind else {
            return;
        };
        // as today, one barge per utterance, then no more partial checks
        self.barge_checks = 2;
        self.barged_at = Some((self.capture_start, kind));
        self.put_barge(kind);
    }

    /// Write `.barge` with `kind` (never weakening what is there) and log `BARGE <kind>`, the
    /// kind the file holds afterwards; `None` when it could not be written (logged as
    /// `BARGE failed (<error>)`). With `STOP_HOLD` off the file is empty and the line is
    /// `BARGE-IN`, as before the kinds existed.
    fn put_barge(&self, kind: BargeKind) -> Option<BargeKind> {
        let bf = self.cfg.barge_file.as_ref()?;
        let now = self.now_s();
        if !self.cfg.stop_hold {
            let _ = std::fs::write(bf, b"");
            log_event(&format!("t={now:.1} BARGE-IN"));
            return Some(BargeKind::Name);
        }
        match spool::write_barge(Path::new(bf), kind) {
            Ok(held) => {
                log_event(&format!("t={now:.1} BARGE {}", held.as_str()));
                Some(held)
            }
            Err(e) => {
                log_event(&format!("t={now:.1} BARGE failed ({e})"));
                None
            }
        }
    }

    /// The stop and hold phrases of a finished utterance ([`barge_action`] is the rule), heard
    /// while she speaks (`.speaking`, or a barge-in written for this very capture), while a
    /// request works in silence (`.pending`) or while the listener holds a session with a
    /// command in it that is not spooled yet. A whole phrase is written to `.barge` and its route
    /// becomes [`Route::Barge`], so it is never spooled and never a request; a leading stop
    /// phrase writes `stop` and the utterance routes as before. `start` is the audio time the
    /// capture began, for the busy count. Outside the windows, with `STOP_HOLD` off, in call mode
    /// or when `.barge` cannot be written, the decision is returned as it came.
    fn apply_barge(&mut self, mut d: Decision, text: &str, start: f64) -> Decision {
        if !self.cfg.stop_hold || self.cfg.barge_file.is_none() || self.call_on() {
            return d;
        }
        let exists = |name: &str| {
            spool_file(&self.cfg.spool_dir, name).is_some_and(|f| Path::new(&f).exists())
        };
        let ctx = BargeCtx {
            talking: exists(".speaking")
                || self
                    .barged_at
                    .is_some_and(|(at, _)| at == self.capture_start),
            pending: exists(".pending"),
            session: self
                .session
                .as_ref()
                .is_some_and(|s| !s.text().trim().is_empty()),
            busy: self.busy.is_busy(start, self.cfg.busy_s),
            ignored: d.route == Route::Ignored,
        };
        match barge_action(text, ctx) {
            BargeAction::Consume(kind) => {
                if self.put_barge(kind).is_some() {
                    d.route = Route::Barge(kind);
                }
            }
            BargeAction::Drop => d.route = Route::Barge(BargeKind::Stop),
            BargeAction::Lead(kind) => {
                self.put_barge(kind);
            }
            BargeAction::None => {}
        }
        d
    }

    /// A consumed stop phrase also drops the open session that is not spooled yet ("Iris, check
    /// my mail" ... "never mind"): without a command nothing reaches the relay. Logged without
    /// the text. A hold leaves the session alone.
    fn on_barge(&mut self, kind: BargeKind, now: f64) {
        if drop_session_on_stop(&mut self.session, kind) {
            log_event(&format!("t={now:.1} SESSION dropped (stop)"));
        }
    }

    /// Whether the capture belongs to his own wake or follow conversation: such a session is
    /// open, or a follow window (not an answer window) covered the start of the capture.
    fn in_conversation(&self) -> bool {
        let own = self
            .session
            .as_ref()
            .is_some_and(|s| s.view().is_conversation());
        own || (!self.window.armed() && self.window.covers(self.capture_start))
    }

    /// Whether the early close wants a partial at this chunk ([`EarlyState::poll_due`]).
    fn early_due(&self, secs: f32) -> bool {
        self.early.poll_due(
            &self.cfg.early,
            secs as f64,
            self.end.quiet(),
            self.in_conversation(),
            self.end.heard(),
            self.hits.any(self.capture_start, self.now_s()),
        )
    }

    /// The command to close the capture on at this chunk, if the latest partial is a complete
    /// one and the silence that confirms it has come ([`EarlyState::decide`]).
    fn early_verdict(&mut self, secs: f32) -> Option<Intent> {
        let quiet = self.end.quiet();
        match self.early.decide(&self.cfg.early, secs as f64, quiet) {
            EarlyAction::Close(intent) => Some(intent),
            _ => None,
        }
    }

    /// Close the capture: collect the spotter's last hits, transcribe it (unless it held no
    /// speech), then restart the spotter stream.
    /// `ended` says how it closed (see [`heard_at_ms`]); an early close logs `EARLY` and, once
    /// the final transcript is routed, spools the session at once ([`Listener::dispatch_early`]).
    fn finish_capture(&mut self, secs: f32, ended: Ended) {
        let Some(c) = self.capture.take() else {
            return;
        };
        // read before the spotter flush and the decode, which are not part of his speech
        let heard_ms = heard_at_ms(now_ms() as u64, ended.by_silence, ended.silence_s);
        if let Some(intent) = &ended.early {
            let line = format!(
                "t={:.1} EARLY intent={} after_s={secs:.1}",
                self.now_s(),
                intent.name
            );
            log_event(&line);
        }
        // Safety margin, not covered by a test: on the 29 real calls every hit arrived before
        // the capture closed, so the flush has not yet been seen to add one.
        self.flush_spotter();
        let now = self.now_s();
        let hit = self.hits.take(now - secs as f64, now);
        if skip_decode(self.vad.is_some(), self.end.heard()) {
            log_event(&format!("t={now:.1} ignored (no speech)"));
        } else {
            let pushes = self.pushes();
            let room = self.handle_utterance(&c, secs, hit, heard_ms);
            if joined_after_early(&ended, pushes, self.pushes()) {
                match ended.turn {
                    Some(p) => self.dispatch_turn(ended.silence_s, p),
                    None => self.dispatch_early(ended.silence_s),
                }
            }
            // after the spool write of a wake, which the room log must never delay
            if let (Some(w), Some(job)) = (&self.room_writer, room) {
                w.send(job);
            }
        }
        self.stream = self.kws.create_stream();
        log_event("LISTENING");
    }

    /// `text` of the open capture with the acknowledgement clip's words cut off when the
    /// capture overlaps the clip ([`AckPlay::command_in`]); `None` when only the clip is left.
    fn without_ack(&self, text: String) -> Option<String> {
        match self.ack_play {
            Some(ack) => ack.command_in(&text, self.capture_sound, self.cfg.ack_tail),
            None => Some(text),
        }
    }

    /// Commands pushed into the open session so far (0 with none open).
    fn pushes(&self) -> u32 {
        self.session.as_ref().map_or(0, |s| s.pushes)
    }

    /// After an early close: the final transcript joined the open session. When the session is
    /// now a command that may be spooled at once ([`Session::confirm_early`]) it is, without
    /// waiting for `DISPATCH_S`; else (the final decode read something else) it waits and is
    /// dispatched as usual, its `SESSION` line still giving the silence the capture waited.
    fn dispatch_early(&mut self, silence_s: f64) {
        let now = self.now_s();
        let confirmed = self
            .session
            .as_mut()
            .is_some_and(|s| s.confirm_early(silence_s));
        if confirmed {
            self.dispatch_session(now);
        } else {
            log_event(&format!(
                "t={now:.1} EARLY unconfirmed (final text is not a finished command)"
            ));
        }
    }

    /// After a close by the end-of-turn model: the final transcript joined the open session.
    /// With a command in it the session is spooled at once, skipping `DISPATCH_S`; a bare wake
    /// (no command yet) stays open for the command that follows.
    fn dispatch_turn(&mut self, silence_s: f64, p: f32) {
        let now = self.now_s();
        let ready = self.session.as_mut().is_some_and(|s| {
            s.mark_turn(silence_s, p);
            s.has_text()
        });
        if ready {
            self.dispatch_session(now);
        }
    }

    /// The end-of-turn check (`TURN`): at the pause of `TURN_PAUSE_S`, in a capture that belongs
    /// to a wake or follow conversation (or carries a keyword-spotter hit, so may be a wake), ask
    /// the scorer whether the turn is finished. `Some(p)` closes the capture now. Any failure,
    /// and a score under `TURN_THRESHOLD`, leave the capture to the timers (`END_SILENCE_S`, then
    /// `DISPATCH_S`) exactly as without `TURN`.
    fn turn_verdict(&mut self) -> Option<f32> {
        let client = self.turn.as_ref()?;
        let (quiet, heard, now) = (self.end.quiet(), self.end.heard(), self.now_s());
        let (conversation, hit) = (
            self.in_conversation(),
            self.hits.any(self.capture_start, now),
        );
        let audio = self.capture.as_deref()?;
        let v = turn::decide(
            &self.cfg.turn,
            audio.len() as f64 / SR as f64,
            quiet,
            heard,
            || conversation || hit,
            || client.score(audio),
        );
        if let Some(line) = v.asked.as_ref().and_then(|r| self.turn_log.note(r)) {
            log_event(&format!("t={now:.1} {line}"));
        }
        v.close
    }

    /// Transcribe a finished capture. `None` when there is nothing to route: it held only the
    /// acknowledgement clip, or the listener only logs speech (`WAKE_TEXT` unset). Otherwise the
    /// text, the audio time and the decode fields the log lines carry.
    fn decoded(&mut self, c: &[f32], secs: f32, heard_ms: u64) -> Option<(String, f64, String)> {
        let t1 = Instant::now();
        // this is only reached for a capture the VAD heard speech in (or with no VAD at all)
        let quiet = self.end.quiet();
        let held = self
            .pause_decode
            .as_mut()
            .and_then(|p| p.take(c.len(), quiet));
        // the seconds the early decode took: `decode_s` is then only what the close waited
        let ahead = held
            .as_ref()
            .map_or(String::new(), |a| format!(" ahead_s={:.2}", a.decode_s));
        let heard_ms = match (&self.pause_decode, &held) {
            (Some(p), Some(a)) => p.heard_at_ms(a),
            _ => heard_ms,
        };
        let (text, retried) = decode_retrying(
            |a| held_or_decode(held.as_ref(), c.len(), a, |a| transcribe(&self.rec, a)),
            c,
            self.vad.is_some(),
        );
        let now = self.now_s();
        let decode_s = t1.elapsed().as_secs_f64();
        let Some(text) = self.without_ack(text) else {
            log_event(&format!(
                "t={now:.1} ignored (acknowledgement) audio_s={secs:.1} decode_s={decode_s:.2}"
            ));
            return None;
        };
        self.utt_decode_s = decode_s;
        self.utt_heard_ms = heard_ms;
        let retry = if retried { " retry=1" } else { "" };
        let dec = format!("audio_s={secs:.1} decode_s={decode_s:.2}{ahead}{retry}");
        if !self.cfg.wake_text {
            log_event(&format!("t={now:.1} SPEECH {dec} text={:?}", text.trim()));
            return None;
        }
        Some((text, now, dec))
    }

    /// Transcribe a finished utterance and route it by what it says. `hit` says whether the
    /// spotter fired inside the utterance's window. Returns the room-log job for it, to be sent
    /// once the utterance has been acted on ([`Listener::room_job`]).
    fn handle_utterance(
        &mut self,
        c: &[f32],
        secs: f32,
        hit: bool,
        heard_ms: u64,
    ) -> Option<roomlog::Job> {
        let (text, now, dec) = self.decoded(c, secs, heard_ms)?;
        let start = now - secs as f64;
        let decision = route_utterance_kws(
            &text,
            secs as f64,
            start,
            &self.window,
            self.session.as_ref().map(Session::view),
            &self.cfg.limits,
            KwsGate {
                mode: self.cfg.kws_mode,
                hit,
            },
        );
        let decision = self.apply_barge(decision, &text, start);
        self.log_gate(&decision, hit, now);
        if self.call_on() && !call_passes(&decision.route, &text) {
            self.on_call_dropped(&decision.route, decision.strength, now);
            return None;
        }
        let room = self.room_job(&text, &decision, c);
        // the only place a wake phrase opens or extends the follow window
        self.window.after(&decision.route, now, self.cfg.follow_s);
        if let Some(spoken) = room::busy_entry(&decision.route, &text) {
            self.busy.record(now, spoken);
        }
        self.act_on(decision, &text, c, (start, now), &dec);
        room
    }

    /// `ROOM_DIR`: the job that keeps the audio and a json line of this decoded utterance,
    /// whatever its route; `None` when the room is not logged or call mode is on (the audio holds
    /// the other party's voice). It is a copy, made before the decision is consumed, and sent to
    /// the writer thread only after [`Listener::act_on`], so the room log never delays a wake.
    fn room_job(&self, text: &str, d: &Decision, c: &[f32]) -> Option<roomlog::Job> {
        self.room_writer.as_ref()?;
        roomlog::target(&self.cfg.room_dir, self.call.on())?;
        Some(roomlog::Job {
            text: text.to_string(),
            route: d.route.clone(),
            name_at: d.name_at,
            name_mid: d.name_mid,
            speaking: self.speaking_seen,
            heard_ms: self.utt_heard_ms,
            audio: c.to_vec(),
        })
    }

    /// Hand a routed utterance to its handler. `span` is the audio time its capture began and
    /// the time now; `dec` the decode fields for the log line.
    fn act_on(&mut self, decision: Decision, text: &str, c: &[f32], span: (f64, f64), dec: &str) {
        let (start, now) = span;
        match decision.route {
            Route::WakeCommand(cmd) => {
                // a call_start's audio may hold the far end: no missed-try clips either
                let keep = !is_call_start(&cmd);
                let wake = self
                    .wake_seen(decision.strength, start, now, keep)
                    .with_name_at(decision.name_at);
                self.on_wake_command(text, c, now, dec, cmd, wake);
            }
            Route::BareWake => {
                let wake = self
                    .wake_seen(decision.strength, start, now, true)
                    .with_name_at(decision.name_at);
                self.on_bare_wake(text, c, now, dec, wake);
            }
            Route::FollowUp => self.on_follow_up(text, c, now, dec),
            Route::Heard => self.on_heard(text, c, now),
            Route::Ignored => self.on_ignored(text, c, now, (dec, decision.name_mid)),
            // already written to `.barge` and logged by `apply_barge`; a stop drops the open session
            Route::Barge(kind) => self.on_barge(kind, now),
        }
    }

    /// A wake of `strength` whose capture began at audio time `start` was heard at `now`: hand
    /// the empty captures that came just before it to the `MISS_DIR` writer (the room's other
    /// audio is not kept here; `ROOM_DIR` is the only other place it goes), and return how it was heard: its strength, how many utterances
    /// without a wake phrase ended in the `WAKE_BUSY_S` before it and how many of those had
    /// words. A weak wake over other talk ([`WakeInfo::over_other_talk`]) is most likely the TV
    /// or a call, and the empty captures before it are not his tries: they are dropped.
    fn wake_seen(
        &mut self,
        strength: Option<WakeStrength>,
        start: f64,
        now: f64,
        keep: bool,
    ) -> WakeInfo {
        let clips = self.misses.take_for_wake(start, self.cfg.miss_window_s);
        let info = wake_info(strength, &self.busy, start, self.cfg.busy_s);
        // call mode keeps no audio at all: the clips are forgotten, not written
        if let (Some(writer), true, false) = (&self.miss_writer, keep, self.call.on()) {
            writer.send(now, clips_to_keep(&info, clips));
        }
        info
    }

    /// `KWS_MODE=shadow`: one line per wake with its strength and whether the spotter heard it,
    /// so recall and false wakes can be compared with and without the gate. `enforce`: one line
    /// per weak wake it set aside. No transcript in either.
    fn log_gate(&self, d: &Decision, hit: bool, now: f64) {
        let (Some(strength), Some(rule)) = (d.strength, d.rule) else {
            return;
        };
        let kws = if hit { "yes" } else { "no" };
        let (strength, rule) = (strength.as_str(), rule.as_str());
        let at = name_at_field(d.name_at);
        match self.cfg.kws_mode {
            KwsMode::Shadow => log_event(&format!(
                "t={now:.1} SHADOW {strength} wake kws={kws} rule={rule}{at}"
            )),
            KwsMode::Enforce if d.dropped => log_event(&format!(
                "t={now:.1} ENFORCE {strength} wake dropped kws={kws} rule={rule}{at}"
            )),
            _ => {}
        }
    }

    /// Keep an utterance of his own wake or follow conversation for training when SAVE_DIR
    /// is set. `kind` is `wake` for the wake phrase's utterance and `command` for a follow-up.
    fn save_conversation(&self, kind: &str, text: &str, c: &[f32]) {
        if self.call.on() {
            return; // call audio is the other party's voice: never kept
        }
        if let Some(d) = &self.cfg.save_dir {
            save_sample(d, kind, text.trim(), c);
        }
    }

    /// The open session, created empty if there is none; `in_follow` says whether a new
    /// one is opened by speech in a follow window.
    fn open_session(&mut self, in_follow: bool) -> &mut Session {
        self.session.get_or_insert_with(|| Session {
            opened_in_follow: in_follow,
            ..Session::default()
        })
    }

    /// The open session, marked as holding a wake phrase.
    fn wake_session(&mut self) -> &mut Session {
        let ss = self.open_session(false);
        ss.woke = true;
        ss
    }

    /// A wake phrase followed by a command in the same utterance.
    fn on_wake_command(
        &mut self,
        text: &str,
        c: &[f32],
        now: f64,
        dec: &str,
        cmd: String,
        wake: WakeInfo,
    ) {
        if !is_call_start(&cmd) {
            self.save_conversation("wake", text, c);
        }
        let (heard_ms, decode_s) = (self.utt_heard_ms, self.utt_decode_s);
        let ss = self.wake_session();
        ss.note_wake(wake);
        ss.push(cmd.clone(), c, now);
        ss.timed(heard_ms, decode_s);
        log_event(&format!(
            "t={now:.1} WAKE {dec} command={cmd:?}{}",
            name_at_field(wake.name_at)
        ));
        self.begin_call_if_started(now);
    }

    /// A wake phrase alone: acknowledge, turn the music down and wait for the command. Only her
    /// name is answered out loud: a weak wake ([`WakeInfo::silent`]) plays no clip and turns no
    /// music down, but still opens the follow window (in [`Listener::handle_utterance`]) and
    /// waits for the command, silently. The session is marked `bare` only for a name wake
    /// (`wake.strength`) whose acknowledgement clip really played.
    fn on_bare_wake(&mut self, text: &str, c: &[f32], now: f64, dec: &str, wake: WakeInfo) {
        self.save_conversation("wake", text, c);
        // call mode: no ack, no duck and no audio kept, but a `call_end` may still follow
        let call = self.call.on();
        let plan = plan_bare_wake(call, &wake);
        let acked = plan.ack && self.play_ack(now);
        let ss = self.wake_session();
        ss.note_wake(wake);
        let audio: &[f32] = if call { &[] } else { c };
        ss.bare_wake(audio, bare_wake_counts(Some(wake.strength), acked));
        log_event(&format!(
            "t={now:.1} WAKE {dec} (waiting for command){}",
            name_at_field(wake.name_at)
        ));
        if plan.duck {
            self.duck(now);
        }
    }

    /// ACK_WAV + ACK_SINK: after a bare wake phrase, say a short "Yes?" so he knows she heard.
    /// The mic stays open: the clip is remembered ([`AckPlay`]) and a capture that overlaps it
    /// has the clip's words cut off its transcript ([`Listener::without_ack`]), so the ack is
    /// never taken as a command and speech he starts over it is not lost.
    /// True when the clip was started; false when it was skipped (she is speaking, no clip is
    /// set or readable) or the player could not start.
    fn play_ack(&mut self, now: f64) -> bool {
        // no ack while Iris is already talking (replies stay one at a time)
        let talking = self
            .cfg
            .speaking_file
            .as_ref()
            .is_some_and(|f| Path::new(f).exists());
        let Some((src, sink)) = self.cfg.ack.as_ref().filter(|_| !talking) else {
            return false;
        };
        let Some((wav, ack_len)) = pick_ack(src) else {
            return false;
        };
        let started = spawn_player(sink, &wav);
        self.ack_play = started.then_some(AckPlay {
            start: now,
            len: ack_len,
        });
        started
    }

    /// Speech without a wake phrase: inside the window a wake or the relay opened, or the
    /// next phrase of a wake or follow session still open. It joins the open session (or
    /// starts one) but leaves the window as it is. It is saved for training only when the
    /// session is his own wake or follow conversation; speech in an answer window that no
    /// wake or follow session backs may be the TV and is never kept for training.
    fn on_follow_up(&mut self, text: &str, c: &[f32], now: f64, dec: &str) {
        // the window keeps its kind: a follow-up to an armed session is still armed-only
        let in_follow = !self.window.armed();
        let (heard_ms, decode_s) = (self.utt_heard_ms, self.utt_decode_s);
        let ss = self.open_session(in_follow);
        ss.push(text.trim().to_string(), c, now);
        ss.timed(heard_ms, decode_s);
        let conversation = ss.view().is_conversation();
        let starts_call = self.session_starts_call();
        if conversation && !starts_call {
            self.save_conversation("command", text, c);
        }
        log_event(&format!(
            "t={now:.1} COMMAND {dec} command={:?}",
            text.trim()
        ));
        self.begin_call_if_started(now);
    }

    /// A short media command with no wake phrase ("stop the song"), outside any wake or
    /// follow window and with no wake or follow session open: spooled at once as its own
    /// session. It never joins the open session, plays no ack, is not saved for training and
    /// does not touch the window.
    fn on_heard(&self, text: &str, c: &[f32], now: f64) {
        let text = text.trim();
        let meta = SpoolMeta {
            heard_ms: self.utt_heard_ms,
            ..SpoolMeta::default()
        };
        let extras = Extras::of(self.cfg.early.on);
        let written = match &self.cfg.spool_dir {
            Some(d) => write_spool(d, text, c, Origin::Heard, &meta, extras),
            None => Ok(Spooled::unwritten()),
        };
        let lines = spool_report(now, written, |_| {
            format!(
                "t={now:.1} HEARD audio_s={:.1} text={text:?} origin={}",
                c.len() as f32 / SR as f32,
                Origin::Heard.as_str()
            )
        });
        lines.iter().for_each(|line| log_event(line));
    }

    /// Speech without a wake phrase that is in no window, joins no session and is not a
    /// media command: dropped. An empty transcript is also remembered for `MISS_DIR`. `why` is
    /// the decode fields for the log line and whether her name stood in the middle of a sentence,
    /// which the line says instead of "no wake phrase".
    fn on_ignored(&mut self, text: &str, c: &[f32], now: f64, why: (&str, bool)) {
        let (dec, name_mid) = why;
        if room::is_miss(text) && !self.call.on() {
            // EMPTY_DIR (debug only): keep utterances that transcribed to nothing
            if let Some(d) = &self.cfg.empty_dir {
                save_sample(d, "empty", "", c);
            }
            // MISS_DIR: it may have been a wake that was not understood; kept in memory only,
            // and written out if a wake follows soon
            if self.cfg.miss_dir.is_some() {
                self.misses.keep(now, c);
            }
        }
        // WAKE_DEBUG=1: also print the transcript of utterances without a wake phrase
        let mid = if name_mid { " (name mid-sentence)" } else { "" };
        if self.cfg.wake_debug {
            log_event(&format!(
                "t={now:.1} ignored{mid} {dec} text={:?}",
                text.trim()
            ));
        } else if name_mid {
            log_event(&format!("t={now:.1} ignored{mid} {dec}"));
        } else {
            log_event(&format!("t={now:.1} ignored (no wake phrase) {dec}"));
        }
    }

    /// The relay touches `.arm` when it puts a yes/no question to him: take the next
    /// utterance without the wake word. Polled twice a second. When his own wake or follow
    /// window is open it only gets longer and stays a follow window (no answer window and no
    /// armed session), so what he says in it is not taken for background speech.
    fn poll_arm_file(&mut self) {
        let Some(a) = &self.cfg.arm_file else {
            return;
        };
        if self.audio_n % (SR as usize / 2) < CHUNK && std::fs::remove_file(a).is_ok() {
            let now = self.now_s();
            if self.call_on() {
                log_event(&format!("t={now:.1} CALL ignored .arm"));
                return;
            }
            self.window.arm(now, self.cfg.arm_s);
            if self.window.armed() {
                self.open_session(false);
                log_event(&format!("t={now:.1} ARMED (answer without wake word)"));
            } else {
                log_event(&format!(
                    "t={now:.1} ARMED (follow window kept, now ends t={:.1})",
                    self.window.end()
                ));
            }
        }
    }

    /// The relay touches `.follow` once a reply has been spoken to the end: his follow-up
    /// needs no wake word for FOLLOW_S seconds, as after a wake phrase. Polled twice a second,
    /// also while a capture is open (an utterance he began as she finished is covered: the
    /// window is checked against when it started). Opens no session: his words do. An open
    /// answer window is left alone, see [`Window::follow`].
    fn poll_follow_file(&mut self) {
        let Some(f) = &self.cfg.follow_file else {
            return;
        };
        if self.audio_n % (SR as usize / 2) < CHUNK && std::fs::remove_file(f).is_ok() {
            let now = self.now_s();
            if self.call_on() {
                log_event(&format!("t={now:.1} CALL ignored .follow"));
                return;
            }
            let before = self.window;
            self.window.follow(now, self.cfg.follow_s);
            if self.window == before && self.window.armed() {
                log_event(&format!("t={now:.1} FOLLOW (answer window kept)"));
            } else {
                log_event(&format!(
                    "t={now:.1} FOLLOW (reply spoken, window ends t={:.1})",
                    self.window.end()
                ));
            }
        }
    }

    /// Whether call mode is on: the relay's `.call` (`SPOOL_DIR`) holds a time in the future.
    /// The file is read at most once a second ([`CallState`]); the first sight of call mode
    /// starting or ending is logged as `CALL on until <unix s>` or `CALL off`. Without a
    /// `SPOOL_DIR` there is no call mode.
    fn call_on(&mut self) -> bool {
        let path = spool_file(&self.cfg.spool_dir, CALL_FILE);
        let (now, unix) = (self.now_s(), now_ms() as f64 / 1000.0);
        let (on, change) = self.call.poll_file(now, unix, || {
            path.and_then(|p| std::fs::read_to_string(p).ok())
        });
        match change {
            Some(CallChange::On(until)) => {
                // a wake that came just before call mode must not be kept as a missed try
                self.misses = MissBuf::default();
                log_event(&format!("t={now:.1} CALL on until {until:.0}"));
            }
            Some(CallChange::Off) => log_event(&format!("t={now:.1} CALL off")),
            None => {}
        }
        on
    }

    /// Twice a second, so call mode is seen to start and end without any speech.
    fn poll_call(&mut self) {
        if self.audio_n % (SR as usize / 2) < CHUNK {
            self.call_on();
        }
    }

    /// Speech that call mode stops: one line (no transcript), nothing opened, played, ducked,
    /// saved or spooled. A wake that said her name (`strength`) also touches `.call-wake`, so
    /// the relay can tell the room that call mode is on and how to end it.
    fn on_call_dropped(&self, route: &Route, strength: Option<WakeStrength>, now: f64) {
        let what = match route {
            Route::WakeCommand(_) => "wake",
            Route::FollowUp => "follow-up",
            _ => "heard",
        };
        log_event(&format!("t={now:.1} CALL dropped {what}"));
        let firm = strength == Some(WakeStrength::Name);
        if let (true, Route::WakeCommand(_), Some(f)) =
            (firm, route, spool_file(&self.cfg.spool_dir, CALL_WAKE_FILE))
        {
            let _ = std::fs::write(f, b"");
        }
    }

    /// Whether the open session's command starts with a `call_start` phrase.
    fn session_starts_call(&self) -> bool {
        self.session.as_ref().is_some_and(|s| {
            relay_intent(&s.text(), s.origin()).is_some_and(|i| i.name == "call_start")
        })
    }

    /// The open session says "I'm on a call ...": spool it at once, take no more speech (the
    /// far end is probably still talking), open no follow window, and treat call mode as on
    /// from now until the relay's `.call` appears (or [`iris_listen::CALL_ASSUME_S`] pass).
    fn begin_call_if_started(&mut self, now: f64) {
        if !self.session_starts_call() {
            return;
        }
        self.dispatch_session(now);
        self.window = Window::closed();
        self.misses = MissBuf::default();
        if self.call.assume(now) {
            log_event(&format!("t={now:.1} CALL assumed on (call_start heard)"));
        }
    }

    /// Turn the music down (a wake, or a session that goes to the models). The decision and
    /// the `soloist` calls are on a worker thread: this only sends it a message.
    fn duck(&self, now: f64) {
        if let Some(d) = &self.ducking {
            d.duck(now);
        }
    }

    /// Twice a second: give the music its volume back once nothing is going on any more
    /// ([`Ducking::poll`]). Nothing is going on when no wake or follow session is open, no
    /// follow or answer window covers now or the start of the open capture, and the relay has
    /// neither `.speaking` nor `.pending` ([`duck::activity`]). A capture of the music or the
    /// room with no wake phrase, outside any window, does not count.
    fn poll_duck(&mut self) {
        if self.ducking.is_none() || self.audio_n % (SR as usize / 2) >= CHUNK {
            return;
        }
        let now = self.now_s();
        let exists = |name: &str| {
            spool_file(&self.cfg.spool_dir, name).is_some_and(|f| Path::new(&f).exists())
        };
        let activity = duck::activity(
            self.capture.is_some().then_some(self.capture_start),
            self.session.as_ref().map(Session::view),
            &self.window,
            now,
            exists(".speaking"),
            exists(".pending"),
        );
        if let Some(d) = self.ducking.as_mut() {
            d.poll(now, activity);
        }
    }

    /// Spool the open session DISPATCH_S (DISPATCH_FINAL_S when its text ends a sentence, see
    /// [`take_due_session`]) after its last utterance, so a command goes out at once, but never
    /// while a capture that has heard speech is open and can join it: he is still talking and the
    /// utterance joins the session. A session that holds `SESSION_MAX_S` takes no more speech, so
    /// it does not wait for a capture that began after the window. Until the dispatch, speech
    /// without a wake phrase joins a wake or follow session even after its window ended
    /// (SESSION_MAX_S bounds that); speech inside the FOLLOW_S window after the dispatch starts a
    /// new session, and after that window it is ignored, so the rest of a request split by a pause
    /// longer than the wait is lost. A session with no command (a bare wake or an answer window)
    /// closes when that window ends.
    fn close_idle_session(&mut self) {
        let now = self.now_s();
        let talking = self.capture.is_some() && self.end.heard();
        let due = take_due_session(
            &mut self.session,
            now,
            &self.window,
            talking.then_some(self.capture_start),
            self.cfg.limits.session_max_s,
            (self.cfg.dispatch_s, self.cfg.dispatch_final_s),
        );
        if let Some(sess) = due {
            self.dispatch(sess, now);
        }
    }

    /// Take the open session and write it to the spool, logging its `SESSION` line.
    fn dispatch_session(&mut self, now: f64) {
        if let Some(sess) = self.session.take() {
            self.dispatch(sess, now);
        }
    }

    /// Write the session `sess`, already out of its slot, to the spool, logging its `SESSION` line.
    fn dispatch(&mut self, sess: Session, now: f64) {
        let text = sess.text();
        if self.call_on() && !text.trim().is_empty() && !call_passes(&Route::WakeCommand(text), "")
        {
            // belt and braces: nothing but a `call_end` is spooled in call mode
            log_event(&format!("t={now:.1} CALL dropped session"));
            return;
        }
        if sess.ducks() && !self.call.on() {
            self.duck(now);
        }
        let lines = spool_session(
            self.cfg.spool_dir.as_deref(),
            &sess,
            now,
            self.cfg.end_silence_s,
            self.cfg.early.on,
        );
        lines.iter().for_each(|line| log_event(line));
    }

    /// LISTEN_ALL / WAKE_TEXT: any loud sound starts a capture, with half a second of lead-in.
    /// Returns true when a capture began.
    fn begin_loud_capture(&mut self, s: &[f32], rdb: f32) -> bool {
        if !(self.cfg.all && self.floor.triggers(rdb)) {
            return false;
        }
        let skip = self.ring.len().saturating_sub(SR as usize / 2);
        let mut c: Vec<f32> = self.ring.iter().skip(skip).copied().collect();
        c.extend_from_slice(s);
        // without a VAD the level that started the capture is itself the speech evidence
        let heard = self.seed_vad(&c) || self.vad.is_none();
        let start_s = c.len() as f64 / SR as f64;
        self.capture_start = self.now_s() - start_s;
        self.capture_sound = self.now_s() - CHUNK_S;
        self.early = EarlyState::new(start_s);
        self.capture = Some(c);
        self.end = Endpoint::new(true);
        if heard {
            self.end.push(true);
        }
        self.barge_checks = 0;
        self.speaking_seen = false;
        self.note_speaking();
        true
    }

    /// Remember that Iris is speaking (`.speaking` exists in `SPOOL_DIR`) at this chunk of the
    /// open capture, for the room log's `speaking` key. A stat per chunk, only until it is seen.
    fn note_speaking(&mut self) {
        if !self.speaking_seen {
            self.speaking_seen = self
                .cfg
                .speaking_file
                .as_ref()
                .is_some_and(|f| Path::new(f).exists());
        }
    }

    /// Feed one chunk to the keyword spotter, during a capture too.
    fn feed_spotter(&mut self, s: &[f32]) {
        self.stream.accept_waveform(SR, s);
        self.drain_spotter(self.now_s());
    }

    /// At the end of a capture, give the spotter the silence it needs to finish a word said
    /// just before it: `KWS_TAIL_S` of zeros, stamped after the end of the capture as the
    /// evaluation did, then end the stream. The stream is replaced right after, so the zeros
    /// never mix with live audio.
    fn flush_spotter(&mut self) {
        let silence = vec![0.0f32; CHUNK];
        let end = self.now_s();
        for i in 1..=quiet_chunks(KWS_TAIL_S) {
            self.stream.accept_waveform(SR, &silence);
            self.drain_spotter(end + i as f64 * CHUNK_S);
        }
        self.stream.input_finished();
        self.drain_spotter(end + KWS_TAIL_S);
    }

    /// Decode what the spotter can and take its hits, stamping them with audio time `t`.
    fn drain_spotter(&mut self, t: f64) {
        while self.kws.is_ready(&self.stream) {
            self.kws.decode(&self.stream);
            let Some(r) = self.kws.get_result(&self.stream) else {
                continue;
            };
            if !r.keyword.is_empty() {
                self.on_keyword(t, &r);
            }
        }
    }

    /// The spotter fired: remember the audio time and restart its search.
    fn on_keyword(&mut self, t: f64, r: &KeywordResult) {
        self.kws.reset(&self.stream);
        self.hits.record(t);
        log_event(&format!("t={t:.1} KWS keyword={}", r.keyword));
        if self.cfg.debug {
            log_event(&format!("dbg start={} ts={:?}", r.start_time, r.timestamps));
        }
    }
}

/// `--transcribe <parakeet-dir>`: Parakeet over stdin and stdout until stdin ends.
fn transcribe_mode(dir: &str) -> Result<()> {
    let hotwords = hotwords_from_env()?;
    let rec = build_recognizer(dir, &hotwords)?;
    let mut out = std::io::stdout().lock();
    writeln!(out, "READY {}", hotwords.log_line())?;
    out.flush()?;
    let mut input = std::io::stdin().lock();
    // the caller sends speech (a held button, a saved capture the VAD heard speech in), so an
    // empty decode is retried once with silence around the audio, as in the listener
    serve_transcripts(&mut input, &mut out, |pcm| {
        let (text, retried) = decode_retrying(|a| transcribe(&rec, a), &decode_pcm(pcm), true);
        if retried {
            eprintln!("retry=1");
        }
        text
    })
    .map_err(|e| anyhow!(e))
}

/// `--match`: the wake matcher over stdin, one transcript per line and one [`match_line`] per
/// transcript on stdout, until stdin ends or stdout closes. No models, no audio, no environment.
fn match_mode() -> Result<()> {
    let mut out = std::io::stdout().lock();
    for line in std::io::stdin().lock().split(b'\n') {
        let line = line?;
        let text = String::from_utf8_lossy(&line);
        if writeln!(out, "{}", match_line(text.trim_end_matches('\r'))).is_err() {
            break;
        }
    }
    let _ = out.flush();
    Ok(())
}

/// The start-up `TURN` line: on with its settings, or off.
fn turn_ready_line(t: &TurnCfg) -> String {
    if !t.on() {
        return "TURN off".to_string();
    }
    format!(
        "TURN on pause_s={} threshold={} min_s={} timeout_ms={}",
        t.pause_s,
        t.threshold,
        t.min_s,
        t.timeout.as_millis()
    )
}

fn main() -> Result<()> {
    let a: Vec<String> = std::env::args().collect();
    match a.iter().map(String::as_str).collect::<Vec<_>>()[..] {
        [_, "--transcribe", dir] => transcribe_mode(dir),
        [_, "--match"] => match_mode(),
        [_, _, _, _] => listen(&a),
        _ => bail!(
            "usage: {0} <kws-dir> <keywords.txt> <parakeet-dir>\n       {0} --transcribe <parakeet-dir>\n       {0} --match",
            a.first().map_or("iris-listen", String::as_str)
        ),
    }
}

/// The listener proper: `a` is `[program, <kws-dir>, <keywords.txt>, <parakeet-dir>]`.
fn listen(a: &[String]) -> Result<()> {
    let mut cfg = load_config()?;
    let turn_wanted_without_wake_text =
        !cfg.wake_text && turn::requested(std::env::var("TURN").ok().as_deref());
    let (kws, ready) = build_spotter(&a[1], &a[2], cfg.kws_mode)?;
    let hotwords = hotwords_from_env()?;
    let rec = build_recognizer(&a[3], &hotwords)?;
    log_event(&ready);
    log_event(&hotwords.log_line());
    let vad = cfg.vad_model.as_deref().map(build_vad).transpose()?;
    if vad.is_some() {
        log_event(&format!("VAD silero end_silence_chunks={}", cfg.end_quiet));
    }
    if turn_wanted_without_wake_text {
        log_event("TURN needs WAKE_TEXT");
    }
    if vad.is_none() && cfg.turn.on() {
        // without the VAD a pause is a level guess: the check is not worth its risk there
        log_event("TURN needs VAD_MODEL");
        cfg.turn = TurnCfg::off();
    }
    log_event(&turn_ready_line(&cfg.turn));
    Listener::new(cfg, rec, kws, vad).run();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_listen::NamePos;

    fn on() -> Hotwords {
        Hotwords::On {
            file: "/d/hotwords-iris.txt".into(),
            vocab: "/d/bpe.vocab".into(),
            score: hotwords_score(None).unwrap(),
        }
    }

    #[test]
    fn hotwords_on_sets_every_field_the_boost_needs() {
        let rc = recognizer_config("/m", &on());
        assert_eq!(rc.decoding_method.as_deref(), Some("modified_beam_search"));
        assert_eq!(rc.max_active_paths, 1, "the default of 4 drops words");
        assert_eq!(rc.hotwords_file.as_deref(), Some("/d/hotwords-iris.txt"));
        assert_eq!(
            rc.hotwords_score, 2.5,
            "the Rust default of 0.0 boosts nothing"
        );
        assert_eq!(rc.model_config.modeling_unit.as_deref(), Some("bpe"));
        assert_eq!(rc.model_config.bpe_vocab.as_deref(), Some("/d/bpe.vocab"));
    }

    #[test]
    fn the_model_files_are_the_same_with_and_without_hotwords() {
        let (a, b) = (
            recognizer_config("/m", &on()),
            recognizer_config("/m", &Hotwords::Off("test".into())),
        );
        assert_eq!(a.model_config.tokens.as_deref(), Some("/m/tokens.txt"));
        assert_eq!(a.model_config.tokens, b.model_config.tokens);
        assert_eq!(
            a.model_config.model_type.as_deref(),
            Some("nemo_transducer")
        );
        assert_eq!(
            a.model_config.transducer.encoder.as_deref(),
            Some("/m/encoder.int8.onnx")
        );
    }

    #[test]
    fn without_hotwords_the_decoding_stays_greedy() {
        let rc = recognizer_config("/m", &Hotwords::Off("test".into()));
        assert_eq!(rc.decoding_method, None);
        assert_eq!(rc.hotwords_file, None);
        assert_eq!(rc.model_config.modeling_unit, None);
        assert_eq!(rc.model_config.bpe_vocab, None);
    }

    #[test]
    fn the_unmute_command_runs_through_sh_and_reports_its_exit() {
        assert_eq!(run_unmute("true"), Ok(()));
        assert_eq!(run_unmute("exit 3"), Err("exit 3".to_string()));
        // sh -c, so a pipeline and a quoted argument work
        assert_eq!(run_unmute("echo 'a b' | grep -q 'a b'"), Ok(()));
        // nothing is inherited from stdin: reading it ends at once instead of eating audio
        assert_eq!(run_unmute("[ -z \"$(cat)\" ]"), Ok(()));
        let err = run_unmute("kill -9 $$").unwrap_err();
        assert_eq!(err, "killed by a signal");
    }

    #[test]
    fn the_mic_silent_file_holds_one_word_and_leaves_no_temp_file() {
        let dir = std::env::temp_dir().join(format!("iris-listen-mic-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = format!("{}/.mic-silent", dir.display());
        write_mic_silent(&path, false);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "silent\n");
        write_mic_silent(&path, true);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "unmuted\n");
        assert!(!Path::new(&format!("{path}.tmp")).exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// A config with only the microphone watchdog settings; the rest is default.
    fn mic_cfg(cmd: Option<&str>, file: Option<&str>) -> Config {
        let mut cfg = load_config().expect("the default config loads");
        cfg.mic_unmute_cmd = cmd.map(str::to_string);
        cfg.mic_silent_file = file.map(str::to_string);
        cfg
    }

    /// A log that collects its lines, to give `on_mic_event` and to read afterwards.
    fn collecting_log() -> (
        std::sync::Arc<std::sync::Mutex<Vec<String>>>,
        impl Fn(&str) + Clone + Send + 'static,
    ) {
        let lines = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
        let sink = std::sync::Arc::clone(&lines);
        (lines, move |line: &str| {
            sink.lock().unwrap().push(line.to_string())
        })
    }

    /// The lines `on_mic_event` logs for `event` at audio time `now`, once its thread is done.
    fn mic_lines(event: SilenceEvent, now: f64, cfg: &Config) -> Vec<String> {
        let (lines, log) = collecting_log();
        if let Some(worker) = on_mic_event(event, now, cfg, None, log) {
            worker.join().unwrap();
        }
        let got = lines.lock().unwrap().clone();
        got
    }

    #[test]
    fn a_slow_unmute_command_does_not_hold_up_the_audio_loop() {
        let dir = std::env::temp_dir().join(format!("iris-listen-slow-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = format!("{}/.mic-silent", dir.display());
        let _ = std::fs::remove_file(&file);
        let (lines, log) = collecting_log();
        let silent = SilenceEvent::Silent { secs: 10.0 };
        let start = Instant::now();
        let worker = on_mic_event(
            silent,
            1.0,
            &mic_cfg(Some("sleep 0.6"), Some(&file)),
            None,
            log,
        )
        .expect("the command runs on a thread");
        let waited = start.elapsed();
        assert!(
            waited < Duration::from_millis(300),
            "the audio loop waited {waited:?} for the unmute command"
        );
        // the loop has the silence line at once; the outcome and the file wait for the command
        assert_eq!(
            *lines.lock().unwrap(),
            ["t=1.0 MIC SILENT (digital silence for 10s)"]
        );
        assert!(!Path::new(&file).exists());
        worker.join().unwrap();
        assert_eq!(
            *lines.lock().unwrap(),
            [
                "t=1.0 MIC SILENT (digital silence for 10s)",
                "t=1.0 MIC UNMUTE ran"
            ]
        );
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "unmuted\n");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn the_unmute_outcome_reaches_mic_state_when_the_command_ends() {
        let dir = std::env::temp_dir().join(format!("iris-listen-state-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = format!("{}/.mic-state", dir.display());
        let read = || iris_spool::read_mic_state(Path::new(&path)).unwrap();
        let silent = SilenceEvent::Silent { secs: 10.0 };
        for (cmd, want) in [
            (Some("true"), Some(iris_spool::Unmute::Ran)),
            (Some("exit 2"), Some(iris_spool::Unmute::Failed)),
            (None, Some(iris_spool::Unmute::None)),
        ] {
            // the listener's watch handed `silent` (none yet) to the writer before the command ran
            let (writer, thread) = MicStateWriter::start(path.clone()).unwrap();
            writer.state(iris_spool::MicState {
                level: iris_spool::MicLevel::Silent,
                since: 77,
                unmute: Some(iris_spool::Unmute::None),
            });
            let cfg = mic_cfg(cmd, None);
            let (_, log) = collecting_log();
            if let Some(worker) = on_mic_event(silent, 1.0, &cfg, Some(&writer), log) {
                worker.join().unwrap();
            }
            drop(writer);
            thread.join().unwrap();
            assert_eq!((read().since, read().unmute), (77, want), "{cmd:?}");
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_silent_mic_is_logged_unmuted_and_reported_to_the_relay() {
        let dir = std::env::temp_dir().join(format!("iris-listen-ev-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = format!("{}/.mic-silent", dir.display());
        let silent = SilenceEvent::Silent { secs: 10.0 };
        let word = || std::fs::read_to_string(&file).unwrap();
        let _ = std::fs::remove_file(&file);

        // detect and report only: no command, the relay is told `silent`
        let lines = mic_lines(silent, 42.04, &mic_cfg(None, Some(&file)));
        assert_eq!(lines, ["t=42.0 MIC SILENT (digital silence for 10s)"]);
        assert_eq!(word(), "silent\n");

        // the command ran: `unmuted`
        let lines = mic_lines(silent, 42.04, &mic_cfg(Some("true"), Some(&file)));
        assert_eq!(
            lines,
            [
                "t=42.0 MIC SILENT (digital silence for 10s)",
                "t=42.0 MIC UNMUTE ran"
            ]
        );
        assert_eq!(word(), "unmuted\n");

        // the command failed: back to `silent`
        let lines = mic_lines(silent, 42.04, &mic_cfg(Some("exit 2"), Some(&file)));
        assert_eq!(lines[1], "t=42.0 MIC UNMUTE failed (exit 2)");
        assert_eq!(word(), "silent\n");

        // no spool directory: the lines only, nothing written
        let _ = std::fs::remove_file(&file);
        let lines = mic_lines(silent, 42.04, &mic_cfg(Some("true"), None));
        assert_eq!(lines.len(), 2);
        assert!(!Path::new(&file).exists());

        // sound again, and the idle event, write nothing
        let lines = mic_lines(
            SilenceEvent::Recovered { secs: 7200.4 },
            7300.0,
            &mic_cfg(Some("true"), Some(&file)),
        );
        assert_eq!(lines, ["t=7300.0 MIC OK after 7200s"]);
        assert!(mic_lines(SilenceEvent::None, 1.0, &mic_cfg(Some("true"), Some(&file))).is_empty());
        assert!(!Path::new(&file).exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// What `wake_session()` gives a handler: a session that holds a wake phrase.
    fn wake_session() -> Session {
        Session {
            woke: true,
            ..Session::default()
        }
    }

    /// What `on_bare_wake` passes for a name wake whose acknowledgement clip played.
    fn acked_name() -> bool {
        bare_wake_counts(Some(WakeStrength::Name), true)
    }

    /// The one json in `dir`, if any; removes `dir`.
    fn take_json(dir: &std::path::Path) -> Option<String> {
        let json = std::fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().path())
            .find(|p| p.extension().is_some_and(|x| x == "json"))
            .map(|p| std::fs::read_to_string(p).unwrap());
        std::fs::remove_dir_all(dir).unwrap();
        json
    }

    /// Spool `sess` into a fresh directory: the `SESSION` line and the one json written, if any.
    fn spooled(name: &str, sess: &Session) -> (String, Option<String>) {
        spooled_with(name, sess, true)
    }

    /// [`spooled`] with `EARLY` on (`early_on`) or off.
    fn spooled_with(name: &str, sess: &Session, early_on: bool) -> (String, Option<String>) {
        let dir = std::env::temp_dir().join(format!("iris-listen-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let line = spool_session(dir.to_str(), sess, 12.0, 0.6, early_on).join("\n");
        let json = take_json(&dir);
        (line, json)
    }

    /// A wake session holding `texts`, one utterance each.
    fn command_session(texts: &[&str]) -> Session {
        let mut sess = wake_session();
        for (i, t) in texts.iter().enumerate() {
            sess.push(t.to_string(), &[0.1f32; 1600], 12.0 + i as f64);
        }
        sess.timed(1000, 0.11);
        sess
    }

    #[test]
    fn a_consumed_stop_drops_the_open_session_and_nothing_else_does() {
        let mut open = Some(command_session(&["Check my mail"]));
        assert!(!drop_session_on_stop(&mut open, BargeKind::Hold));
        assert!(!drop_session_on_stop(&mut open, BargeKind::Name));
        assert!(open.is_some(), "a hold leaves the session");
        assert!(drop_session_on_stop(&mut open, BargeKind::Stop));
        assert!(open.is_none(), "a stop drops it, so nothing is spooled");
        assert!(
            !drop_session_on_stop(&mut open, BargeKind::Stop),
            "none open: nothing dropped"
        );
    }

    #[test]
    fn an_early_session_says_so_and_carries_its_intent() {
        let mut sess = command_session(&["What time is it?"]);
        sess.early = true;
        sess.silence_s = Some(0.2);
        let (line, json) = spooled("early", &sess);
        let json = json.expect("the session is written");
        let tail = ",\"early\":true,\"intent\":{\"name\":\"time\",\"args\":{}}}\n";
        assert!(json.ends_with(tail), "{json}");
        assert!(
            line.contains(" origin=wake early=yes silence_s=0.20 "),
            "{line}"
        );
    }

    #[test]
    fn a_session_spooled_the_normal_way_carries_the_intent_but_not_early() {
        let sess = command_session(&["Set a timer for 5 minutes."]);
        let (line, json) = spooled("normal-intent", &sess);
        let json = json.expect("the session is written");
        let intent =
            "\"intent\":{\"name\":\"timer_set\",\"args\":{\"n\":\"5\",\"u\":\"minutes\"}}}\n";
        assert!(json.ends_with(intent), "{json}");
        assert!(!json.contains("early"), "{json}");
        assert!(line.contains(" origin=wake silence_s=0.60 "), "{line}");
        assert!(!line.contains("early"), "{line}");
    }

    #[test]
    fn a_session_that_is_not_a_command_has_no_intent() {
        for texts in [
            &["Tell me about the weather."][..],
            &["Pause the music and"][..],
        ] {
            let (_, json) = spooled("no-intent", &command_session(texts));
            let json = json.expect("the session is written");
            assert!(
                !json.contains("intent") && !json.contains("early"),
                "{json}"
            );
        }
    }

    #[test]
    fn the_intent_is_read_from_the_whole_session_text() {
        let sess = command_session(&["Pause the", "music."]);
        assert_eq!(sess.closable_intent().map(|i| i.name), Some("pause"));
        assert_eq!(command_session(&["Pause the"]).closable_intent(), None);
        assert_eq!(
            command_session(&["Pause the music", "and"]).closable_intent(),
            None
        );
        assert_eq!(command_session(&[]).closable_intent(), None);
        // the start of a different command is not spooled at once: its rest may still come
        assert_eq!(command_session(&["Play the song"]).closable_intent(), None);
        assert_eq!(command_session(&["Lamp music"]).closable_intent(), None);
        let stop = command_session(&["Lamp music off"]).closable_intent();
        assert_eq!(stop.map(|i| i.name), Some("lamp_party_stop"));
        assert_eq!(command_session(&["Pause", "the music", "and"]).pushes, 3);
    }

    /// The lines logged for spooling `sess` (at audio time 12.0) into `dir`, joined by newlines.
    fn spool_lines(dir: &str, sess: &Session) -> String {
        spool_session(Some(dir), sess, 12.0, 0.6, true).join("\n")
    }

    #[test]
    fn a_spool_that_cannot_be_written_is_logged_and_not_called_a_session() {
        let sess = command_session(&["What time is it?"]);
        let lines = spool_lines("/nonexistent-dir/iris-listen-spool", &sess);
        assert!(
            lines.starts_with("t=12.0 SPOOL failed (json: "),
            "the line is {lines:?}"
        );
        assert!(!lines.contains("SESSION"), "{lines}");
        assert_eq!(lines.lines().count(), 1, "{lines}");
    }

    #[test]
    fn a_missing_recording_is_logged_and_the_session_is_still_handed_over() {
        let error = SpoolError {
            what: "wav",
            error: std::io::Error::other("no space left on device"),
        };
        let done = Spooled {
            spooled_ms: 5000,
            wav_error: Some(error),
        };
        let lines = spool_report(12.0, Ok(done), |ms| format!("t=12.0 SESSION spooled {ms}"));
        assert_eq!(
            lines,
            [
                "t=12.0 SPOOL failed (wav: no space left on device)",
                "t=12.0 SESSION spooled 5000"
            ]
        );
    }

    #[test]
    fn a_session_that_was_not_written_has_only_the_failure_line() {
        let error = SpoolError {
            what: "json",
            error: std::io::Error::from(std::io::ErrorKind::PermissionDenied),
        };
        let lines = spool_report(12.0, Err(error), |_| {
            unreachable!("nothing was handed over")
        });
        assert_eq!(lines, ["t=12.0 SPOOL failed (json: permission denied)"]);
        let ok = spool_report(12.0, Ok(Spooled::unwritten()), |_| "done".to_string());
        assert_eq!(ok, ["done"]);
    }

    /// A fresh, empty spool directory for a test.
    fn spool_dir(name: &str) -> std::path::PathBuf {
        let tag = format!("iris-listen-{name}-{}", std::process::id());
        let dir = std::env::temp_dir().join(tag);
        std::fs::remove_dir_all(&dir).ok();
        std::fs::create_dir_all(&dir).expect("a scratch directory");
        dir
    }

    /// The `"text"` of every `.json` in `dir`, and the names of all other files in it.
    fn spooled_texts(dir: &std::path::Path) -> (Vec<String>, Vec<String>) {
        let names: Vec<String> = std::fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().to_string())
            .collect();
        let mut texts: Vec<String> = names
            .iter()
            .filter(|n| n.ends_with(".json"))
            .map(|n| json_text(&dir.join(n)))
            .collect();
        texts.sort();
        let others = names
            .into_iter()
            .filter(|n| !n.ends_with(".json") && !n.ends_with(".wav"))
            .collect();
        (texts, others)
    }

    /// The `"text"` of the json at `path`.
    fn json_text(path: &std::path::Path) -> String {
        let body = std::fs::read_to_string(path).unwrap();
        let text = body
            .split("\"text\":\"")
            .nth(1)
            .and_then(|t| t.split('"').next());
        text.unwrap_or_else(|| panic!("{path:?}: {body:?}"))
            .to_string()
    }

    #[test]
    fn a_temp_name_of_another_writer_does_not_stop_a_spool_write() {
        // the announcement writers of the spool use `.<ms>.json.tmp`: with every one of the next
        // 200 milliseconds taken that way, a session must still reach the relay
        let dir = spool_dir("foreign-tmp");
        let now = now_ms() as u64;
        for ms in now..now + 200 {
            std::fs::create_dir(dir.join(format!(".{ms}.json.tmp"))).unwrap();
        }
        let meta = SpoolMeta::default();
        let _ = write_spool(
            dir.to_str().unwrap(),
            "What time is it?",
            &[0.1; 160],
            Origin::Wake,
            &meta,
            Extras::Off,
        );
        let (texts, _) = spooled_texts(&dir);
        std::fs::remove_dir_all(&dir).unwrap();
        assert_eq!(texts, ["What time is it?"]);
    }

    #[test]
    fn writers_in_the_same_millisecond_never_lose_each_others_sessions() {
        const WRITERS: usize = 8;
        const EACH: usize = 100;
        let dir = spool_dir("same-ms");
        let d = dir.to_str().unwrap();
        std::thread::scope(|scope| {
            for w in 0..WRITERS {
                scope.spawn(move || {
                    let meta = SpoolMeta::default();
                    for i in 0..EACH {
                        let text = format!("writer {w} session {i}");
                        let _ = write_spool(d, &text, &[0.1; 16], Origin::Wake, &meta, Extras::Off);
                    }
                });
            }
        });
        let (texts, others) = spooled_texts(&dir);
        std::fs::remove_dir_all(&dir).unwrap();
        let mut want: Vec<String> = (0..WRITERS)
            .flat_map(|w| (0..EACH).map(move |i| format!("writer {w} session {i}")))
            .collect();
        want.sort();
        assert_eq!(texts.len(), want.len(), "sessions that arrived");
        assert_eq!(texts, want);
        assert!(others.is_empty(), "left behind: {others:?}");
    }

    /// The follow window of a wake phrase at `at`.
    fn follow_window(at: f64) -> Window {
        let mut window = Window::closed();
        window.wake(at, 8.0);
        window
    }

    /// Whether a session of `audio_s` seconds goes out although a capture that has heard speech
    /// is open, a second after its last utterance ended (at 100 s) and long after its waits.
    /// `woke_at` is when its window was opened, `began` when the capture did.
    fn goes_out(origin: Origin, audio_s: f64, max_s: f64, woke_at: f64, began: f64) -> bool {
        let mut sess = origin_session(origin, "Turn the lights off");
        sess.audio = vec![0.1; (audio_s * SR as f64) as usize];
        sess.last_end = 100.0;
        let window = follow_window(woke_at);
        let mut slot = Some(sess);
        take_due_session(&mut slot, 101.0, &window, Some(began), max_s, (0.6, 0.4)).is_some()
    }

    #[test]
    fn a_full_session_does_not_wait_for_speech_that_cannot_join_it() {
        // the window of the wake at 60 s ended at 68 s; the capture began at 100.1 s
        assert!(goes_out(Origin::Wake, 30.0, 30.0, 60.0, 100.1));
        assert!(goes_out(Origin::Follow, 40.0, 30.0, 60.0, 100.1));
        // a session with room waits: he is still talking and it joins
        assert!(!goes_out(Origin::Wake, 29.9, 30.0, 60.0, 100.1));
        assert!(!goes_out(Origin::Follow, 5.0, 30.0, 60.0, 100.1));
        // a full one waits too while the capture began inside the window: that speech joins
        assert!(!goes_out(Origin::Wake, 40.0, 30.0, 93.0, 100.1));
        // SESSION_MAX_S=0 and an answer-window session: nothing joins after the window
        assert!(goes_out(Origin::Wake, 5.0, 0.0, 60.0, 100.1));
        assert!(goes_out(Origin::Armed, 5.0, 30.0, 60.0, 100.1));
        assert!(!goes_out(Origin::Armed, 5.0, 30.0, 93.0, 100.1));
    }

    /// Whether the session in `slot` is taken `after` seconds past its last utterance, with the
    /// waits the unit sets (DISPATCH_S 0.6, DISPATCH_FINAL_S 0.4).
    fn taken_after(origin: Origin, text: &str, after: f64) -> bool {
        let mut slot = Some(origin_session(origin, text));
        let end = slot.as_ref().unwrap().last_end;
        let window = follow_window(end);
        let due = take_due_session(&mut slot, end + after, &window, None, 30.0, (0.6, 0.4));
        assert_eq!(
            due.is_some(),
            slot.is_none(),
            "taken exactly when it left the slot"
        );
        due.is_some()
    }

    #[test]
    fn close_idle_session_uses_the_shorter_wait_for_a_finished_sentence() {
        // the wiring: a finished sentence goes at DISPATCH_FINAL_S, not DISPATCH_S
        assert!(taken_after(Origin::Wake, "Pause the music.", 0.45));
        assert!(!taken_after(Origin::Wake, "Pause the music", 0.45));
        assert!(taken_after(Origin::Wake, "Pause the music", 0.65));
    }

    #[test]
    fn yes_no_and_armed_sessions_wait_the_full_dispatch_s() {
        assert!(!taken_after(Origin::Wake, "Yes.", 0.45));
        assert!(!taken_after(Origin::Follow, "No.", 0.45));
        assert!(taken_after(Origin::Wake, "Yes.", 0.65));
        assert!(!taken_after(Origin::Armed, "Restart the server.", 0.45));
        assert!(taken_after(Origin::Armed, "Restart the server.", 0.65));
        // "Yes." then a correction 0.5 s later: the session is still open for it, and the
        // joined text is one session
        let mut slot = Some(origin_session(Origin::Wake, "Yes."));
        let end = slot.as_ref().unwrap().last_end;
        let window = follow_window(end);
        assert!(take_due_session(&mut slot, end + 0.5, &window, None, 30.0, (0.6, 0.4)).is_none());
        slot.as_mut().unwrap().push(
            "No wait, don't restart it.".into(),
            &[0.1f32; 1600],
            end + 0.5,
        );
        assert_eq!(
            slot.as_ref().unwrap().text(),
            "Yes. No wait, don't restart it."
        );
    }

    /// A session of the given origin holding `text`.
    fn origin_session(origin: Origin, text: &str) -> Session {
        let mut sess = Session::default();
        match origin {
            Origin::Wake => sess.woke = true,
            Origin::Follow => sess.opened_in_follow = true,
            Origin::Armed | Origin::Heard => {}
        }
        sess.push(text.to_string(), &[0.1f32; 1600], 12.0);
        sess.timed(1000, 0.11);
        assert!(origin == Origin::Heard || sess.origin() == origin);
        sess
    }

    /// The json `write_spool` writes for a lone `heard` command (never a session).
    fn heard_json(name: &str, text: &str, extras: Extras) -> String {
        let dir = std::env::temp_dir().join(format!("iris-listen-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let d = dir.to_str().unwrap();
        let meta = SpoolMeta {
            heard_ms: 1000,
            ..SpoolMeta::default()
        };
        write_spool(d, text, &[0.1; 1600], Origin::Heard, &meta, extras)
            .expect("the heard json is written");
        let json = take_json(&dir);
        json.expect("the json is written")
    }

    /// The spooled json for `text` said in a session of `origin`, with `EARLY` on.
    fn json_of(name: &str, origin: Origin, text: &str) -> String {
        if origin == Origin::Heard {
            return heard_json(name, text, Extras::Intent);
        }
        spooled(name, &origin_session(origin, text))
            .1
            .expect("the session is written")
    }

    #[test]
    fn early_off_spools_exactly_the_old_json() {
        let sess = command_session(&["What time is it?"]);
        let (line, json) = spooled_with("early-off", &sess, false);
        let json = json.expect("the session is written");
        let (head, tail) = json.split_once("\"spooled_ms\":").expect("spooled_ms");
        assert!(
            head.starts_with("{\"text\":\"What time is it?\",\"audio\":\""),
            "{json}"
        );
        assert!(
            head.ends_with(".wav\",\"origin\":\"wake\",\"heard_ms\":1000,"),
            "{json}"
        );
        let digits = tail.strip_suffix("}\n").expect("the json ends there");
        assert!(digits.bytes().all(|b| b.is_ascii_digit()), "{json}");
        assert!(
            !json.contains("intent") && !json.contains("early"),
            "{json}"
        );
        assert!(!line.contains("early"), "{line}");
        // a wake session with EARLY off carries the wake keys and nothing else of the new json
        let woken = heard_wake(&["What time is it?"], WakeStrength::Weak, 3);
        let json = spooled_with("early-off-wake", &woken, false).1.unwrap();
        assert!(
            json.contains(",\"origin\":\"wake\",\"wake\":\"weak\",\"busy\":3,\"heard_ms\":1000,"),
            "{json}"
        );
        assert!(
            !json.contains("intent") && !json.contains("early"),
            "{json}"
        );
        // heard commands are written by `write_spool` with the same switch
        assert!(!heard_json("heard-off", "Stop the song", Extras::of(false)).contains("intent"));
        let on = heard_json("heard-on", "Stop the song", Extras::of(true));
        assert!(on.contains("\"intent\":{\"name\":\"pause\""), "{on}");
    }

    /// A wake session heard as `strength` with `busy` utterances before it.
    fn heard_wake(texts: &[&str], strength: WakeStrength, busy: u32) -> Session {
        let mut sess = command_session(texts);
        sess.note_wake(WakeInfo::of(Some(strength), busy));
        sess
    }

    #[test]
    fn a_wake_session_carries_its_strength_and_busy_count_with_early_on_or_off() {
        let sess = heard_wake(&["What time is it?"], WakeStrength::Weak, 3);
        for early_on in [true, false] {
            let json = spooled_with("wake-keys", &sess, early_on)
                .1
                .expect("the session is written");
            assert!(
                json.contains(",\"origin\":\"wake\",\"wake\":\"weak\",\"busy\":3,\"heard_ms\":"),
                "early_on={early_on}: {json}"
            );
        }
        // a name wake with a quiet room, after a bare wake
        let mut bare = wake_session();
        bare.note_wake(WakeInfo::of(Some(WakeStrength::Name), 0));
        bare.bare_wake(&[0.1f32; 1600], acked_name());
        bare.push("play something".to_string(), &[0.1f32; 1600], 12.0);
        let json = spooled("wake-bare", &bare).1.expect("written");
        assert!(
            json.contains("\"bare\":true,\"wake\":\"name\",\"busy\":0,\"heard_ms\":"),
            "{json}"
        );
    }

    #[test]
    fn only_a_wake_origin_session_carries_the_wake_keys() {
        // a follow session that never held a wake phrase has no info; even if it had, the
        // origin decides
        for origin in [Origin::Follow, Origin::Armed] {
            let mut sess = origin_session(origin, "play something");
            sess.note_wake(WakeInfo::of(Some(WakeStrength::Weak), 4));
            let json = spooled("wake-keys-other", &sess).1.expect("written");
            assert!(
                !json.contains("\"busy\"") && !json.contains("\"wake\""),
                "{json}"
            );
        }
        let json = json_of("wake-keys-heard", Origin::Heard, "Stop the song");
        assert!(!json.contains("\"busy\""), "{json}");
        // a wake session built without the info (not by the listener) is the old json
        let plain = spooled("wake-keys-none", &command_session(&["hi"]))
            .1
            .unwrap();
        assert!(!plain.contains("\"busy\""), "{plain}");
    }

    #[test]
    fn a_session_keeps_the_first_busy_count_and_the_strongest_wake() {
        let mut sess = wake_session();
        sess.note_wake(WakeInfo::of(Some(WakeStrength::Weak), 2));
        sess.note_wake(WakeInfo::of(Some(WakeStrength::Name), 0));
        assert_eq!(
            sess.wake,
            Some(WakeInfo::of(Some(WakeStrength::Name), 2)),
            "the busy count of the wake that opened it, the strength of the best one"
        );
    }

    #[test]
    fn a_session_that_began_with_a_bare_name_spools_name_at_alone() {
        let name = WakeInfo::of(Some(WakeStrength::Name), 0).with_name_at(Some(NamePos::Alone));
        let mut bare = wake_session();
        bare.note_wake(name);
        bare.bare_wake(&[0.1f32; 1600], acked_name());
        bare.push("play something".to_string(), &[0.1f32; 1600], 12.0);
        let json = spooled("name-at-alone", &bare).1.expect("written");
        assert!(
            json.contains(
                ",\"bare\":true,\"wake\":\"name\",\"busy\":0,\"name_at\":\"alone\",\"heard_ms\":"
            ),
            "{json}"
        );
        let mut first = wake_session();
        first.note_wake(name.with_name_at(Some(NamePos::First)));
        first.push("play something".to_string(), &[0.1f32; 1600], 12.0);
        let json = spooled("name-at-first", &first).1.expect("written");
        assert!(
            json.contains(",\"wake\":\"name\",\"busy\":0,\"name_at\":\"first\",\"heard_ms\":"),
            "{json}"
        );
        assert!(!json.contains("bare"), "{json}");
    }

    #[test]
    fn a_weak_bare_wake_then_a_command_keeps_wake_weak_and_is_not_bare() {
        let weak = WakeInfo::of(Some(WakeStrength::Weak), 1);
        let plan = plan_bare_wake(false, &weak);
        assert!(!plan.ack && !plan.duck);
        let mut sess = wake_session();
        sess.note_wake(weak);
        sess.bare_wake(
            &[0.1f32; 1600],
            bare_wake_counts(Some(weak.strength), plan.ack),
        );
        sess.push("play something".to_string(), &[0.1f32; 1600], 12.0);
        assert!(!sess.bare && sess.silent() && !sess.ducks());
        let (line, json) = spooled("weak-bare", &sess);
        let json = json.expect("written");
        assert!(
            json.contains(",\"wake\":\"weak\",\"busy\":1,\"heard_ms\":"),
            "{json}"
        );
        assert!(
            !json.contains("bare") && !json.contains("name_at"),
            "{json}"
        );
        assert!(!line.contains("bare"), "{line}");
    }

    /// A settings table standing in for the environment.
    fn table(pairs: &[(&str, &str)]) -> impl Fn(&str) -> Option<String> {
        let pairs: Vec<(String, String)> = pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        move |key| pairs.iter().find(|(k, _)| k == key).map(|(_, v)| v.clone())
    }

    #[test]
    fn the_duck_settings_come_with_the_documented_defaults() {
        let (cfg, mode) = duck_settings(&table(&[("HOME", "/h")]), true)
            .unwrap()
            .expect("on by default");
        assert_eq!(mode, duck::Mode::On);
        assert_eq!((cfg.level, cfg.hold_s, cfg.max_s), (20, 1.0, 90.0));
        assert_eq!(cfg.bin, "/h/.local/bin/soloist");
        // no spool directory: no record of a duck can be kept, so nothing is touched
        assert_eq!(duck_settings(&table(&[]), false), Ok(None));
        assert_eq!(duck_settings(&table(&[("DUCK", "0")]), false), Ok(None));
    }

    #[test]
    fn duck_off_with_a_spool_still_puts_back_a_stale_record() {
        // the recovery of a duck left by the previous run runs whenever SPOOL_DIR is set
        for off in ["0", "off", "false", "no"] {
            let (_, mode) = duck_settings(&table(&[("DUCK", off)]), true)
                .unwrap()
                .expect("a worker for the record");
            assert_eq!(mode, duck::Mode::RecoverOnly, "DUCK={off}");
        }
        // the level it checks the volume against is the configured one; the rest is moot
        let off = table(&[
            ("DUCK", "0"),
            ("DUCK_LEVEL", "35"),
            ("DUCK_MAX_S", "0"),
            ("DUCK_HOLD_S", "nan"),
        ]);
        let (cfg, _) = duck_settings(&off, true).unwrap().unwrap();
        assert_eq!(cfg.level, 35);
        // a typo in DUCK itself still stops the listener
        assert!(duck_settings(&table(&[("DUCK", "maybe")]), true)
            .unwrap_err()
            .starts_with("DUCK must be"));
    }

    #[test]
    fn a_duck_setting_that_would_break_it_is_refused_naming_the_variable() {
        let refused =
            |key: &str, value: &str| duck_settings(&table(&[(key, value)]), true).unwrap_err();
        for (key, bad) in [
            ("DUCK_MAX_S", "0"),
            ("DUCK_MAX_S", "-5"),
            ("DUCK_MAX_S", "NaN"),
            ("DUCK_HOLD_S", "-1"),
            ("DUCK_HOLD_S", "nan"),
            ("DUCK_LEVEL", "100"),
            ("DUCK_LEVEL", "20.5"),
            ("DUCK_LEVEL", "-1"),
            ("DUCK_LEVEL", "loud"),
        ] {
            let err = refused(key, bad);
            assert!(
                err.starts_with(&format!("{key} must be")),
                "{key}={bad}: {err}"
            );
        }
        // the edges that are fine
        let ok = table(&[
            ("DUCK_LEVEL", "0"),
            ("DUCK_HOLD_S", "0"),
            ("DUCK_MAX_S", "0.5"),
        ]);
        let (cfg, _) = duck_settings(&ok, true).unwrap().unwrap();
        assert_eq!((cfg.level, cfg.hold_s, cfg.max_s), (0, 0.0, 0.5));
    }

    #[test]
    fn the_room_settings_come_with_defaults_and_refuse_values_that_break_them() {
        assert_eq!(
            room_settings(&table(&[])),
            Ok(RoomNums {
                miss_keep: 200,
                miss_window_s: 10.0,
                busy_s: 15.0
            })
        );
        let ok = room_settings(&table(&[
            ("MISS_KEEP", "1"),
            ("MISS_WINDOW_S", "2.5"),
            ("WAKE_BUSY_S", "30"),
        ]))
        .unwrap();
        assert_eq!((ok.miss_keep, ok.miss_window_s, ok.busy_s), (1, 2.5, 30.0));
        for (key, bad) in [
            ("MISS_KEEP", "0"),
            ("MISS_KEEP", "-3"),
            ("MISS_KEEP", "many"),
            ("MISS_WINDOW_S", "0"),
            ("MISS_WINDOW_S", "-1"),
            ("MISS_WINDOW_S", "nan"),
            ("WAKE_BUSY_S", "0"),
            ("WAKE_BUSY_S", "-15"),
            ("WAKE_BUSY_S", "inf"),
        ] {
            let err = room_settings(&table(&[(key, bad)])).unwrap_err();
            assert!(
                err.starts_with(&format!("{key} must be")),
                "{key}={bad}: {err}"
            );
        }
    }

    /// The room before a wake: `(end, spoken)` for each utterance.
    fn room_before(utterances: &[(f64, bool)]) -> Busy {
        let mut busy = Busy::default();
        for &(end, spoken) in utterances {
            busy.record(end, spoken);
        }
        busy
    }

    #[test]
    fn a_weak_wake_over_talk_keeps_no_misses_and_a_weak_wake_never_ducks() {
        let clip = vec![vec![0.1f32; 160]];
        // a call: three utterances with words just before a sound-alike wake
        let call = room_before(&[(90.0, true), (93.0, true), (96.0, true)]);
        let weak = wake_info(Some(WakeStrength::Weak), &call, 100.0, 15.0);
        assert_eq!((weak.busy, weak.spoken), (3, 3));
        assert!(clips_to_keep(&weak, clip.clone()).is_empty());
        let mut sess = heard_wake(&["tell me a story"], WakeStrength::Weak, 3);
        sess.wake = Some(weak);
        assert!(sess.silent() && !sess.ducks());
        // the same room and a name wake: both kept
        let name = wake_info(Some(WakeStrength::Name), &call, 100.0, 15.0);
        assert_eq!(clips_to_keep(&name, clip.clone()), clip);
        sess.wake = Some(name);
        assert!(!sess.silent() && sess.ducks());
        // a weak wake in a quiet room, and after one voice only: its clips are kept, but it
        // turns no music down in any room
        let quiet = room_before(&[]);
        let one = room_before(&[(96.0, true)]);
        for room in [&quiet, &one] {
            let w = wake_info(Some(WakeStrength::Weak), room, 100.0, 15.0);
            assert_eq!(clips_to_keep(&w, clip.clone()), clip);
            sess.wake = Some(w);
            assert!(sess.silent() && !sess.ducks());
        }
    }

    #[test]
    fn his_own_failed_tries_do_not_make_a_weak_wake_noise() {
        let clip = vec![vec![0.1f32; 160]];
        // five empty captures, his repeats of a wake nobody caught: busy is high, spoken is 0
        let tries = room_before(&[
            (91.0, false),
            (93.0, false),
            (95.0, false),
            (97.0, false),
            (99.0, false),
        ]);
        let weak = wake_info(Some(WakeStrength::Weak), &tries, 100.0, 15.0);
        assert_eq!((weak.busy, weak.spoken), (5, 0));
        assert_eq!(clips_to_keep(&weak, clip.clone()), clip);
        let mut sess = heard_wake(&["tell me about the new album"], WakeStrength::Weak, 5);
        sess.wake = Some(weak);
        assert!(!sess.ducks(), "a weak wake is silent in any room");
        // one empty and one spoken is still a quiet room for this rule
        let mixed = room_before(&[(95.0, false), (97.0, true)]);
        let w = wake_info(Some(WakeStrength::Weak), &mixed, 100.0, 15.0);
        assert_eq!(clips_to_keep(&w, clip.clone()), clip);
        // the window applies: talk long before the wake does not count
        let old = room_before(&[(10.0, true), (20.0, true), (30.0, true)]);
        let w = wake_info(Some(WakeStrength::Weak), &old, 100.0, 15.0);
        assert_eq!((w.busy, w.spoken), (0, 0));
    }

    #[test]
    fn the_intent_follows_the_relays_rules_for_the_sessions_origin() {
        let has = |j: &str| j.contains("\"intent\"");
        // what the relay would refuse to run locally has no intent
        assert!(!has(&json_of("o1", Origin::Armed, "What time is it?")));
        assert!(!has(&json_of("o2", Origin::Heard, "What time is it?")));
        assert!(!has(&json_of("o3", Origin::Armed, "Play some music.")));
        assert!(!has(&json_of("o4", Origin::Heard, "Play some music.")));
        assert!(!has(&json_of("o5", Origin::Follow, "Play.")));
        assert!(!has(&json_of("o6", Origin::Armed, "Pause.")));
        // and what it would run has one
        assert!(has(&json_of("o7", Origin::Wake, "Play.")));
        assert!(has(&json_of("o8", Origin::Follow, "What time is it?")));
        assert!(has(&json_of("o9", Origin::Armed, "Pause the music.")));
        assert!(has(&json_of("o10", Origin::Follow, "Play some music.")));
    }

    #[test]
    fn a_slipped_command_has_no_intent_in_the_json() {
        for text in [
            "Play sons of anarchy.",
            "Stop the time.",
            "Cancel the time.",
            "Cause the music.",
            "Stop paying.",
            "Quit.",
            "Pasue the music.",
        ] {
            let json = json_of("slip", Origin::Wake, text);
            if text == "Play sons of anarchy." {
                // the relay's own match: a name, not an artist
                assert!(
                    json.contains("\"name\":\"play_named\",\"args\":{\"q\":\"sons of anarchy\"}"),
                    "{json}"
                );
            } else {
                assert!(!json.contains("intent"), "{text:?}: {json}");
            }
        }
    }

    #[test]
    fn an_unconfirmed_early_close_reports_the_silence_it_waited() {
        // the final text is not a command that may be spooled at once
        let mut sess = command_session(&["Play Bohemian Rhapsody."]);
        assert!(!sess.confirm_early(0.4));
        assert!(!sess.early);
        let (line, json) = spooled("unconfirmed", &sess);
        assert!(line.contains(" silence_s=0.40 "), "{line}");
        assert!(!line.contains("early"), "{line}");
        let json = json.expect("the session is written");
        assert!(!json.contains("\"early\""), "{json}");
        // a later capture that closed the usual way clears it
        sess.push("More.".to_string(), &[0.1; 1600], 13.0);
        assert_eq!(sess.silence_s, None);
        for text in ["Pasue the music.", "Pause the music and", "Tell me a joke."] {
            assert!(!command_session(&[text]).confirm_early(0.4), "{text:?}");
        }
        let mut follow = origin_session(Origin::Follow, "Play.");
        assert!(
            !follow.confirm_early(0.4),
            "a bare play is not the relay's in a follow session"
        );
    }

    #[test]
    fn a_confirmed_early_close_is_spooled_early_with_the_silence_it_waited() {
        let mut sess = command_session(&["What time is it?"]);
        assert!(sess.confirm_early(0.4));
        assert!(sess.early);
        let (line, json) = spooled("confirmed", &sess);
        assert!(line.contains(" early=yes silence_s=0.40 "), "{line}");
        let json = json.expect("the session is written");
        assert!(
            json.contains("\"early\":true,\"intent\":{\"name\":\"time\""),
            "{json}"
        );
    }

    #[test]
    fn an_early_dispatch_needs_the_final_transcript_to_join_the_session() {
        let early = |n| Ended {
            by_silence: true,
            silence_s: 0.4,
            early: iris_listen::match_intent(n),
            turn: None,
        };
        let usual = Ended {
            by_silence: true,
            silence_s: 0.6,
            early: None,
            turn: None,
        };
        let time = early("what time is it");
        assert!(joined_after_early(&time, 0, 1));
        assert!(joined_after_early(&time, 2, 3));
        assert!(
            !joined_after_early(&time, 1, 1),
            "dropped or heard: nothing joined"
        );
        assert!(!joined_after_early(&usual, 0, 1), "not an early close");
        let turn = Ended {
            turn: Some(0.95),
            ..usual
        };
        assert!(joined_after_early(&turn, 0, 1));
        assert!(!joined_after_early(&turn, 1, 1));
    }

    #[test]
    fn a_bare_wake_then_its_command_is_spooled_bare() {
        let audio = [0.1f32; 1600];
        // "Iris" (acknowledged), then "all the songs for me" as a follow-up in the session
        let mut bare = wake_session();
        bare.bare_wake(&audio, acked_name());
        assert!(bare.bare && !bare.has_text());
        bare.push("All the songs for me.".into(), &audio, 12.0);
        // a further phrase joining the session does not clear the mark
        bare.push("please".into(), &audio, 13.0);
        assert!(bare.bare);
        let (line, json) = spooled("bare", &bare);
        let json = json.expect("the session is written");
        assert!(
            json.contains(",\"origin\":\"wake\",\"bare\":true,\"heard_ms\":"),
            "{json}"
        );
        assert_eq!(json.matches('\n').count(), 1, "one line: {json}");
        assert!(line.contains(" origin=wake bare=yes silence_s="), "{line}");
        // the bare wake opened a session with no command: nothing is written for it alone
        let mut alone = wake_session();
        alone.bare_wake(&audio, acked_name());
        let (line, json) = spooled("bare-alone", &alone);
        assert_eq!(line, "t=12.0 SESSION empty (wake only)");
        assert_eq!(json, None);
    }

    #[test]
    fn a_wake_with_its_command_a_follow_and_an_armed_session_are_not_bare() {
        let audio = [0.1f32; 1600];
        let mut with_command = wake_session();
        with_command.push("play some jazz".into(), &audio, 12.0);
        let mut follow = Session {
            opened_in_follow: true,
            ..Session::default()
        };
        follow.push("and the next one".into(), &audio, 12.0);
        let mut armed = Session::default();
        armed.push("yes".into(), &audio, 12.0);
        for (name, sess, origin) in [
            ("command", with_command, "wake"),
            ("follow", follow, "follow"),
            ("armed", armed, "armed"),
        ] {
            assert!(!sess.bare, "{name}");
            let (line, json) = spooled(name, &sess);
            let json = json.expect("the session is written");
            assert!(
                json.contains(&format!(",\"origin\":\"{origin}\",\"heard_ms\":")),
                "{name}: {json}"
            );
            assert!(!json.contains("bare"), "{name}: {json}");
            assert!(!line.contains("bare"), "{name}: {line}");
        }
    }

    #[test]
    fn a_close_by_the_turn_model_is_in_the_session_line_and_not_in_the_json() {
        let audio = [0.1f32; 1600];
        let mut s = wake_session();
        s.push("what is the weather like".into(), &audio, 12.0);
        let (plain_line, plain_json) = spooled("turn-plain", &s);
        assert!(!plain_line.contains(" turn="), "{plain_line}");
        s.mark_turn(0.3, 0.934);
        let (line, json) = spooled("turn-model", &s);
        assert!(line.contains(" silence_s=0.30 "), "{line}");
        assert!(line.ends_with(" turn=model p=0.93"), "{line}");
        assert!(
            !line.contains("weather like\" turn"),
            "no text in the field: {line}"
        );
        let (a, b) = (json.expect("written"), plain_json.expect("written"));
        assert!(!a.contains("turn"), "the spool json keeps its schema: {a}");
        // only the names and times (digits) differ
        let strip = |j: &str| j.replace(|c: char| c.is_ascii_digit(), "");
        assert_eq!(strip(&a), strip(&b));
        // a later command in the session is not closed by the model any more
        s.push("and tomorrow".into(), &audio, 14.0);
        let (line, _) = spooled("turn-after", &s);
        assert!(!line.contains(" turn="), "{line}");
    }

    #[test]
    fn the_session_line_and_json_carry_the_listener_timing() {
        let audio = [0.1f32; 1600];
        let mut s = wake_session();
        s.push("play some jazz".into(), &audio, 12.0);
        // his speech ended 5 s ago (wall clock), the decode took 0.43 s
        let heard = now_ms() as u64 - 5000;
        s.timed(heard, 0.43);
        let (line, json) = spooled("timing", &s);
        let json = json.expect("the session is written");
        let (head, wait) = line.split_once(" wait_s=").expect("wait_s field");
        assert!(
            head.ends_with(" origin=wake silence_s=0.60 decode_s=0.43"),
            "{line}"
        );
        let wait: f64 = wait.parse().expect("wait_s is a number");
        assert!((5.0..6.0).contains(&wait), "{line}");
        assert!(
            json.contains(&format!(",\"heard_ms\":{heard},\"spooled_ms\":")),
            "{json}"
        );
        assert!(json.ends_with("}\n"), "{json}");
        assert_eq!(json.matches('\n').count(), 1, "one line: {json}");
        // a bare session keeps the timing after its mark
        let mut b = wake_session();
        b.bare_wake(&audio, acked_name());
        b.push("play some jazz".into(), &audio, 12.0);
        b.timed(heard, 0.43);
        let (line, _) = spooled("timing-bare", &b);
        assert!(
            line.contains(" bare=yes silence_s=0.60 decode_s=0.43 wait_s="),
            "{line}"
        );
    }

    #[test]
    fn a_weak_wake_or_a_wake_without_its_ack_does_not_make_the_session_bare() {
        let audio = [0.1f32; 1600];
        for (name, strength, acked, bare) in [
            // "It is." from a TV, ack played
            ("weak-acked", WakeStrength::Weak, true, false),
            ("weak-no-ack", WakeStrength::Weak, false, false),
            // "Iris", but the clip was skipped (she was speaking, or no ACK_WAV)
            ("name-no-ack", WakeStrength::Name, false, false),
            ("name-acked", WakeStrength::Name, true, true),
        ] {
            let mut s = wake_session();
            s.bare_wake(&audio, bare_wake_counts(Some(strength), acked));
            s.push("All the songs for me.".into(), &audio, 12.0);
            assert_eq!(s.bare, bare, "{name}");
            let (line, json) = spooled(name, &s);
            let json = json.expect("the session is written");
            assert_eq!(json.contains("\"bare\":true"), bare, "{name}: {json}");
            assert_eq!(line.contains(" bare=yes"), bare, "{name}: {line}");
        }
    }

    #[test]
    fn a_bare_wake_after_a_command_does_not_make_the_session_bare() {
        let audio = [0.1f32; 1600];
        let mut s = wake_session();
        s.push("play some jazz".into(), &audio, 12.0);
        s.bare_wake(&audio, acked_name());
        assert!(!s.bare);
        assert_eq!(s.audio.len(), 1600 * 2, "its audio is still kept");
        let (line, json) = spooled("late-bare", &s);
        assert!(!json.expect("written").contains("bare"));
        assert!(!line.contains("bare"), "{line}");
    }

    #[test]
    fn the_spotter_files_are_named_by_the_stem() {
        let kc = spotter_config("/k", "/kw.txt", KWS_STEM);
        let t = &kc.model_config.transducer;
        assert_eq!(
            t.encoder.as_deref(),
            Some("/k/encoder-epoch-13-avg-2-chunk-8-left-64.onnx")
        );
        assert_eq!(
            t.decoder.as_deref(),
            Some("/k/decoder-epoch-13-avg-2-chunk-8-left-64.onnx")
        );
        assert_eq!(
            t.joiner.as_deref(),
            Some("/k/joiner-epoch-13-avg-2-chunk-8-left-64.onnx")
        );
        assert_eq!(kc.model_config.tokens.as_deref(), Some("/k/tokens.txt"));
        assert_eq!(kc.keywords_file.as_deref(), Some("/kw.txt"));
        let old = spotter_config("/k", "/kw.txt", "epoch-12-avg-2-chunk-16-left-64");
        assert_eq!(
            old.model_config.transducer.encoder.as_deref(),
            Some("/k/encoder-epoch-12-avg-2-chunk-16-left-64.onnx")
        );
    }

    /// Loading the real models (`cargo test -- --ignored`). Each test reads the directory named
    /// by an environment variable and says so when it is unset: `IRIS_TEST_KWS_DIR`
    /// (`sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`, whose `test_wavs/` are used) and
    /// `IRIS_TEST_PARAKEET_DIR` (`sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`).
    fn model_dir(var: &str) -> Option<String> {
        let dir = std::env::var(var).ok().filter(|d| Path::new(d).is_dir());
        if dir.is_none() {
            eprintln!("skipped: {var} does not name a directory");
        }
        dir
    }

    fn data_file(name: &str) -> String {
        format!("{}/data/{name}", env!("CARGO_MANIFEST_DIR"))
    }

    fn wav(dir: &str, name: &str) -> Vec<f32> {
        let w = sherpa_onnx::Wave::read(&format!("{dir}/test_wavs/{name}")).expect("test wav");
        assert_eq!(w.sample_rate(), SR);
        w.samples().to_vec()
    }

    /// A keyword hit: its label, the audio time of the chunk that completed it and the end of
    /// the word as the model timed it.
    type Hit = (String, f64, f64);

    /// Take the hits `kws` has ready on `stream` at audio time `t`, restarting its search after each.
    fn take_hits(kws: &KeywordSpotter, stream: &OnlineStream, t: f64, hits: &mut Vec<Hit>) {
        while kws.is_ready(stream) {
            kws.decode(stream);
            let hit = kws.get_result(stream).filter(|r| !r.keyword.is_empty());
            if let Some(r) = hit {
                let end = r.start_time + r.timestamps.last().copied().unwrap_or(0.0);
                hits.push((r.keyword, t, f64::from(end)));
                kws.reset(stream);
            }
        }
    }

    /// Feed `audio` to a fresh stream in 100 ms chunks like the listener, then `tail_chunks`
    /// chunks of silence (what it adds at the end of a capture), and return the hits.
    fn spot_hits(kws: &KeywordSpotter, audio: &[f32], tail_chunks: usize) -> Vec<Hit> {
        let stream = kws.create_stream();
        let mut hits = Vec::new();
        let silence = vec![0.0f32; CHUNK * tail_chunks];
        let mut fed = 0;
        for chunk in audio.chunks(CHUNK).chain(silence.chunks(CHUNK)) {
            stream.accept_waveform(SR, chunk);
            fed += chunk.len();
            take_hits(kws, &stream, fed as f64 / f64::from(SR), &mut hits);
        }
        hits
    }

    /// The keyword labels that fire on `audio` followed by the listener's silence.
    fn spot(kws: &KeywordSpotter, audio: &[f32]) -> Vec<String> {
        let tail = quiet_chunks(KWS_TAIL_S);
        spot_hits(kws, audio, tail)
            .into_iter()
            .map(|h| h.0)
            .collect()
    }

    fn transcript(rec: &OfflineRecognizer, audio: &[f32]) -> String {
        transcribe(rec, audio).trim().to_lowercase()
    }

    #[test]
    #[ignore = "needs the zh-en keyword spotter model (IRIS_TEST_KWS_DIR)"]
    fn the_zh_en_spotter_loads_the_iris_keywords_and_stays_quiet_on_other_speech() {
        let Some(dir) = model_dir("IRIS_TEST_KWS_DIR") else {
            return;
        };
        let cfg = spotter_config(&dir, &data_file("keywords-iris.txt"), KWS_STEM);
        let kws = KeywordSpotter::create(&cfg).expect("the spotter loads the Iris keywords");
        for name in ["en_0.wav", "en_1.wav"] {
            assert_eq!(spot(&kws, &wav(&dir, name)), Vec::<String>::new(), "{name}");
        }
    }

    #[test]
    #[ignore = "needs the zh-en keyword spotter model (IRIS_TEST_KWS_DIR)"]
    fn the_zh_en_spotter_fires_on_a_keyword_in_a_test_wav() {
        let Some(dir) = model_dir("IRIS_TEST_KWS_DIR") else {
            return;
        };
        // the model's own phone-format keywords file: "light up" is said in en_0.wav
        let cfg = spotter_config(&dir, &format!("{dir}/test_wavs/keywords.txt"), KWS_STEM);
        let kws = KeywordSpotter::create(&cfg).expect("the spotter loads its own keywords");
        assert_eq!(
            spot(&kws, &wav(&dir, "en_0.wav")),
            vec!["LIGHT_UP".to_string()]
        );
        assert_eq!(
            spot(&kws, &wav(&dir, "en_1.wav")),
            vec!["LOVELY_CHILD".to_string()]
        );
    }

    #[test]
    #[ignore = "needs the zh-en keyword spotter model (IRIS_TEST_KWS_DIR)"]
    fn a_word_at_the_very_end_fires_only_after_trailing_silence() {
        let Some(dir) = model_dir("IRIS_TEST_KWS_DIR") else {
            return;
        };
        let cfg = spotter_config(&dir, &format!("{dir}/test_wavs/keywords.txt"), KWS_STEM);
        let kws = KeywordSpotter::create(&cfg).expect("the spotter loads");
        // en_0.wav says "light up" mid-sentence; cut it where the model puts the word's end
        let audio = wav(&dir, "en_0.wav");
        let (_, at, word_end) = spot_hits(&kws, &audio, 8).remove(0);
        eprintln!("hit at {at:.2} s, word ends at {word_end:.2} s (model timing)");
        assert!(at > word_end, "the hit comes after the word");
        let cut = &audio[..(word_end * f64::from(SR)) as usize];
        assert!(
            spot_hits(&kws, cut, 0).is_empty(),
            "no hit without trailing audio"
        );
        let late = spot_hits(&kws, cut, quiet_chunks(KWS_TAIL_S));
        assert_eq!(late.len(), 1, "the tail silence collects it");
        assert!(
            late[0].1 <= word_end + KWS_TAIL_S,
            "within the tail: {late:?}"
        );
    }

    #[test]
    #[ignore = "needs the Parakeet model (IRIS_TEST_PARAKEET_DIR, IRIS_TEST_KWS_DIR for a wav)"]
    fn parakeet_loads_with_the_hotwords_and_decodes_like_greedy() {
        let (Some(pdir), Some(wdir)) = (
            model_dir("IRIS_TEST_PARAKEET_DIR"),
            model_dir("IRIS_TEST_KWS_DIR"),
        ) else {
            return;
        };
        let plan = plan_hotwords(
            Some(&data_file("hotwords-iris.txt")),
            Some(&data_file("parakeet-tdt-0.6b-v3.bpe.vocab")),
            hotwords_score(None).unwrap(),
            |p| Path::new(p).is_file(),
        );
        assert!(matches!(plan, Hotwords::On { .. }), "{plan:?}");
        let boosted = build_recognizer(&pdir, &plan).expect("hotword recognizer loads");
        let greedy = build_recognizer(&pdir, &Hotwords::Off("test".into())).expect("greedy loads");
        for name in ["en_0.wav", "en_1.wav"] {
            let audio = wav(&wdir, name);
            let text = transcript(&boosted, &audio);
            assert!(!text.is_empty(), "{name}");
            assert_eq!(text, transcript(&greedy, &audio), "{name}");
        }
    }

    /// Properties of what the listener does when a spool write fails or the microphone dies.
    mod properties {
        use super::*;
        use proptest::prelude::*;

        /// A file system error with a message of its own.
        fn failure(what: &'static str, why: &str) -> SpoolError {
            SpoolError {
                what,
                error: std::io::Error::other(why.to_string()),
            }
        }

        proptest! {
            /// A session is reported as handed over exactly when its json was written, and every
            /// file that was not written is reported, in the order recording, then session.
            #[test]
            fn a_spool_write_is_reported_as_it_went(
                now in 0.0f64..1e5,
                json_failed in any::<bool>(),
                wav_failed in any::<bool>(),
                spooled_ms in any::<u64>(),
                why in "[a-z ]{1,20}",
            ) {
                let written = if json_failed {
                    Err(failure("json", &why))
                } else {
                    Ok(Spooled {
                        spooled_ms,
                        wav_error: wav_failed.then(|| failure("wav", &why)),
                    })
                };
                let handed_over = std::cell::Cell::new(false);
                let lines = spool_report(now, written, |ms| {
                    handed_over.set(true);
                    format!("SESSION {ms}")
                });
                let mut want = Vec::new();
                if json_failed {
                    want.push(format!("t={now:.1} SPOOL failed (json: {why})"));
                } else {
                    if wav_failed {
                        want.push(format!("t={now:.1} SPOOL failed (wav: {why})"));
                    }
                    want.push(format!("SESSION {spooled_ms}"));
                }
                prop_assert_eq!(lines, want);
                prop_assert_eq!(handed_over.get(), !json_failed);
            }
        }

        /// A command that waits for a gate file, then exits with `code`.
        fn gated(code: i32, gate: &Path) -> String {
            format!(
                "while [ ! -e '{}' ]; do sleep 0.01; done; exit {code}",
                gate.display()
            )
        }

        proptest! {
            #![proptest_config(ProptestConfig { cases: 16, max_shrink_iters: 2, ..ProptestConfig::default() })]

            /// When the microphone goes silent the audio loop gets its line back while the
            /// unmute command is still running (it waits for a gate the test opens afterwards),
            /// and the outcome and `.mic-silent` follow from the command's own thread.
            #[test]
            fn the_unmute_command_never_holds_up_the_audio_loop(
                code in 0i32..4,
                secs in 1.0f64..3600.0,
                now in 0.0f64..1e5,
                with_file in any::<bool>(),
            ) {
                let dir = std::env::temp_dir().join(format!(
                    "iris-listen-gate-{}-{code}-{with_file}",
                    std::process::id()
                ));
                let _ = std::fs::remove_dir_all(&dir);
                std::fs::create_dir_all(&dir).unwrap();
                let gate = dir.join("gate");
                let file = format!("{}/.mic-silent", dir.display());
                let cfg = mic_cfg(Some(&gated(code, &gate)), with_file.then_some(file.as_str()));
                let (lines, log) = collecting_log();
                let worker = on_mic_event(SilenceEvent::Silent { secs }, now, &cfg, None, log)
                    .expect("the command runs on a thread");
                let silent = format!("t={now:.1} MIC SILENT (digital silence for {secs:.0}s)");
                // back in the audio loop, the command has not ended
                prop_assert_eq!(lines.lock().unwrap().clone(), vec![silent.clone()]);
                prop_assert!(!Path::new(&file).exists());
                std::fs::write(&gate, "").unwrap();
                worker.join().unwrap();
                let outcome = if code == 0 {
                    format!("t={now:.1} MIC UNMUTE ran")
                } else {
                    format!("t={now:.1} MIC UNMUTE failed (exit {code})")
                };
                prop_assert_eq!(lines.lock().unwrap().clone(), vec![silent, outcome]);
                if with_file {
                    let word = if code == 0 { "unmuted\n" } else { "silent\n" };
                    prop_assert_eq!(std::fs::read_to_string(&file).unwrap(), word);
                }
                std::fs::remove_dir_all(&dir).unwrap();
            }
        }
    }
}
