# Semantic end of turn

After his last word the listener waits `END_SILENCE_S` of quiet to close the capture, and then
`DISPATCH_S` before it writes the session to the spool, so a request that is already finished
still waits out two fixed timers. The early close ([Early close](data-flow.md#early-close))
skips both for a plain command. `TURN` is the same idea for any request: a small model listens
to the request so far and says whether he has finished speaking, and when it is sure the
capture closes at once.

**It is off unless `TURN` is set**, because on the audio measured so far it cuts too many
requests in the middle (see [Measuring it](#measuring-it)). With it off, or with the scorer
missing, nothing about the listener changes.

## How it works

- The model is Pipecat's open Smart Turn v3.2 (`smart-turn-v3.2-cpu.onnx`, BSD-2-Clause,
  Hugging Face `pipecat-ai/smart-turn-v3`): a Whisper Tiny encoder with a linear head, about 9 MB.
  Its input is the last 8 s of audio, 16 kHz mono, zero padded at the front, scaled to zero
  mean and unit variance, then Whisper log-mel features (80 bins, 400 sample window, hop 160,
  800 frames); its output is one number, P(the turn is complete). It is not language specific,
  it never sees a transcript. `deploy/voice/fetch-models.sh smartturn` downloads the file
  (pinned to one revision) into `~/.local/share/iris/models` and checks its sha256.
- **The scorer** is `iris-turn.service`, a small Python program (`services/iris-turn`, numpy and
  onnxruntime from uv at pinned versions) that keeps the model loaded and answers one request
  per connection on `$XDG_RUNTIME_DIR/iris-turn.sock`: a little-endian u32 sample count and
  that many s16le samples in, one line `P <probability>` or `ERR <reason>` out. It keeps and
  logs nothing. The features are the upstream extractor written with numpy only.
  The listener could not call onnxruntime itself: the copy inside the sherpa-onnx library is not
  exposed by its Rust crate, so it would take a second onnxruntime in the binary and a feature
  extractor in Rust on the always-on audio path. A separate process keeps that path as it is,
  and is the same shape as the voiceprint scorer ([The voiceprint gate](voiceprint-gate.md)).
- **The check** runs in the listener while a capture is open and belongs to a wake or follow
  conversation (a wake or follow session is open, or a follow window covers its start), or
  carries a keyword-spotter hit, so a room utterance that is no request is never touched. When
  `TURN_PAUSE_S` of quiet follows speech, and the capture was at least `TURN_MIN_S` long when
  the pause began, the audio is sent to the scorer, once per pause. At P(complete) of
  `TURN_THRESHOLD` or more the capture closes as an early close does: it is transcribed, joins
  its session, and the session is spooled at once, ending its `SESSION` log line
  ` turn=model p=<score>` (the transcript is never in the field). A capture that only holds a
  bare wake ("Iris.") has no command in it yet, so it is not spooled and the session waits for
  the command as before.
- **Fail open.** The listener never waits on the scorer for more than `TURN_TIMEOUT_MS` (a
  worker thread makes the call, so even a scorer that hangs in `connect` cannot stall the
  audio loop, and a scorer still busy with an earlier request is not asked again). No socket,
  a timeout, `ERR`, a bad reply and a score under the threshold all leave `END_SILENCE_S` and
  then `DISPATCH_S` in charge, exactly as without `TURN`. The journal says
  `TURN failed (<reason>), the timers decide` once when it starts failing and `TURN ok again`.
  A capture outside a conversation is asked about only when it carries a keyword-spotter hit,
  so with `TURN` on a room utterance that sounds like her name can be split at a pause
  and reach the wake-free judge as two shorter utterances;
  the rest of the room log is segmented as before. With `TURN` off nothing changes.
- The spool json has no new key: a reader cannot tell a session closed by the model from any
  other, except in the log.

## Settings

All in [iris-listen](config/iris-listen.md): `TURN`, `TURN_SOCKET`, `TURN_PAUSE_S`,
`TURN_THRESHOLD`, `TURN_MIN_S`, `TURN_TIMEOUT_MS`. The scorer's own: `IRIS_TURN_THREADS`
(onnxruntime threads, default 2) in `iris-turn.service`. To turn it on: install the component,
fetch the model, start the scorer, set `TURN=1` in iris-listen's environment and restart
iris-listen (the next steps the installer prints for `turn` say the same). The check is off
unless `TURN` is set.

## Measuring it

`tools/turn-replay/replay.py` replays saved audio through the listener's own pause detection
(the Silero VAD in 100 ms chunks) and the model, and counts, for a setting, how much earlier
requests would close and how many it would cut in the middle (a request is a chain of captures
the fixed timers would join into one session; a cut is a pause that his speech continues
after, inside a capture or between two captures of one request). It also times the scorer.
`collect` writes one line of numbers per capture (never audio or text; keep it outside the
repository); `analyse` prints a setting or a grid; `latency` times the scorer in process and
over its socket.

The gate for shipping it on: at most 2 % of real requests cut, and a median saving of at least
0.3 s. It was run on his saved wake and follow captures and on the relay's saved sessions
(2026-12-15).

**Conclusion: `TURN` ships off. On this room's far-field audio the model splits mid-request
pauses too often.** The headline numbers are those for requests of 8 s or less (a request is a
chain of captures the timers would join), with pauses right after her name and bare-wake
captures not counted as cuts: at thresholds 0.9 to 0.95 and a 0.3 s pause, about 10 to 16 % of
requests are cut in the middle; at 0.98 with no minimum length, 27 % close early and 5.6 % are
cut. Only settings that close early on a few percent of requests get the cut rate to 2 % or
below. Numbers measured on 2026-12-15; rerun `replay.py` for current ones. What it showed:

- A pause of 0.3 s is enough for the model to decide, and the saving per early close is
  `END_SILENCE_S` minus the pause plus `DISPATCH_S`.
- The model fires at a pause inside a request almost as often as at the end of one. Spoken
  requests are full of sentence-final pauses ("Iris." and then the question, a first sentence
  and then a second), which it rightly calls complete; the end of a request cannot be told
  from them by the audio alone. A setting that closes early on about half of the requests
  cuts a large share of them.
- Raising the threshold and the minimum length trades one for the other. The settings where the
  share of cut requests falls to the limit (the defaults of `TURN_THRESHOLD` and `TURN_MIN_S`
  are the most careful ones measured) close early on only a few requests in a hundred, so the
  median saving is zero. No setting met both limits.
- The scorer answers in a few tens of milliseconds over its socket (two threads are faster
  than one), which is why `TURN_TIMEOUT_MS` is 150: a limit of 60 ms would fail on one thread.

Ideas that would change the result, not done here: let the transcript decide too (the
recogniser's own punctuation at the end of a partial decode, a question mark or a full stop),
or give the model the follow-up window as context. Rerun the replay on new audio before
turning `TURN` on.
