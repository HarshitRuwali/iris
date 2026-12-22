# iris-listen

Arguments: `<kws-dir> <keywords.txt> <parakeet-dir>`, stdin is the PCM stream. All
settings are environment variables; the production values are in
`deploy/voice/iris-listen.service`. "Set" means present with any value.

`iris-listen --transcribe <parakeet-dir>` is a second mode for a caller that already has the
audio: no microphone and no spotter, only Parakeet with the same hotword settings
(`HOTWORDS_FILE`, `BPE_VOCAB`, `HOTWORDS_SCORE`). It prints `READY <hotwords line>` once the
model is loaded, then answers each request on stdin (a line with a byte count, then that many
bytes of s16le mono 16 kHz PCM, at most one minute) with one `TEXT <words>` line. An empty
decode is retried once with 0.5 s of silence on each side (`retry=1` on stderr). A bad header
ends the process, since the stream cannot be framed after it. Nothing is written to disk.

`iris-listen --match` is a third mode, for measuring the wake rule: see [Match mode](#match-mode).

| Variable | Default | Meaning |
|---|---|---|
| `WAKE_TEXT` | unset | Wake on the transcript. An utterance without a wake phrase is dropped, unless it is a follow-up (inside an open window, or the next phrase of a wake or follow session still open) or a lone short media command (`heard`). Implies `LISTEN_ALL`. Unset, nothing is spooled (debug): with `LISTEN_ALL` it logs transcripts as `SPEECH`, without it only `KWS` hits. |
| `LISTEN_ALL` | unset | Debug: also transcribe any loud sound, no wake word needed. |
| `LEVELS` | unset | Print a per-second sound level line when above the noise floor. |
| `LISTEN_DEBUG` | unset | Print partial transcripts (barge-in and the early close) and spotter timestamps. |
| `WAKE_DEBUG` | unset | Debug only: also print the transcript of utterances without a wake phrase, which puts whatever the TV said into the journal. Leave it unset. |
| `EMPTY_DIR` | unset | Debug only: keep utterances that transcribed to nothing here (audio of whatever the mic heard). Leave it unset. |
| `SAVE_DIR` | unset | Keep audio and transcript of every utterance that woke Iris and of the follow-ups in his own wake or follow conversation (the command after a bare wake, the rest of a long request; see "What is kept"). Speech heard only in the answer window, a lone `heard` command and everything dropped are never saved. |
| `MISS_DIR` | unset (the unit sets `%h/.local/share/iris/wake-misses`) | Keep the audio of missed wake tries here, see [Missed wakes](../wake.md#missed-wakes-and-the-busy-count). Unset: off. |
| `MISS_KEEP` | `200` | Most `*-miss.wav` files left in `MISS_DIR`; the oldest go first. Other files in the directory are never touched. A whole number of 1 or more; anything else stops the listener at start. |
| `ROOM_DIR` | unset (the unit sets `%h/.local/share/iris/room`) | Keep every decoded utterance of the room, whatever its route, into a day directory `ROOM_DIR/<YYYY-MM-DD>/` (the UTC date of `heard_ms`) as `<ms>.wav` and then `<ms>.json` (`text`, `route`, `name_at`, `name_mid`, `speaking`, `heard_ms`, `audio_s`, `wav`), for the judge and the relay's room context, see [Wake-free listening](../wake-free.md). `speaking` is `true` when Iris's `.speaking` file existed in `SPOOL_DIR` at any chunk of the capture (her own voice may be in the audio; the half-second lead-in and the room's echo after she stops are not covered; `false` without `SPOOL_DIR`). The root and day directories are mode 0700; the files are written on a writer thread after a wake is spooled, never before; nothing is written in call mode; a failed write logs `ROOM failed (<error>)` and never stops the listener. Never sent anywhere. Unset: off. |
| `MISS_WINDOW_S` | `10.0` | How many seconds before the start of a wake's capture an empty capture must have ended to be kept as a missed try at that wake. A number above 0; anything else stops the listener at start. |
| `SPOOL_DIR` | unset | The spool directory. Without it no sessions are written, and there is no [call mode](../call-mode.md) (`.call` lives here). |
| `ACK_WAV` | unset | A clip, or a directory of clips, played after a bare name wake ("Iris" alone, or "Friday"); a sound-alike wake plays none. Needs `ACK_SINK`. |
| `ACK_SINK` | unset | PipeWire sink for the acknowledgement clip. |
| `ACK_TAIL_S` | `0.4` | Seconds after the clip ends in which sound still counts as overlapping it (the player's start-up, the room's echo). The mic is never deaf while the clip plays, see [The acknowledgement](../data-flow.md#the-acknowledgement-and-speech-over-it). Replaces `ACK_DEAF_S`. |
| `ARM_S` | `15.0` | Answer window, in seconds, after `.arm` is touched, in which speech needs no wake word. A short media command in it is still spooled alone as `heard`. If his own wake or follow window is already open, `.arm` only lengthens it (to this many seconds from the touch, if later) and it stays a follow window, so his speech keeps the origin `follow`. |
| `DISPATCH_S` | `1.0` (the unit sets `0.6`) | Seconds after the end of a session's last utterance at which it is written to the spool (an early close skips it), never while he is still talking. With `END_SILENCE_S` this is the silence a request costs before anything happens, so the unit keeps it short. Until then, speech without a wake phrase joins a wake or follow session even after its window has ended (see `SESSION_MAX_S`). |
| `DISPATCH_FINAL_S` | `0.4` | Seconds after the end of a session's last utterance at which it is written to the spool when its text ends a sentence (the last character is `.`, `?` or `!`, not an ellipsis), instead of `DISPATCH_S`; the shorter of the two applies. Parakeet writes the punctuation, so a request still being built has none and keeps the longer wait. A pause between two sentences longer than this splits them into two sessions: the first goes out alone, and the second is a follow-up only while the `FOLLOW_S` window is open (it is not joined to the first, which is gone), and is ignored after it. An `armed` session and a bare yes or no ("Yes.", "No.") keep the full `DISPATCH_S`, so a correction still joins them. Set it to the `DISPATCH_S` value (or higher) to turn it off. |
| `FOLLOW_S` | `8.0` | Seconds after a wake phrase (bare or with a command), or after a reply the relay has finished speaking (its `.follow`), in which speech needs no wake word; speech there after a dispatch starts a new session. Only a wake phrase, `.follow` or `.arm` opens or extends the window; a follow-up does not, so background speech cannot keep it open. `.follow` never touches an open answer window. Nothing is a follow-up before the first wake, follow or arm. |
| `SESSION_MAX_S` | `30.0` | Most seconds of audio a wake or follow session may hold and still take more speech without a wake phrase after its window has ended, so the end of a long request is not cut off while the session waits for `DISPATCH_S`. A session that holds this much stops joining (further speech is routed as if no session were open) and is written out as usual; a session opened only by the answer window never joins this way. `0` turns it off. |
| `HEARD_MAX_WORDS` | `6` | Most words in a lone media command that needs no wake word (origin `heard`); four more when it names a playlist ("playlist", or "play" "list" after the, my, a, from, this or that), whose name is free text. |
| `HEARD_MAX_S` | `4.0` | Longest audio, in seconds, of such a media command. |
| `WAKE_BUSY_S` | `15.0` | The `busy` count of a wake session covers the utterances that ended this many seconds or less before the start of the wake's capture, see [Missed wakes](../wake.md#missed-wakes-and-the-busy-count). A number above 0; anything else stops the listener at start. |
| `VAD_MODEL` | unset | Path to `silero_vad.onnx`. When set, the VAD decides whether he is still speaking; otherwise a level 8 dB above the noise floor does. The listener exits at start if the file cannot be loaded. |
| `END_SILENCE_S` | `0.6` with `VAD_MODEL`, else `0.8` | Seconds without speech that end an utterance. |
| `MAX_UTTERANCE_S` | `20.0` | Longest single utterance. |
| `EARLY` | `1` | Early close ([Early close](../data-flow.md#early-close)); needs `WAKE_TEXT`. `0`, `off`, `false` or `no` turn it off: nothing is decoded early and the listener behaves as without it. `1`, `on`, `true` or `yes` leave it on; any other value stops the listener at start. |
| `STOP_HOLD` | `1` | The kinds of `.barge` and the stop and hold phrases ([Stop and hold](../behaviour.md#stop-and-hold)). `0`, `off`, `false` or `no` turn it off: `.barge` is empty and logged as `BARGE-IN` as before, and an utterance that is a whole stop or hold phrase is routed like any other. `1`, `on`, `true` or `yes` leave it on, any other value stops the listener at start. Needs `SPOOL_DIR`. Keep it on or off together with the relay's `IRIS_STOP_HOLD`, and deploy the relay first ([Stop and hold](../behaviour.md#stop-and-hold)). |
| `EARLY_POLL_S` | `0.3` | Seconds of audio between two partial decodes of an open capture. The decode is shared with barge-in. |
| `EARLY_CONFIRM_S` | `0.4` | Seconds without speech (at least one 100 ms chunk) that confirm a finished command is complete. A pause inside a request shorter than this does not cut it; see [Early close](../data-flow.md#early-close). |
| `EARLY_MAX_S` | `8.0` | A capture this long or longer is no longer decoded for the early close. |
| `TURN` | unset (off) | Semantic end-of-turn check; needs `WAKE_TEXT` and `VAD_MODEL`. `1`, `on`, `true` or `yes` turn it on, `0`, `off`, `false` or `no` leave it off, any other value stops the listener at start; with `TURN` off the other `TURN_*` values are not read. At a pause of `TURN_PAUSE_S` inside a wake or follow request (a capture of a conversation, or one that carries a keyword-spotter hit) the last 8 s of the capture go to the `iris-turn` scorer over `TURN_SOCKET`; when it answers P(complete) at or above `TURN_THRESHOLD` the capture closes at once and the session is spooled at once, skipping `END_SILENCE_S` and `DISPATCH_S`, and the `SESSION` line ends ` turn=model p=<score>`. An answer below the threshold, no scorer, a slow one (over `TURN_TIMEOUT_MS`) or a bad reply leaves the timers in charge, as without `TURN` (one `TURN failed (<reason>), the timers decide` line when it starts failing, `TURN ok again` when it works). A bare wake closed this way is not spooled: it waits for its command as before. See [Semantic end of turn](../turn.md). |
| `TURN_SOCKET` | `$XDG_RUNTIME_DIR/iris-turn.sock` | The scorer's unix socket (`iris-turn.service`). |
| `TURN_PAUSE_S` | `0.3` | Seconds without speech (at least one 100 ms chunk) at which the scorer is asked, once per pause. A number of 0.1 or more. Counted in the VAD's chunks, so a value of `END_SILENCE_S` or more never asks. |
| `TURN_THRESHOLD` | `0.98` | P(complete) at or above which the capture closes. A number above 0 and at most 1. |
| `TURN_MIN_S` | `3.0` | The capture must be this many seconds long (audio up to the pause, its half second of lead-in included) before the scorer is asked, so a pause right after her name or after the first words is never the end. A number of 0 or more. |
| `TURN_TIMEOUT_MS` | `150` | The longest the audio loop waits for the scorer. A whole number from 10 to 300. A scorer that has not answered the previous request is not asked again until it has. |
| `DUCK` | `1` | Turn the music down on a name wake (never on a weak one, a sound-alike), see [Ducking the music](../music.md#ducking-the-music). `0`, `off`, `false` or `no` turn it off, `1`, `on`, `true` or `yes` leave it on; any other value stops the listener at start. Needs `SPOOL_DIR`: the record of a duck, `.duck`, lives there. With `DUCK` off and `SPOOL_DIR` set a `.duck` left by the previous run is still put back at start. |
| `DUCK_LEVEL` | `20` | The volume, in percent, the music is turned down to: a whole number from 0 to 99; anything else stops the listener at start. |
| `DUCK_HOLD_S` | `1.0` | Seconds of calm, in a row, after which the volume is given back. A number of 0 or more; anything else stops the listener at start. |
| `DUCK_MAX_S` | `90.0` | A duck older than this many seconds is given back whatever is going on. A number above 0; anything else stops the listener at start. |
| `SOLOIST_BIN` | `~/.local/bin/soloist` | The Soloist binary the listener calls as `soloist ctl ...`; the relay reads the same variable. |
| `MIC_SILENT_S` | `10.0` (the unit sets `10`) | Seconds of digital silence (every sample exactly zero, which is what a muted or dead microphone delivers) after which the listener logs `MIC SILENT`, runs `MIC_UNMUTE_CMD` and writes `.mic-silent` (a notice the relay consumes) and `.mic-state` (the durable state, kept) in `SPOOL_DIR`. `0` turns the watchdog off. |
| `MIC_UNMUTE_CMD` | unset (the unit leaves it unset) | Opt-in: a command run with `sh -c` (no stdin, output discarded, killed after 5 s) on a thread of its own when the microphone goes silent, to unmute it (the listener keeps reading the microphone while it runs), for example `wpctl set-mute @DEFAULT_AUDIO_SOURCE@ 0` (the EMEET's touch mute button mutes the default source). Off by default because a mute may be deliberate: he mutes the EMEET with its button during calls, so the listener only detects and reports and nothing unmutes it unasked. `.mic-silent` says `unmuted` if the command exited 0, else `silent`, and is written when the command ends, not before. The relay only posts a notice about it to the room and never speaks it. |
| `KWS_THRESHOLD` | `0.25` | Keyword spotter threshold (sherpa-onnx default) for a keywords line without its own `#threshold`. The shipped file sets one on every line. |
| `KWS_SCORE` | `1.0` | Keyword spotter boosting score (sherpa-onnx default) for a keywords line without its own `:score`. The shipped file sets one on every line. |
| `KWS_STEM` | `epoch-13-avg-2-chunk-8-left-64` | The spotter model files are `encoder-<stem>.onnx`, `decoder-<stem>.onnx` and `joiner-<stem>.onnx` in `<kws-dir>`. The old gigaspeech model is `epoch-12-avg-2-chunk-16-left-64`. |
| `KWS_MODE` | `off` (the unit sets `shadow`) | What the spotter does with a weak wake: `off` nothing, `shadow` log it, `enforce` a weak wake needs a keyword hit. See [Wake detection](../wake.md#wake-detection). Any other value stops the listener at start. |
| `ASR_ENGINE` | `sherpa` | What runs the recogniser: `sherpa` (sherpa-onnx on the CPU) or `gpu`, the same model files with the encoder on an integrated GPU through Vulkan ([libs/iris-parakeet](../../../libs/iris-parakeet/README.md)). When the GPU engine cannot start or fails later, the listener logs why and goes on with `sherpa`. |
| `HOTWORDS_FILE` | unset | Hotwords file for Parakeet, one phrase per line, with an optional ` :score` (the shipped one holds `Iris` and the lamp's words). Needs `BPE_VOCAB` too. |
| `BPE_VOCAB` | unset (the unit sets the Unified vocabulary) | `bpe.vocab` of the Parakeet model that is loaded. With both files present Parakeet decodes with `modified_beam_search`, `max_active_paths` 1 and `HOTWORDS_SCORE`; otherwise it decodes greedy. |
| `HOTWORDS_SCORE` | `2.5` | Boost for the hotwords. Must be above 0. |

The unit also uses two shell variables that are not read by the program: `SRC` (the
PipeWire source `pw-record` captures, from `~/.config/iris/env`; unset records the default
source) and `M` (the model directory, `~/.local/share/iris/models`, which
`systemctl --user edit iris-listen` overrides). `ACK_SINK` takes the value of `IRIS_SINK`
from `~/.config/iris/env` when it is not set itself.

Event lines (journal). `READY`, `HOTWORDS`, `LISTENING` and `EOF` have no timestamp; all
others start with `t=<seconds>`, which is audio time (seconds of PCM read), so a `KWS` line
lines up with the `SHADOW` and `WAKE` lines:

| Line | Meaning |
|---|---|
| `READY` | Models loaded, with the spotter threshold, score and model stem, and `KWS_MODE`. |
| `HOTWORDS` | Once at start: `HOTWORDS on ...` (the files, score and `max_active_paths`) or `HOTWORDS off (<reason>), greedy decoding`. |
| `LISTENING` | A capture ended; waiting for the next. |
| `KWS` | The spotter fired: `KWS keyword=<label>`, at the audio time of the chunk that completed the hit (for the last word of a capture, up to 0.8 s after its end). Starts no capture. |
| `WAKE` | A wake phrase, with `command=...`, or `(waiting for command)` for a bare wake; for a wake by her name it ends ` name_at=<pos>` (`alone`, `first` or `last`, see [Where her name stands](../wake.md#where-her-name-stands)), which a sound-alike and "Friday" do not carry. |
| `SHADOW` | `KWS_MODE=shadow`: `SHADOW name wake kws=yes\|no rule=<rule>` or `SHADOW weak wake kws=yes\|no rule=<rule>`, one per wake, before its `WAKE` line, with ` name_at=<pos>` after the rule for a wake by her name. `<rule>` is the wake rule that matched: `slow_it_is`, `loose_bare`, `phrase`, `name_anywhere` or `friday` (see [Which rule matched](../wake.md#which-rule-matched)). No transcript. |
| `ENFORCE` | `KWS_MODE=enforce`: `ENFORCE weak wake dropped kws=no rule=<rule>`, a weak wake with no keyword hit that was not taken as a wake (a weak wake has no ` name_at=`). |
| `SPOOL` | `SPOOL failed (<what>: <error>)`: a spool file could not be written. `<what>` is `wav` (the recording; the session is still handed to the relay, without it) or `json` (the session itself: it did not reach the relay, and no `SESSION` or `HEARD` line follows). `<error>` is what the file system said, such as `No space left on device (os error 28)`. |
| `COMMAND` | A follow-up: speech without a wake phrase that joined or opened a session (inside the follow or answer window, or the next phrase of a wake or follow session still open). |
| `SESSION` | A session written to the spool, with its transcript (`text=...`), then ` origin=wake`, ` origin=follow` or ` origin=armed`, then ` bare=yes` for a session opened by an acknowledged bare name wake (not a sound-alike, ack clip played) whose command came after it (no ` bare=` otherwise), then ` early=yes` for a session closed early (no ` early=` otherwise), and ending ` silence_s=... decode_s=... wait_s=...`: the `END_SILENCE_S` in use (the `EARLY_CONFIRM_S` silence for an early close), the Parakeet decode time of the last utterance, and the seconds from the end of his speech to the spool write (silence, decode and the `DISPATCH_S` pause); or `SESSION empty (wake only)`. A session closed by the end-of-turn check (`TURN`) ends ` turn=model p=<score>` after ` wait_s=...`, with ` silence_s=` the `TURN_PAUSE_S` it waited (no transcript in the field). |
| `VAD` | Once at start, when `VAD_MODEL` loaded. |
| `ARMED` | The relay touched `.arm` (it just asked a yes/no question). `ARMED (answer without wake word)`: the answer window is open and the next utterance needs no wake word. `ARMED (follow window kept ...)`: his own wake or follow window was open and only got longer. |
| `FOLLOW` | The relay touched `.follow` (a reply was spoken to the end). `FOLLOW (reply spoken, window ends t=...)`: his follow window is open until then. `FOLLOW (answer window kept)`: an answer window was open and stays. |
| `EARLY` | `EARLY intent=<name> after_s=<capture seconds>`: a finished command was followed by `EARLY_CONFIRM_S` of silence and the capture was closed at once. No transcript. `EARLY unconfirmed (...)`: the final transcript was not a finished command after all, so the session waits for `DISPATCH_S`. See [Early close](../data-flow.md#early-close). |
| `TURN` | Once at start: `TURN on pause_s=... threshold=... min_s=... timeout_ms=...` or `TURN off` (`TURN needs VAD_MODEL` or `TURN needs WAKE_TEXT` when it was asked for without the VAD or without `WAKE_TEXT`). Later `TURN failed (<reason>), the timers decide` when the scorer starts failing (`no socket`, `timed out`, `scorer busy`, `connect: ...`, `bad reply`) and `TURN ok again`, each once per streak. No transcript and no score in either. See [Semantic end of turn](../turn.md). |
| `BARGE` | `BARGE name`, `BARGE hold` or `BARGE stop`: `.barge` was written, with the kind it holds afterwards (a weaker kind never replaces a stronger one). `name`: her name (Iris), a "Friday" wake at the start of the utterance or a stop word in a partial transcript heard while Iris was speaking. `hold` or `stop`: the whole utterance was a hold or stop phrase, or a stop phrase led a longer utterance (`stop`), heard while she spoke or while a request was working in silence. `BARGE failed (<error>)`: the file could not be written and the utterance was routed as before. No transcript. With `STOP_HOLD` off the line is `BARGE-IN` and only the partial transcript writes it. `SESSION dropped (stop)`: a consumed stop phrase dropped the open session that was not spooled yet. |
| `ignored` | Speech without a wake phrase that is neither a follow-up nor a media command, dropped (`WAKE_DEBUG` adds the text); `ignored (name mid-sentence)` instead of `ignored (no wake phrase)` when her name stood in the middle of the sentence, which does not wake her (`WAKE_DEBUG` adds the text to that line too); or, with `VAD_MODEL`, `ignored (no speech)`: a capture the VAD never heard speech in, dropped without a Parakeet decode; or `ignored (acknowledgement)`: a capture that overlapped the acknowledgement clip and held nothing but the clip's own words (see [The acknowledgement](../data-flow.md#the-acknowledgement-and-speech-over-it)). An empty transcript in an open window is `ignored (no wake phrase)` too, since only words make a follow-up. |
| `HEARD` | A lone media command with no wake phrase, spooled at once as its own session (`audio_s`, `text=...`, ` origin=heard`). |
| `SPEECH` | An utterance and its text when `WAKE_TEXT` is unset (a `LISTEN_ALL` loud capture). |
| `sound` | The per-second level line (`LEVELS`). |
| `dbg` | Partial transcripts (barge-in and the early close) and the spotter's token timestamps (`LISTEN_DEBUG`). |
| `MIC SILENT` | `MIC SILENT (digital silence for <secs>s)`: the input was all zeros for `MIC_SILENT_S` seconds, so the microphone is muted or dead. Once per episode. `.mic-state` in `SPOOL_DIR` then says `silent` and since when (the notice `.mic-silent` is consumed by the relay, the state stays). |
| `MIC UNMUTE` | When `MIC_UNMUTE_CMD` is set, once the command has ended (at most 5 s after `MIC SILENT`, with the same `t=`): `MIC UNMUTE ran` (exit 0), or `MIC UNMUTE failed (exit <code>)`, `(could not start: <error>)`, `(timed out after 5s)` or `(killed by a signal)`. |
| `MIC OK` | `MIC OK after <secs>s`: sound again after a `MIC SILENT`. Once per episode. `.mic-state` says `ok` from then on; it also says `ok` at the first sound after the listener starts. |
| `DUCK` | `DUCK from=<n> to=<level>`: the music was turned down from `n` percent. `DUCK failed (<reason>)`: a `soloist` call failed or timed out (2 s); logged once, then quiet until a call succeeds again. |
| `UNDUCK` | `UNDUCK to=<n>`: the volume was given back. `UNDUCK skipped (volume changed)`: someone had changed it since, so it was left alone. `UNDUCK failed (<reason>)`: the player could not be reached; the record is kept and the restore tried again (logged once). `UNDUCK gave up (<reason>), .duck kept`: 6 failed tries. |
| `MISS` | `MISS kept=<n>`: a wake followed `n` empty captures and they were written to `MISS_DIR`. Only logged when `n` is above 0. |
| `EOF` | stdin closed. |

## The GPU engine

`ASR_ENGINE=gpu` moves the recogniser's encoder to an integrated GPU. The model files, the
features, the hotword settings and the retry of an empty decode stay the same. Word errors,
false wakes and recognised names are equal within the noise of `tools/asr-bench`. Two things
differ: on unclear speech the engines often choose different words, and the GPU engine writes
something down more readily, so noise without speech gives it a text a little more often. What
it needs, how it was measured and how close the two are is in
[libs/iris-parakeet](../../../libs/iris-parakeet/README.md).

Switch it on in `~/.config/iris/env`, which the unit loads:

```bash
echo 'ASR_ENGINE=gpu' >> ~/.config/iris/env
systemctl --user restart iris-listen
journalctl --user -u iris-listen -n 20 | grep 'ASR engine'
```

The weights then live in GPU memory, which a machine short of memory does not swap out like
those of the CPU engine; the first decode after a long silence stays fast.

The log then has `ASR engine=gpu device="..."`. When it has `ASR engine=gpu failed, using
sherpa: ...` instead, the listener works as before and the line says why, for example that the
service has no access to the GPU: `getfacl /dev/dri/renderD128` must list its user, which on a
desktop is the case while that user is logged in at the screen. Remove the line and restart to
go back.

## Match mode

`iris-listen --match` reads transcripts from stdin, one per line, and prints one line per
transcript: the wake matcher's answer, for measuring a change to the wake rule against a list of
transcripts. It loads no models, reads no audio and needs no environment variables, so it runs
anywhere, and it ends when stdin does (or stdout closes). An empty line is a transcript with no
wake. A trailing carriage return is dropped, and bytes that are not UTF-8 are replaced.

Each output line has five tab-separated fields, with `-` for an empty one:

| Field | Value |
|---|---|
| 1 | `wake` or `none` |
| 2 | the rule: `slow_it_is`, `loose_bare`, `phrase`, `name_anywhere` or `friday` ([Which rule matched](../wake.md#which-rule-matched)) |
| 3 | the strength: `name` or `weak` |
| 4 | where her name stood: `alone`, `first` or `last` for a wake by name ([Where her name stands](../wake.md#where-her-name-stands)), `-` for a sound-alike or "Friday"; a `none` line says `mid` when her name stood in the middle of the sentence, which is why it did not wake |
| 5 | the command, empty (`-`) for a bare wake |

```
$ printf '%s\n' 'Iris, what time is it' 'Can you hear me, Iris?' 'Did you ask Iris about it?' | iris-listen --match
wake	phrase	name	first	what time is it
wake	name_anywhere	name	last	Can you hear me
none	-	-	mid	-
```

Save the output before and after a change and compare the two files line by line.
