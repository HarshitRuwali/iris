# The voice loop

Iris at the desk: Harshit speaks, Iris answers out loud and in a Matrix room. It runs
on the box as three systemd user services (the speech server, the listener and the relay)
and uses Hermes as the brain. This is the working loop that was set up on 2026-10-13/14;
the code here is its home in the repo. `irisd` (the planned long-term voice edge, see
`services/irisd`) is still a stub and will replace these programs later.

## Hybrid mode

The mic is always open, but it is not an open conversation: a TV, a video or other people
must not move the player or reach Hermes. So what a spoken sentence does depends on how it
started (the relay's source calls the same rules "basic mode"):

- **With "Iris"** (first word, or anywhere in the sentence), **or "Friday" at the very start
  of the utterance** (see [The Friday rule](#the-friday-rule)), it is a request,
  and everything works: the local commands, music, anything for Hermes. For `FOLLOW_S`
  after that wake, speech needs no wake word again. Only a new wake restarts that window;
  a follow-up does not extend it. A request with pauses in it stays one session: speech
  with no wake word still joins a wake or follow session that has not been written out
  yet, even after its window has ended, up to `SESSION_MAX_S` of audio in the session.
  A sound-alike of her name ("here it is", "alice") is only a weak wake; what the keyword
  spotter adds to it is in [Wake detection](#wake-detection).
- **Without a wake word, a short music command still works**: "stop the song", "next
  song", "volume down", "louder", "pause the music". It must be one utterance of at most
  `HEARD_MAX_WORDS` words and `HEARD_MAX_S` seconds, hold a media word (song, songs,
  music, track, spotify, player, playback, volume, louder, quieter, softer) and be said
  outside a wake window, with no wake or follow session open. It is spooled on its own as
  origin `heard` and the relay runs only the music and volume intents for it, locally,
  never through Hermes.
- **Any other speech without a wake word is dropped.** The listener drops it before the
  spool, or the relay deletes the session without a word, a post or a history entry.
- **The answer window.** When Iris puts a yes/no question to him (a reply of hers ending
  "Yes or no?", a Hermes approval, the reminder), the relay touches `.arm` once the prompt
  has been spoken, and for `ARM_S` he can answer without a wake word. If his own wake or
  follow window is already open, `.arm` only lengthens it and what he says stays a
  `follow` session: it never turns that window into an answer window. The rules for what
  answers:
  - Nothing answers a question whose prompt has not been spoken yet (it is queued behind
    another reply or question, so he has not heard it). A "yes" then is not an answer, and
    the question is not reminded about either.
  - Her own question (a reply ending "Yes or no?"): a `wake` or `follow` yes or no answers
    it, and so does an `armed` one when it is a short yes or no (at most six words) that
    arrives within 20 s of the question being spoken.
  - A Hermes approval (Hermes asks to run something risky): only a `wake` or `follow` yes
    or no counts, so a TV line cannot approve it. The prompt ends "To approve, say my
    name, then yes." (her prompt never says a wake word, so her own voice cannot answer
    it). An `armed` yes or no is dropped, and an unanswered approval is denied when
    it lapses.
  - A music command ("Iris, stop the song") is never an answer, although "stop" alone is a
    no. It runs and the question stays open.
  - Anything else in the window is dropped, except a `heard`-style music command, which
    runs. Ordinary replies never open the window: after one he says "Iris" again, or
    speaks inside the `FOLLOW_S` window of his own wake.

Barge-in is just as narrow: only her name, a "Friday" wake or a stop word said over a reply
stops her.

### The Friday rule

"Friday" is a second name for her (she is still Iris). Unlike "Iris" it is an everyday word
("see you Friday", "Friday is the deadline"), and a TV says it all the time. So it wakes her
only at the very start of what he says, never in the middle of a sentence. The listener
reads the original transcript, punctuation included, and skips any leading address words
("hey", "hi", "ok", "okay") and hesitations ("um", "uh", "hmm", "so"). If the next word is
"Friday" (not "Fridays" or "Friday's"), it wakes her when one of these holds:

- an address word came before it ("Hey Friday pause the music", "Okay Friday what time is
  it?");
- it is the last word ("Friday", "Um, Friday");
- a comma, full stop, exclamation mark or question mark follows it at once ("Friday,
  pause the music.", "Friday.");
- the words after it open a request: a question word (what, when, where, who, how, why,
  which), a command verb (play, pause, stop, resume, skip, turn, set, tell, remind, add,
  send, give, find, search, put, mute, unmute, volume, please), or "can", "could", "would"
  or "will" followed by "you" ("Friday what time is it?", "Friday can you pause the
  music"). Parakeet drops the comma after a leading "Friday", even when he pauses, so this
  is the case that matters in practice. The list is `REQUEST_STARTS` in `lib.rs`.

The command is the text after it, with the leading punctuation removed ("pause the
music."); a bare "Friday" is a bare wake.

It does not wake her when "Friday" comes later in the sentence, or when it is the first
word but what follows is not punctuation, not a request and not preceded by an address
word: "Friday is the deadline for the report.", "See you Friday.", "So Friday night we
went out.", "And Friday we'll go.", "Friday will be busy.", "Friday next week we fly.",
"The meeting moved to Friday, I think.", "Fridays are busy." A misspelling of "Friday" never counts either (loose spelling is for "Iris" only).
The same rule decides barge-in: a partial transcript that starts with a "Friday" wake
("Friday, stop") interrupts her, a TV line "see you Friday" does not.

The relay accepts a leading "Friday" in a local command ("Friday, pause the music") but
not a trailing one. Her own voice must never wake her: Hermes is told not to start a reply
with the word, and the relay enforces it when speaking, reading any sentence that starts
with "Friday" as "On Friday" (`speech_text` in `iris_voice_relay.py`). The rule is
`friday_wake` in `services/iris-listen/src/lib.rs`.

## Wake detection

Three things decide whether an utterance wakes her: Parakeet's transcript (with the name
boosted), the wake matcher on that transcript, and a keyword spotter that listens to the
audio itself.

### Hotword boosting in Parakeet

Parakeet decodes with `modified_beam_search` and the hotword "Iris", so the name comes out
spelled "Iris" more often than a greedy decode manages for his voice. Three settings turn it
on (`iris-listen.service` sets the two files):

- `HOTWORDS_FILE`: `services/iris-listen/data/hotwords-iris.txt`, one line, `Iris`. The casing matters:
  "IRIS" is encoded as `▁I R I S` and boosts the very common token `▁I` at every frame,
  which breaks ordinary transcripts.
- `BPE_VOCAB`: `services/iris-listen/data/parakeet-tdt-0.6b-v3.bpe.vocab`, the BPE vocabulary sherpa-onnx
  needs to encode the hotword (see below).
- `HOTWORDS_SCORE`: the boost, default `2.5`. The sherpa-onnx Rust binding defaults to 0,
  which boosts nothing, so the listener always sets one (a zero or negative value stops the
  listener at start). Around 6 other words start coming out as "Iris"; 2.5 leaves a margin.

With both files present the recognizer also sets `max_active_paths` to 1. sherpa-onnx's own
default of 4 drops words with this model (in the evaluation 216 of 342 recorded commands
changed and many came back empty); with 1 the words are those of the greedy decode plus the
boost. When either file is unset or missing the listener keeps greedy decoding and logs one
line, `HOTWORDS off (<reason>), greedy decoding`; with boosting on it logs `HOTWORDS on ...`.

Evaluation on 29 recorded calls of the name (counts only; the recordings stay private):
29 of 29 woke with the wake matcher below, against 25 of 29 greedy on the same host; none
of 342 commands changed, no false wake in 1.12 hours of other audio, decode time about 5
percent longer. The evaluation ran on a different CPU than the box, so the box's counts will
differ a little.

**The vocabulary.** `services/iris-listen/data/parakeet-tdt-0.6b-v3.bpe.vocab` has 8,192 lines
(`<piece>`, a tab, `<score>`). It was generated from the SentencePiece tokenizer of NVIDIA's
Parakeet TDT 0.6B v3 (`nvidia/parakeet-tdt-0.6b-v3`, licence CC-BY-4.0) with
`generate_bpe_vocab_from_tokenizer()` from sherpa-onnx's `scripts/nemo/generate_bpe_vocab.py`
at tag v1.13.8, the version `services/iris-listen/Cargo.toml` pins. To regenerate it, run that
script (`python generate_bpe_vocab.py --model nvidia/parakeet-tdt-0.6b-v3 --output
parakeet-tdt-0.6b-v3.bpe.vocab`; it needs NeMo, so use a container), or load the model's
`tokenizer.model` (the SentencePiece file inside the `.nemo` archive) and call the function
on it, which is what produced the committed file. Piece `i` must equal the entry with id `i`
in the int8 model's `tokens.txt`; `services/iris-listen/tests/bpe_vocab.rs` checks that when
`IRIS_TEST_PARAKEET_DIR` names the model directory (it always checks the line count), and
`cargo test` runs it.

### The keyword spotter

`iris-listen` also runs the sherpa-onnx keyword spotter on the audio. The model is
`sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`, the chunk-8 fp32 files (`KWS_STEM`, default
`epoch-13-avg-2-chunk-8-left-64`: `encoder-<stem>.onnx`, `decoder-<stem>.onnx`,
`joiner-<stem>.onnx`, and `tokens.txt`). Download it from the official release, check the
checksum and unpack it into the model directory (`$M`, `~/Developer/feasibility/models`):

```
curl -L -o /tmp/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20.tar.bz2 https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20.tar.bz2
echo "68447f4fbc67e70eee3a93961f36e81e98f47aef73ce7e7ca00885c6cd3616a6  /tmp/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20.tar.bz2" | sha256sum -c -
tar -xjf /tmp/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20.tar.bz2 -C ~/Developer/feasibility/models
```

The keywords file lists tokens that are in the model's `tokens.txt`: for this model CMU
phones with a stress digit, one keyword per line, each with its own boost (`:1.0`),
threshold (`#0.1`) and label (`@...`). `services/iris-listen/data/keywords-iris.txt` has five lines for
"Iris": the dictionary pronunciation (`AY1 R AH0 S`, label `IRIS`), the usual vowel
(`AY1 R IH0 S`), `EH1 R IH0 S` for "eris"/"aires" spellings, and two with a `D` for the
flapped "r" the model heard in his voice. The variants were picked from the same recordings
the numbers below come from. The spotter needs no lexicon or BPE model: the Rust
`KeywordSpotterConfig` has no such fields, and a line with a token that is not in
`tokens.txt` stops the listener at start. To turn a new word into phones, use sherpa-onnx's
`text2token` with `--tokens-type phone+ppinyin` and the model's `en.phone` lexicon, or write
them by hand. The per-line boost and threshold override `KWS_SCORE` and `KWS_THRESHOLD`.
The old gigaspeech spotter still loads with `KWS_STEM=epoch-12-avg-2-chunk-16-left-64` and
a keywords file of BPE pieces.

The spotter hears every chunk, captures included. A hit is logged as `KWS keyword=<label>`
at the audio time of the chunk that completed it and remembered; it starts no capture and
wakes nothing by itself. Measured on the 29 recorded calls: 24 of 29 heard, none of the 10
sound-alike false wakes, no false alarm on empty or TV captures, 2 on 342 commands, about 6
percent of one core, and a hit 0.4 to 0.8 s after the word.

### Name and weak wakes

The wake matcher (`wake_command` in `services/iris-listen/src/lib.rs`) is unchanged. Each wake
it finds is classified:

| Strength | When | Examples |
|---|---|---|
| name | the word "iris" or "iris's" anywhere in the transcript, or the Friday start rule | "Iris, what time is it?", "Okay, but Iris, ...", "Friday, pause the music." |
| weak | every other wake: a sound-alike from the `WAKE` list, the loose spelling of a short utterance, the bare "It is" | "Here it is.", "Alice, play some music.", "Eris.", "Irus.", "It is." |

A name wake never needs the spotter. A weak wake is the kind that a TV or a stray phrase can
produce (5 of the 10 recorded sound-alike false wakes still woke with boosting on), so it is
the one the spotter can confirm.

### KWS_MODE and the rollout plan

`KWS_MODE` says what the spotter does with a weak wake:

- `off` (the program's default): the spotter is not consulted; every wake behaves as before.
- `shadow` (what `iris-listen.service` sets): behaviour as in `off`, and for every wake the
  listener logs `SHADOW weak wake kws=yes|no` or `SHADOW name wake kws=yes|no`, with the
  audio time and no transcript.
- `enforce`: a weak wake without a keyword hit is not a wake. The utterance is routed as if
  it held no wake phrase (a follow-up inside a window or open session, a lone media command,
  or ignored), and the listener logs `ENFORCE weak wake dropped kws=no`. Name wakes are
  unchanged.

Any other value stops the listener at start. An utterance has a keyword hit when a hit falls
between 0.3 s before the start of its audio and 0.8 s after its end (`KWS_LEAD_S` and
`KWS_TAIL_S` in `lib.rs`). The 0.8 s is the longest delay measured between a word and its
hit, and it is why, at the end of every capture, the listener feeds the spotter 0.8 s of
silence before the transcript is routed: a word at the very end of an utterance is still
detected. Each hit counts for one utterance only.

Plan: run `shadow` for a few days, then compare the lines in the journal:

```
journalctl --user -u iris-listen | grep -c 'SHADOW weak wake kws=yes'
journalctl --user -u iris-listen | grep -c 'SHADOW weak wake kws=no'
journalctl --user -u iris-listen | grep -c 'SHADOW name wake kws=yes'
journalctl --user -u iris-listen | grep -c 'SHADOW name wake kws=no'
```

A weak wake with `kws=no` is what `enforce` would drop: if those are mostly real calls,
keep `shadow`; if they are TV or noise, switch with `systemctl --user edit iris-listen`
(`KWS_MODE=enforce`) and watch for missed calls. A name wake with `kws=no` is a call the
spotter misses (the recorded recall is 24 of 29, which is why a name never depends on it).
The numbers behind this come from 29 automatically labelled clips; a guided recording
session (100 or more calls at several distances, with and without a TV, and a second session
as a held-out set) should come before trusting them or switching to `enforce`.

### Recording a training session

`deploy/voice/record-wake-session.py` records that guided session on the box. Iris speaks
each instruction through the EMEET and beeps, and the clip after every beep is kept with
its label: "Iris", "Hey Iris", "Okay Iris" and the name before a short request, at the
desk, softly and from about three metres, then sound-alike words that must not wake her
("it is", "Irish", "virus" and others). It stops `iris-listen` for the session and starts
it again at the end, also on Ctrl-C. Each block plays as one file over one continuous mic
recording, because the EMEET firmware hangs on rapid stream open and close.

```
deploy/voice/record-wake-session.py --dry-run          # the plan, nothing played
deploy/voice/record-wake-session.py --quick            # two clips per block, a test run
deploy/voice/record-wake-session.py --condition tv-on  # a full session, labelled
```

It needs `iris-tts --serve` running (for the spoken instructions). A session goes to
`~/.local/share/iris/wake-sessions/<UTC stamp>/` (`--out` changes the parent): `session.wav`,
`clips/*.wav` and `labels.csv` (`id,file,label,phrase,condition,start_s,end_s`). Run it
twice on different days: one session to tune or train on, the other as the held-out test.

## Pieces

| Piece | Path | Job |
|---|---|---|
| `iris-listen` | `services/iris-listen` | Rust listener. Reads the mic stream, transcribes every utterance with Parakeet (sherpa-onnx), recognises the wake phrase ("Iris", or "Friday" at the start of an utterance) and short media commands that need none, writes finished sessions to the spool directory, plays acknowledgement clips, detects barge-in on her name or a stop word. |
| `iris-voice-relay` | `services/iris-voice-relay/iris_voice_relay.py` | Python relay (stdlib only). Takes sessions from the spool, answers plain commands locally, starts Hermes runs for requests, speaks replies sentence by sentence while Hermes is still writing them (through `iris-tts`, see steps 5 and 7 of [Data flow](#data-flow)), posts handled sessions to the Matrix room, handles yes/no questions, drops sessions that carry no wake phrase and are neither a media command nor an answer. |
| `iris_intents` | `services/iris-voice-relay/iris_intents.py` | The relay's local fast path: a pure phrase matcher (stdlib only). Installed beside the relay as `~/.local/bin/iris_intents.py`. |
| track search | `services/iris-voice-relay/iris_spotify_search.py` | Finds one Spotify track by name through Hermes's own `spotify` plugin, for the local "play <name>" (see [The local fast path](#the-local-fast-path)). The relay runs it with Hermes's Python (`HERMES_PYTHON`), so the plugin's login and token refresh are reused, never copied. Installed beside the relay as `~/.local/bin/iris_spotify_search.py`. |
| `iris-tts` | `services/iris-tts` | Rust speech server: Kokoro through sherpa-onnx. `iris-tts --serve` keeps the model loaded and answers one JSON line per request on a private Unix socket, so a reply does not pay a model load. Without `--serve` it is the one-shot command line the old `iris-spike-tts` spike had, used by `make-clips.sh`, `smoke-test.sh` and as the relay's fallback. See [iris-tts](#iris-tts). |
| `iris-tts.service` | `deploy/voice/iris-tts.service` | systemd user unit that runs `iris-tts --serve` on `%t/iris-tts.sock` (in the runtime directory) with the Kokoro model from `IRIS_TTS_MODEL`, speaker 21 and six threads (a sentence of a dozen words synthesises in about half a second on the box; two threads took twice that). It starts before the relay. `install.sh` installs it but does not enable it (see [Install](#install)). |
| units | `deploy/voice/iris-listen.service`, `deploy/voice/iris-voice-relay.service` | The listener's and the relay's systemd user units as installed on the box. |
| keywords | `services/iris-listen/data/keywords-iris.txt` | Keyword spotter keywords (phones, five lines for "Iris"). The listener builds the spotter at start and feeds it every chunk (see [Wake detection](#wake-detection)), so the file and the spotter model must exist. |
| hotwords | `services/iris-listen/data/hotwords-iris.txt`, `services/iris-listen/data/parakeet-tdt-0.6b-v3.bpe.vocab` | The hotword for Parakeet (`Iris`) and the BPE vocabulary it is encoded with. `install.sh` copies both to `~/.local/share/iris/` and the unit points `HOTWORDS_FILE` and `BPE_VOCAB` at them. |
| installer | `deploy/voice/install.sh` | Builds and installs everything above. |
| clips | `deploy/voice/make-clips.sh` | Regenerates the acknowledgement and "on it" clips from the phrases in `services/iris-voice-relay/phrases/ack.txt` and `services/iris-voice-relay/phrases/working.txt` (one per line; the relay owns them). |
| music | `deploy/voice/soloist/soloist.service` | The Spotify Soloist Connect speaker "Iris" on the EMEET (see [Music](#music)). |
| smoke test | `deploy/voice/smoke-test.sh` | Runs rendered speech through the listener with the real models and checks what reaches a temporary spool (a wake, "Iris" or a leading "Friday", is spooled once, "Friday" inside a sentence is not a wake, a short pause does not split a request, noise is dropped, a short media command is spooled alone as `heard`, background speech is dropped and does not chain the follow window, hotword boosting is on, the spotter logs a `KWS` hit for the spoken name, and a name wake survives `KWS_MODE=enforce`). Plays nothing and never touches the live spool. |
| room | `deploy/voice/create-voice-notes-room.py` | Creates the encrypted Matrix room once. |
| runbook | `docs/voice-loop.md` | This document. `install.sh` copies it to `~/.hermes/docs/voice-loop.md`, Iris's runbook on the box, so edit it here and re-run the installer, never the copy. |

## Data flow

```
EMEET mic -> pw-record -> iris-listen -> voice-spool/<ms>.wav + <ms>.json
                              |                      |
                              | ack clip (pw-play)   v
                              |             iris-voice-relay -> Hermes /v1/runs (one run per request)
                              |                      |
                              |  .arm / .barge       +-> spoken reply (iris-tts -> pw-play, EMEET speaker)
                              +<---------------------+-> Matrix room "Iris voice notes" (hermes send)
```

1. `pw-record` pipes s16le mono 16 kHz PCM into `iris-listen`.
2. With `WAKE_TEXT=1` (the production setting) every chunk louder than the noise floor
   plus 15 dB starts a capture (with the half second of audio before it as lead-in, kept
   for every chunk so a capture right after another one gets the real preceding audio),
   which is transcribed, and the transcript decides:
   - **Wake.** The transcript starts with a wake phrase ("Iris", "Hey Iris" and the
     spellings Parakeet produces for Harshit's voice), or the word "Iris" appears anywhere
     in it, or it starts with "Friday" under the start-only rule below
     ([The Friday rule](#the-friday-rule)): a session opens, origin `wake`. As the
     first word his "Iris" is often heard as a common phrase ("I see", "I miss"),
     mid-sentence it comes through, so a sentence that only names her is sent whole and
     Hermes answers `[IGNORE]` if he was talking about her rather than to her. A short
     utterance of one to three words spelled close to a bare name also counts as a bare
     wake (within two edits of "iris", "hey iris" or "hi iris"); a false hit costs one
     acknowledgement. "Friday" is never matched by spelling. A bare wake phrase plays a
     short acknowledgement clip and waits for the command. "Friday" is matched on the
     transcript only: the keyword spotter has no Friday entry. Each wake is a name wake
     or a weak one, and `KWS_MODE` decides whether the spotter has a say in a weak one
     (see [Wake detection](#wake-detection)).
   - **Follow-up.** No wake phrase, but the speech began inside the window a wake phrase
     opened (`FOLLOW_S`; origin `follow`) or the answer window the relay's `.arm` opened
     (`ARM_S`; origin `armed`), or it is the next phrase of a wake or follow session that
     has not been written out yet (see step 3). It joins the open session, or starts one.
     When his own wake or follow window is already open at the time of the `.arm`, `.arm`
     only lengthens it (to `ARM_S` from the touch, if that is later) and it stays a follow
     window, so his speech keeps the origin `follow` and is saved like any follow-up.
   - **Heard.** No wake phrase, outside any wake or follow window (or inside only the
     answer window) and with no wake or follow session open: a lone short media command
     (see [Hybrid mode](#hybrid-mode)). It is
     written to the spool at once as a session of its own, origin `heard`. It never joins
     an open session, plays no acknowledgement, is not saved for training and does not
     touch either window.
   - Anything else is dropped (`ignored`).

   The keyword spotter hears every chunk, captures included. A hit is logged and
   remembered with its audio time; it starts no capture. What it does to a weak wake is
   `KWS_MODE`; see [Wake detection](#wake-detection).
3. An utterance ends when the Silero VAD (`VAD_MODEL`) hears no speech for `END_SILENCE_S`,
   or, without a VAD model, when the level stays near the noise floor for that long; music
   without a voice does not hold it open. A pause longer than `END_SILENCE_S` therefore
   ends an utterance, but it does not send the session: while a capture that has heard
   speech is open the session waits, and the next utterance joins it. The session is
   written to the spool `DISPATCH_S` after the end of the last utterance, once he has
   stopped talking (a long stretch of talking is cut at `MAX_UTTERANCE_S`). So "Yes. ...
   but don't restart it" with a short pause in between goes out as one session, never as a
   bare "Yes". With a VAD model, a capture in which the VAD never heard speech (music
   without vocals) is dropped without running Parakeet (`ignored (no speech)`). For
   `FOLLOW_S` after a wake phrase, speech needs no wake word: it joins the session if that
   is still open, otherwise it starts a new session, which is dispatched on its own. Only
   a wake phrase (or the relay's `.arm`) opens or restarts that window; a follow-up does
   not extend it, so a TV that keeps talking cannot hold it open, and the window starts
   closed, so nothing is a follow-up before the first wake. A long request with pauses in
   it does not depend on the window: speech with no wake word joins a still-open wake or
   follow session whenever it arrives, until the session holds `SESSION_MAX_S` seconds of
   audio. After that the session is written out as usual and further speech is routed as
   if none were open, so background speech with short gaps cannot hold a session open for
   ever. A session opened only by the answer window (`armed`) never takes speech this way.
4. The relay takes the session and looks at its `origin`. A `wake` or `follow` session is
   a request: a plain command is answered locally (see
   [The local fast path](#the-local-fast-path)); a plain question is answered by a small
   local model (see [The fast tier](#the-fast-tier)); anything else starts a Hermes run at
   once (`POST /v1/runs`, its own session `iris-voice-<ms>`), in parallel with runs still
   going (up to 4; more wait for a slot). Each run gets the recent conversation (exchanges from the last 15 minutes) as
   `conversation_history` and the list of other requests in flight. A `heard` or `armed`
   session may be the TV, so it never starts a request of its own: an `armed` one can
   answer a question of Iris's own that has been spoken (which tells Hermes the answer),
   either may run a media command locally, and anything else is dropped. The run start
   itself refuses a request with no wake phrase (`heard`, `armed`, or an origin the relay
   does not know), whoever asks, so no code path can send one to Hermes (see
   [Origin gating](#the-local-fast-path) and [The rules Harshit set](#the-rules-harshit-set)).
   The conversation is append-only: each finished exchange is added at the end, so Hermes
   gets the same start of it on every run and its prompt cache can match that start. When it
   passes 24 messages it is cut back in one go to the newest 12 (whole exchanges), rather
   than losing its oldest pair on every request.
5. Replies are spoken one at a time, never overlapping. A Hermes reply is spoken while
   Hermes is still writing it (streaming): the relay reads the run's `message.delta` text,
   cuts it into sentences (a very long sentence is cut at a comma or semicolon) and hands
   each one to the speaker as soon as it is complete. The next sentence is synthesised
   while the one before it plays, so the gap between sentences stays short. When the run
   ends, only the part not yet spoken is said, never a sentence twice. Some text waits for
   the end of the run instead: a start that could be `[IGNORE]` (so the token is never
   read out), and a closing "Yes or no?" (it goes out with the last piece, so the mic is
   armed only after the question has been spoken). At most three sentences of a Hermes
   reply are read out, then "The rest is in the voice notes room."; the room always gets
   the whole reply. Talking over her drops the rest of that reply, queued or still
   streaming in; a "Yes or no?" it ends with is still put. A reply that contains
   `[IGNORE]` anywhere is background audio: nothing more is spoken, posted or remembered
   (a sentence streamed before the token was seen has already been said). Hermes replies
   come in request order: a later reply waits for an earlier request only while that
   request is younger than 20 s, counted from when it started or last handed a sentence to
   the speaker; after that it is spoken without waiting. A local reply (see below) is
   spoken right away, ahead of Hermes replies that are held back, and is not cut at three
   sentences. Every handled session is also posted to the room: his words ("You:", with the
   recording) and Iris's reply. A dropped session, and a run whose reply contains
   `[IGNORE]`, post nothing.
6. The relay arms the mic only when it has put a yes/no question to him: it touches
   `.arm` once the question has been spoken (a reply ending "Yes or no?", a Hermes
   approval request, the next queued question) and again when the "was that a yes or a
   no" reminder is spoken, so he can answer without the wake word for `ARM_S` (an approval
   still needs "Iris, yes", see [Hybrid mode](#hybrid-mode)). The reminder is said at most
   once per question, and only for one whose prompt has been spoken. A prompt whose
   question was answered or lapsed while it waited is skipped and arms nothing. An
   ordinary reply, playback or a busy run never arms it, and neither does a test session.
7. A run that takes time gets two notices at most. Once it has been working for 3.5 s,
   and she has not started speaking its reply, the short "on it" clip plays, once per run.
   If the run has produced no text at all after 40 s, she says once "Hermes is slow right
   now; I'll post the answer when it comes." The run is still watched (a run that waits
   for his approval is not slow). Its reply is posted whenever it comes, and spoken only
   if she has said nothing of it yet and it arrives within 120 s of the request; a later
   one is only posted, and a "Yes or no?" at the end of it is not asked, since nobody
   would hear it. For every answered request the relay logs one line, `latency:
   first_text=... first_audio=... synth=... run=...`, and `latency: local first_audio=...`
   for a local command: seconds from the session reaching the relay to the first text, the
   first sound and the end of the run, and the time the first sentence took to synthesise
   (`-` for a stage that did not happen). The lines carry no transcript text.

## The local fast path

Not everything needs the brain. `iris_intents.match` (pure, no I/O) recognises a short list
of plain commands, and the relay answers them itself in well under a second, with no
Hermes run. It runs after the yes/no check, so "stop" or "cancel" still answers an open
question first, unless the whole utterance is a music command ("stop the song"): that runs
and the question stays open. Everything it does not recognise goes to Hermes as before (from a `wake`
or `follow` session; a `heard` or `armed` one is dropped instead, see Origin gating below).

Handled locally, as the whole utterance (a leading "Iris", "Friday", "okay", "can you",
"please" and a trailing "please", "for me" or "Iris" are ignored; a trailing "Friday" is
not, because it is an everyday word):

- the time ("what time is it") and the date ("what day is it");
- the music player: pause, resume, next, previous, what is playing, volume up and down,
  "volume 40", mute and unmute. When Spotify Soloist is the active Spotify Connect device
  (`soloist ctl status` prints `active device: yes`; the binary is `~/.local/bin/soloist`,
  or `SOLOIST_BIN`), the relay drives it with `soloist ctl` (pause, play, next, prev,
  volume, now). Otherwise it falls back to `playerctl`: the first player whose name
  starts with `spotify`, else playerctl's default. `playerctl` must be installed on the
  box for that path; if it is not, Iris says so. "Louder" and "quieter" move the volume
  by 10 points and post the computed target ("Volume set to 60."), clamped to 0-100.
  Soloist's current volume is read from `soloist ctl now`; on the playerctl path the
  target is computed from the volume before the step, because a player can update MPRIS
  after the command returns. Mute sets the volume to 0 and unmute restores the volume
  from before the mute (50 if none);
- "play music", "play some songs from Spotify" and "play": played locally only when a
  track is loaded, on Soloist (`soloist ctl now` shows one) or on a `spotify*` player.
  With no player, another player (a browser tab, say) or nothing loaded, the request goes
  to Hermes, whose Spotify tools choose something to play. "Resume" is a transport
  command and may use playerctl's default player when it has a track loaded;
- "play <name>" ("play Bohemian Rhapsody", "play Yellow by Coldplay on Spotify", "play the
  song Love Story"): when Soloist is the active device, the relay looks the name up as a
  track with `iris_spotify_search.py`, run with Hermes's Python so Hermes's `spotify` plugin
  does the search with its own login, and starts the first match with `soloist ctl play
  <uri>`, in about a second and a half instead of the two model calls a Hermes run needs.
  The reply ("Playing Love Story by Taylor Swift.") is posted, not spoken. A name that
  begins with a player word or a choice ("play some music by Queen", "play something",
  "play it again", "play my ...") or that asks for a playlist, album, artist, podcast or
  radio goes to Hermes, and so does a request when Soloist is not active, nothing matched,
  the search failed or Hermes's Python cannot be found (`track search ...` in the journal,
  never with the name);
- timers and reminders: "set a timer for 10 minutes", "a 20 second timer", "timer for an
  hour", "remind me in 15 minutes to check the oven", "remind me to call mom in half an
  hour" (digits or number words up to sixty, then ninety; seconds, minutes or hours; at most
  a day, longer ones are Hermes's). "Cancel the timer" cancels the one set last, "how long
  is left" reads the one due next. Setting one is confirmed aloud ("Timer set for 10
  minutes."); when it is due she says "Your 10 minute timer is done." or "Reminder: check
  the oven." right away, ahead of held-back replies, and posts it. Timers live in the
  relay's memory: a relay restart drops them;
- "thanks" and "goodbye" get a short spoken reply, and "stop", "never mind", "cancel", "shut
  up" and "be quiet" cut off what Iris is saying (the same flag as a barge-in) and say nothing.

Matching is anchored and conservative: a request that names a playlist, album or artist, or
that does anything extra ("pause the music and check the alerts", "why is the music so
loud") is left to Hermes. A local reply is posted to the room like a Hermes reply and
added to the history later runs receive. Music and volume commands (the `QUIET` handlers in
the relay: play, pause, resume, next, previous, volume, mute, unmute) are not spoken: the
music changing says it worked, and only a failure is said aloud. Every other local reply is
spoken at once (it does not wait behind a slow Hermes run, but never overlaps another
reply). Hermes is told the same for music it handles itself (a playlist, or a named track the
local path declined): when the action worked it replies exactly "Done.", which is posted
and never spoken. The journal
shows `local <intent> (<ms> ms)`, and `latency: local first_audio=...` once she starts
speaking a spoken reply. "Stop", "pause" and "resume" accept a plural player word ("stop the
songs") and "sto" for "stop", which the speech model writes when the p runs into "the". A
test session (`"test": true`) only logs what would have run and never touches the player.

Two rules keep ordinary talk and background audio away from the player:

- **Player word.** The bare words "continue", "next", "skip" and "go back" never match
  alone. They count only with a player word: "continue the music", "next song", "skip this
  track", "go back a song". A bare "play" is a command only in a session whose origin is
  `wake` (a wake phrase was in it); in a `follow` session it goes to Hermes, in a `heard`
  or `armed` one it is dropped. Bare "pause" and "stop the music" match in a `wake` or
  `follow` session.
- **Origin gating.** The listener tags each session with its `origin` (see the spool
  table; a missing or unknown `origin` counts as `heard`, the most restricted, except in a
  hand-written test file). A `wake` or `follow` session carries a wake phrase or came right after one,
  so every local intent is open to it. A `heard` or `armed` session has no wake phrase and
  may be a TV, so locally it runs only the music and volume intents (pause, resume, next,
  previous, what is playing, volume up and down, "volume 40", mute and unmute), and only
  when the text also holds a player or volume word (music, song, songs, track, spotify,
  player, playback, volume, louder, quieter, softer). "Stop the song" and "volume down"
  run; a bare "pause", "next" or "mute", "what is playing", the time, the date, thanks and
  goodbye do not, and neither does a handler that declines (resume with nothing loaded).
  The session is then dropped: nothing is posted, spoken or remembered, and its json and
  recording are deleted. It never goes to Hermes: the relay's run start refuses a request
  with no wake phrase, also for one that was waiting for a free slot, and logs one line
  without the transcript.

Iris must not trigger herself, so no local reply or clip phrase may match an intent
(the volume reply is "Volume set to 40.", never "Volume at 40."; going back says "Going
back."). `test_intents.py` runs every local reply and the phrases in
`services/iris-voice-relay/phrases/` through the matcher and fails if one matches.

To add an intent, add one row to `INTENTS` in `iris_intents.py` (name, patterns, handler)
and a `do_<handler>` method on `Local` in the relay; the method returns the reply,
`None` for silence, or `DECLINE` to hand the request to Hermes. Add the handler to `QUIET`
when its effect is audible and its reply should only be posted. Add phrases that must match
and near misses that must not to `services/iris-voice-relay/tests/test_intents.py`.

## The fast tier

Between the local commands and Hermes sits a small model: `qwen3.8-27b` on the AI box,
reached through the model queue on ubuntu-dev (`IRIS_FAST_URL`, default
`http://100.88.214.113:8099/v1/chat/completions`, the OpenAI chat completions shape,
streamed). Every fresh request the local commands do not take goes to it first (`FastTier`
in the relay): it gets a short prompt (who she is, the time now, how to answer, the
weather report when the request mentions the weather), the same recent conversation
Hermes gets, and the request. It answers what general knowledge answers well (facts,
definitions, conversions, arithmetic, dates, small talk, jokes, the weather) in one or two
sentences, and replies with exactly `ESCALATE` for everything else: his devices, files,
mail, calendar, rooms, alerts, music, notes, reminders, memory of earlier talks, the web,
news, prices, any action, or anything unclear. An escalated request starts the Hermes run
as before, about half a second later than it would have; nothing of it is spoken or posted.

The first token decides: the reply is held until it can no longer be the word ESCALATE,
then it is spoken sentence by sentence through the same path as a Hermes reply (posted,
remembered in the history, the same three-sentence cap, the `latency:` line). Measured on
the box on 2026-10-17: first token in 0.4 to 0.6 s, a one-sentence answer complete in
under a second, against 1.4 s per model call for Hermes's 24k-token prompt. If the model
does not answer (no connection, an HTTP error, no first token within 3 s, nothing said),
the request goes to Hermes and the tier stays off for 60 s (`fast: off for 60 s: ...` in the
journal); a reply that breaks off after she started speaking ends with what came. A test
session never uses it, and `IRIS_FAST=0` turns it off.

The weather comes from Open-Meteo (no key) for `IRIS_WEATHER_LATLON` ("latitude,longitude"
of his place, named by `IRIS_PLACE`): the temperature and sky now, today's and tomorrow's
high, low and rain chance, fetched (3 s) only when the request holds a weather word.
Without the variable, or when the fetch fails, the prompt says there is no report and a
weather question is escalated, so Hermes answers it from the web as before.

The relay talks to the queue with `http.client` and its own headers: urllib adds
`Connection: close`, which the queue forwards to LM Studio, and that made every second
request fail with 400 (measured 2026-10-17).

## The spool directory

`SPOOL_DIR` (production: `~/.local/share/iris/voice-spool`) is the protocol between the
two programs.

| File | Written by | Meaning |
|---|---|---|
| `<ms>.wav` | listener | The session's audio. Written first. |
| `<ms>.json` | listener | `{"text": ..., "audio": "<ms>.wav", "origin": "wake"}`. `origin` says how the session came to be, see the list below. Written via `.<ms>.json.tmp` and a rename, so the relay never sees a half-written session; the name is bumped by a millisecond if a session of the same millisecond exists. A person testing the relay may add `"test": true`: that run is silent, uses its own session and is never posted, and such a file may leave `origin` out (that counts as `wake`). |
| `.arm` | relay | "A yes/no question was just put to him: take the next utterance without the wake word." The listener deletes it and opens the answer window (`ARM_S`); if his own wake or follow window is open it only lengthens that window. Polled twice a second. |
| `.speaking` | relay | Exists while Iris talks. The listener then watches for barge-in. |
| `.barge` | listener | Her name (Iris), a "Friday" wake at the start of the utterance or a stop word was heard while `.speaking` existed. The relay stops talking and deletes it. |

The `origin` values:

- `wake`: any utterance in the session held a wake phrase ("Iris", or "Friday" at the start of an utterance).
- `follow`: speech inside the `FOLLOW_S` window after a wake opened it.
- `armed`: opened only because the relay's `.arm` window (`ARM_S`) was open. A follow-up
  after an `armed` session stays `armed`.
- `heard`: one lone utterance with no wake phrase, outside any wake or follow window, of
  at most `HEARD_MAX_WORDS` words and `HEARD_MAX_S` seconds with a media word. Spooled at
  once as its own session; it never joins another.

The relay trusts `armed` and `heard` less than `wake` and `follow`, since they can be
background audio such as a TV or song lyrics: see Origin gating above. A missing (or
null) `origin` and an unknown value both count as `heard`; the one exception is a file with
`"test": true`, where a missing `origin` counts as `wake` so that hand-written test files
keep working.

The relay moves each session (`.wav` and `.json`) to `voice-notes/` as it takes it, and
deletes both again for a session it drops (see [What is kept, and where](#what-is-kept-and-where)).
It clears stale `.speaking` and `.barge` files at start (a power cut can leave them).

## Configuration

### iris-listen

Arguments: `<kws-dir> <keywords.txt> <parakeet-dir>`, stdin is the PCM stream. All
settings are environment variables; the production values are in
`deploy/voice/iris-listen.service`. "Set" means present with any value.

| Variable | Default | Meaning |
|---|---|---|
| `WAKE_TEXT` | unset | Wake on the transcript. An utterance without a wake phrase is dropped, unless it is a follow-up (inside an open window, or the next phrase of a wake or follow session still open) or a lone short media command (`heard`). Implies `LISTEN_ALL`. Unset, nothing is spooled (debug): with `LISTEN_ALL` it logs transcripts as `SPEECH`, without it only `KWS` hits. |
| `LISTEN_ALL` | unset | Debug: also transcribe any loud sound, no wake word needed. |
| `LEVELS` | unset | Print a per-second sound level line when above the noise floor. |
| `LISTEN_DEBUG` | unset | Print partial barge-in transcripts and spotter timestamps. |
| `WAKE_DEBUG` | unset | Debug only: also print the transcript of utterances without a wake phrase, which puts whatever the TV said into the journal. Leave it unset. |
| `EMPTY_DIR` | unset | Debug only: keep utterances that transcribed to nothing here (audio of whatever the mic heard). Leave it unset. |
| `SAVE_DIR` | unset | Keep audio and transcript of every utterance that woke Iris and of the follow-ups in his own wake or follow conversation (the command after a bare wake, the rest of a long request; see "What is kept"). Speech heard only in the answer window, a lone `heard` command and everything dropped are never saved. |
| `SPOOL_DIR` | unset | The spool directory. Without it no sessions are written. |
| `ACK_WAV` | unset | A clip, or a directory of clips, played after a bare wake phrase. Needs `ACK_SINK`. |
| `ACK_SINK` | unset | PipeWire sink for the acknowledgement clip. |
| `ACK_DEAF_S` | `0.4` | Seconds the mic ignores sound after the clip ends, so the clip is not taken as a command. |
| `ARM_S` | `15.0` | Answer window, in seconds, after `.arm` is touched, in which speech needs no wake word. A short media command in it is still spooled alone as `heard`. If his own wake or follow window is already open, `.arm` only lengthens it (to this many seconds from the touch, if later) and it stays a follow window, so his speech keeps the origin `follow`. |
| `DISPATCH_S` | `1.0` (the unit sets `0.6`) | Seconds after the end of a session's last utterance at which it is written to the spool, never while he is still talking. With `END_SILENCE_S` this is the silence a request costs before anything happens, so the unit keeps it short. Until then, speech without a wake phrase joins a wake or follow session even after its window has ended (see `SESSION_MAX_S`). |
| `FOLLOW_S` | `8.0` | Seconds after a wake phrase (bare or with a command) in which speech needs no wake word; speech there after a dispatch starts a new session. Only a wake phrase or `.arm` opens or extends the window; a follow-up does not, so background speech cannot keep it open. Nothing is a follow-up before the first wake or arm. |
| `SESSION_MAX_S` | `30.0` | Most seconds of audio a wake or follow session may hold and still take more speech without a wake phrase after its window has ended, so the end of a long request is not cut off while the session waits for `DISPATCH_S`. A session that holds this much stops joining (further speech is routed as if no session were open) and is written out as usual; a session opened only by the answer window never joins this way. `0` turns it off. |
| `HEARD_MAX_WORDS` | `6` | Most words in a lone media command that needs no wake word (origin `heard`). |
| `HEARD_MAX_S` | `4.0` | Longest audio, in seconds, of such a media command. |
| `VAD_MODEL` | unset | Path to `silero_vad.onnx`. When set, the VAD decides whether he is still speaking; otherwise a level 8 dB above the noise floor does. The listener exits at start if the file cannot be loaded. |
| `END_SILENCE_S` | `0.6` with `VAD_MODEL`, else `0.8` | Seconds without speech that end an utterance. |
| `MAX_UTTERANCE_S` | `20.0` | Longest single utterance. |
| `KWS_THRESHOLD` | `0.25` | Keyword spotter threshold (sherpa-onnx default) for a keywords line without its own `#threshold`. The shipped file sets one on every line. |
| `KWS_SCORE` | `1.0` | Keyword spotter boosting score (sherpa-onnx default) for a keywords line without its own `:score`. The shipped file sets one on every line. |
| `KWS_STEM` | `epoch-13-avg-2-chunk-8-left-64` | The spotter model files are `encoder-<stem>.onnx`, `decoder-<stem>.onnx` and `joiner-<stem>.onnx` in `<kws-dir>`. The old gigaspeech model is `epoch-12-avg-2-chunk-16-left-64`. |
| `KWS_MODE` | `off` (the unit sets `shadow`) | What the spotter does with a weak wake: `off` nothing, `shadow` log it, `enforce` a weak wake needs a keyword hit. See [Wake detection](#wake-detection). Any other value stops the listener at start. |
| `HOTWORDS_FILE` | unset | Hotwords file for Parakeet, one phrase per line (the shipped one holds `Iris`). Needs `BPE_VOCAB` too. |
| `BPE_VOCAB` | unset | `bpe.vocab` of the Parakeet model. With both files present Parakeet decodes with `modified_beam_search`, `max_active_paths` 1 and `HOTWORDS_SCORE`; otherwise it decodes greedy. |
| `HOTWORDS_SCORE` | `2.5` | Boost for the hotwords. Must be above 0. |

The unit also sets two shell variables that are not read by the program: `SRC` (the
PipeWire source `pw-record` captures) and `M` (the model directory, `~/Developer/feasibility/models`
today). Override either with `systemctl --user edit iris-listen`.

Event lines (journal). `READY`, `HOTWORDS`, `LISTENING` and `EOF` have no timestamp; all
others start with `t=<seconds>`, which is audio time (seconds of PCM read), so a `KWS` line
lines up with the `SHADOW` and `WAKE` lines:

| Line | Meaning |
|---|---|
| `READY` | Models loaded, with the spotter threshold, score and model stem, and `KWS_MODE`. |
| `HOTWORDS` | Once at start: `HOTWORDS on ...` (the files, score and `max_active_paths`) or `HOTWORDS off (<reason>), greedy decoding`. |
| `LISTENING` | A capture ended; waiting for the next. |
| `KWS` | The spotter fired: `KWS keyword=<label>`, at the audio time of the chunk that completed the hit (for the last word of a capture, up to 0.8 s after its end). Starts no capture. |
| `WAKE` | A wake phrase, with `command=...`, or `(waiting for command)` for a bare wake. |
| `SHADOW` | `KWS_MODE=shadow`: `SHADOW name wake kws=yes\|no` or `SHADOW weak wake kws=yes\|no`, one per wake, before its `WAKE` line. No transcript. |
| `ENFORCE` | `KWS_MODE=enforce`: `ENFORCE weak wake dropped kws=no`, a weak wake with no keyword hit that was not taken as a wake. |
| `COMMAND` | A follow-up: speech without a wake phrase that joined or opened a session (inside the follow or answer window, or the next phrase of a wake or follow session still open). |
| `SESSION` | A session written to the spool, with its transcript (`text=...`), ending ` origin=wake`, ` origin=follow` or ` origin=armed`; or `SESSION empty (wake only)`. |
| `VAD` | Once at start, when `VAD_MODEL` loaded. |
| `ARMED` | The relay touched `.arm` (it just asked a yes/no question). `ARMED (answer without wake word)`: the answer window is open and the next utterance needs no wake word. `ARMED (follow window kept ...)`: his own wake or follow window was open and only got longer. |
| `BARGE-IN` | Her name (Iris), a "Friday" wake at the start of the utterance or a stop word heard while Iris was speaking. |
| `ignored` | Speech without a wake phrase that is neither a follow-up nor a media command, dropped (`WAKE_DEBUG` adds the text); or, with `VAD_MODEL`, `ignored (no speech)`: a capture the VAD never heard speech in, dropped without a Parakeet decode. |
| `HEARD` | A lone media command with no wake phrase, spooled at once as its own session (`audio_s`, `text=...`, ` origin=heard`). |
| `SPEECH` | An utterance and its text when `WAKE_TEXT` is unset (a `LISTEN_ALL` loud capture). |
| `sound` | The per-second level line (`LEVELS`). |
| `dbg` | Partial barge-in transcripts and the spotter's token timestamps (`LISTEN_DEBUG`). |
| `EOF` | stdin closed. |

### iris-voice-relay

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_DATA_DIR` | `~/.local/share/iris` | State directory: `voice-spool/`, `voice-notes/`, `working/`, `voice-notes-room`. Overriding it also means changing `SPOOL_DIR`, `SAVE_DIR`, `ACK_WAV`, `HOTWORDS_FILE`, `BPE_VOCAB` and the keywords path in `iris-listen.service` to match, or listener and relay no longer share a spool. |
| `HERMES_API` | `http://127.0.0.1:8642` | Hermes API server base URL. |
| `HERMES_ENV_FILE` | `~/.hermes/.env` | File holding `API_SERVER_KEY`. |
| `HERMES_BIN` | `~/.local/bin/hermes` | The `hermes` CLI, used for `hermes send` to the room. |
| `IRIS_TTS_BIN` | `~/.local/bin/iris-tts` if it exists, else `~/Developer/feasibility/target/release/iris-spike-tts` (same command line) | Kokoro text-to-speech binary. The relay spawns it, once per piece of speech, only when the resident server on `IRIS_TTS_SOCKET` cannot be used. |
| `IRIS_TTS_SOCKET` | `$XDG_RUNTIME_DIR/iris-tts.sock` (`/run/user/<uid>/iris-tts.sock` when that is unset) | Unix socket of the resident `iris-tts` server (see [iris-tts](#iris-tts)). The relay asks it first for every piece of speech. If the socket file is missing, the server fails, refuses the request or does not answer in time, the relay spawns `IRIS_TTS_BIN` for that piece instead. |
| `IRIS_TTS_MODEL` | `~/Developer/feasibility/models/kokoro-multi-lang-v1_0` | Kokoro model directory handed to the spawned `IRIS_TTS_BIN`. The resident server takes its own from `iris-tts.service`. |
| `IRIS_SINK` | the EMEET analog stereo sink | PipeWire sink replies are played on. |
| `SOLOIST_BIN` | `~/.local/bin/soloist` | The `soloist` binary the local fast path drives with `soloist ctl`. |
| `HERMES_HOME` | `~/.hermes` | Hermes's home: its `installs/*/facts.json` names the Python environment Hermes runs its plugins in, and the track search helper imports the `spotify` plugin from `plugins/` under it. |
| `HERMES_PYTHON` | the newest environment named in `HERMES_HOME/installs/*/facts.json` | The Python that runs the track search for "play <name>". Read on every request, because a Hermes update writes a new environment. With none that can run, "play <name>" goes to Hermes. |
| `IRIS_SPOTIFY_SEARCH` | `iris_spotify_search.py` next to the relay | The track search helper (one JSON line out: the track's `uri`, `name` and `artist`, or `{}`), given 8 s. |
| `IRIS_FAST` | unset | `0` turns [the fast tier](#the-fast-tier) off: every request the local commands do not take goes straight to Hermes. |
| `IRIS_FAST_URL` | `http://100.88.214.113:8099/v1/chat/completions` | The fast tier's model endpoint (OpenAI chat completions, streamed): the AI box through the model queue. |
| `IRIS_FAST_MODEL` | `qwen3.8-27b` | The fast tier's model. |
| `IRIS_WEATHER_LATLON` | unset | "latitude,longitude" of his place for the fast tier's weather report (Open-Meteo, no key). Unset, a weather question goes to Hermes. |
| `IRIS_PLACE` | `his place` | The name of that place in the report. |
| `SOLOIST_DEVICE_ID_FILE` | `~/.local/share/soloist/.device_id` | File holding the Spotify Connect device id of the desk speaker. The relay reads it on every request, so an id that appears later is picked up, and puts it into the Hermes instructions; if the file is missing or holds anything but one plain token, the instructions name the device "Iris" instead. The id is never logged. |

The API key and the room id are read on first use (at start, in `main`), never at import,
and the key is never printed. Fixed in the code: at most 4 parallel runs, 24 messages of
history per run, cut back to the newest 12 once it passes 24 (exchanges older than 15
minutes are not sent), at most three sentences of a Hermes reply read out, the "on it"
clip at 3.5 s of work, the "Hermes is slow" line after 40 s without text, a reply
spoken only within 120 s of the request, a wait of 30 s for the `iris-tts` socket before
the fallback is spawned, a yes/no question lapses
as "no" 120 s after it was last spoken (a reminder says it again, which renews the time;
a question whose prompt was never spoken lapses 120 s plus one 20 s hold after it was
asked, and its queued prompt is then skipped), a later reply holds back for an earlier
request only while that request is younger than 20 s (counted from its start, or from the
last sentence it handed to the speaker), an `armed` session answers a
question of Iris's own only if it has at most 6 words and arrives within 20 s of the
question being spoken, and never answers a Hermes approval.

The background threads survive failures: a failed Matrix post, text-to-speech or player
start is logged and the next one proceeds; a run watcher that errors still frees its slot
(Iris says she lost track of the run) and starts any waiting request; a spool file that
cannot be read is moved to `voice-notes/` as `<name>.json.bad` and reported once.

### iris-tts

The program reads no environment variables. `iris-tts --help` prints both command lines:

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

## The rules Harshit set

- Ask "Yes or no?" only for critical actions: deleting or overwriting data, anything
  hard to undo, restarting or stopping services or hosts, infrastructure, network, DNS,
  firewall or security changes, pushing, merging or deploying code, messages to other
  people, spending money. Routine things (music, volume, timers, lookups, checks,
  notes) just happen. The wording lives in `INSTRUCTIONS` in the relay.
- A natural yes or no counts, full sentences too ("Yes, you may reset the gateway"). Any
  negation wins over a yes: "Yes, but don't restart it" is a no, except that a music
  command ("stop the song") is a command, not a no. While a question is open only a clear
  yes or no answers it, and only once its prompt has been spoken; anything else from a
  `wake` or `follow` session is handled as new input and, if the question has been spoken,
  she reminds him once (the reminder arms the mic again). An `armed` session answers only
  a question of Iris's own, and only when it is a short yes or no (at most 6 words,
  within 20 s of the question being spoken); a Hermes approval needs a `wake` or `follow`
  yes or no ("Iris, yes"; she says "To approve, say my name, then yes." when she asks). Any other
  `armed` speech is dropped, or runs if it is a media command, and a `heard` session never
  answers. Questions queue first in, first out and only the oldest is open: a second one
  never replaces it, it is asked ("Also, ...") once the first is answered or has lapsed.
  A question lapses as no 2 minutes after it was last spoken (a reminder renews that); one
  whose prompt has not been spoken yet lapses 2 minutes plus the 20 s reply hold after it
  was asked, and its prompt is then skipped and arms nothing. Each question runs on its
  own clock, and the serve loop checks them on every pass, so an approval is denied in
  silence too. A "no" takes effect at once. A "yes" is held for `YES_GRACE_S` (2 s) before the approval is posted, because
  a long sentence can reach the relay in two sessions ("Yes." then "But don't restart
  it."): a no-marker in a session that arrives inside that window turns the yes into a
  deny, and a "yes" nobody contradicts goes through once, when the serve loop next ticks
  after the window. Nothing waits or holds a lock during the window. Run
  `python3 -I services/iris-voice-relay/tests/test_yes_no.py` to check the classifier, and
  `python3 -I services/iris-voice-relay/tests/test_threads.py` to check that the background threads
  survive failures, `python3 -I services/iris-voice-relay/tests/test_intents.py` for the local fast
  path, `python3 -I services/iris-voice-relay/tests/test_basic_mode.py` for the hybrid-mode rules
  (origins, arming, the question queue, history, what reaches the room), and
  `python3 -I services/iris-voice-relay/tests/test_fast.py` for the fast tier (answers, escalation,
  failures and the breaker, the weather report, the off switch; the model and Hermes are
  stubbed),
  `python3 -I services/iris-voice-relay/tests/test_streaming.py` for speaking a reply as it streams
  in (sentence order, the sentence limit, `[IGNORE]`, the `iris-tts` socket and its
  fallback, synthesising ahead, barge-in, the history cut, the slow-run notices and the
  `latency:` lines). `test_streaming.py` stubs Hermes, the synthesiser and the player.
- He can talk while she works or speaks. Saying her name (Iris), starting with "Friday"
  ("Friday, stop") or saying a stop word
  (stop, wait, quiet, enough, cancel, pause) over a reply stops it (barge-in): while
  `.speaking` exists the listener transcribes the first seconds of speech (at 1.2 s and
  again at 2.4 s) and touches `.barge` when the partial transcript holds one of those
  words. The relay then drops the rest of that reply, the sentences already queued and
  those still streaming in. Other speech, such as a TV, does not interrupt her. The
  utterance itself is then routed like any other, so it still needs a wake phrase or an
  open window to become a request.
- The mic stays open, but only a wake phrase (or the window right after one) lets speech
  reach Hermes; a `heard` or `armed` session never does. Background audio can still get
  through right after a wake, so the Hermes instructions say that when the text is not a
  clear request to her the reply is exactly `[IGNORE]`. The relay treats a reply that
  contains the token anywhere that way, because a weaker model was seen putting a reason
  in front of it: nothing more is spoken, nothing is posted to the room, the exchange is
  not added to the history, and the recording is deleted (its json stays, see What is
  kept).
- Calls: he mutes the EMEET with its button; the mic then hears silence.
- Never restart the Hermes gateway from a voice run (it kills the run). Ask Argus over A2A.

## Hermes configuration

The relay talks to Hermes, so Hermes needs:

- the API server on `127.0.0.1:8642` (`HERMES_API`), with `API_SERVER_KEY` in
  `~/.hermes/.env`;
- the `a2a` toolset in `platform_toolsets.api_server`, so a voice run can reach Argus over
  A2A (`docs/fleet-reshape.md` records the need; `[hermes-api-server, a2a]` is what was
  set by hand on the box). Nothing in this repo sets or checks it, and `install.sh`
  leaves the Hermes config alone. The Spotify toolset is enabled the same way, see
  [Music](#music);
- the voice notes room id in both `MATRIX_ALLOWED_ROOMS` and
  `MATRIX_FREE_RESPONSE_ROOMS` in `~/.hermes/.env` (comma separated), then restart
  `hermes-gateway`.

## Install

On the box, from a checkout of this repo (needs a Rust toolchain on the box):

1. `deploy/voice/install.sh` (`--dry-run` first to see the commands). It builds
   `iris-listen` and `iris-tts`, installs them and the relay to `~/.local/bin/`, the
   keywords, hotwords and BPE vocabulary files to `~/.local/share/iris/`, the units (including `iris-tts.service`) to
   `~/.config/systemd/user/` and this document to
   `~/.hermes/docs/voice-loop.md` (Iris's runbook, written to a temporary file and moved
   into place, so a reader never sees half of it), runs `sync` (a power cut once
   truncated a freshly copied file) and `systemctl --user daemon-reload`. The
   data directory and `voice-samples/` are created private (mode 0700), because they hold
   recordings. It never enables a unit, and starts or restarts nothing unless you pass
   `--restart`.
2. The speech models: `~/Developer/feasibility/models` holds Parakeet
   (`sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`) and Kokoro (`kokoro-multi-lang-v1_0`),
   which came from the A4-S2 feasibility download, and the keyword spotter
   `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`, which is a separate download from the
   official sherpa-onnx release (commands and sha256 under
   [The keyword spotter](#the-keyword-spotter); `install.sh` warns when the directory is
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
   clips (`ack/`, played after a bare wake) and the "on it" clips (`working/`, played
   when a run is still working after 3.5 s). It replaces the old clips only if every clip
   rendered. Needs `ffmpeg`.
4. `deploy/voice/create-voice-notes-room.py` is a dry run; add `--apply` to create the
   encrypted private room as @iris, invite the first `MATRIX_ALLOWED_USERS` entry (or
   `--invite`), and save the room id to `~/.local/share/iris/voice-notes-room`. Then add
   the id to Hermes as described above.
5. `systemctl --user enable --now iris-tts iris-listen iris-voice-relay` starts the three
   services (once). `install.sh` installs `iris-tts.service` but never enables it, so this
   is the step that does. To upgrade later, run `deploy/voice/install.sh --restart`, which
   restarts the three services once. The Soloist units are enabled separately, see
   [Music](#music). Never restart `iris-listen` twice in a row: the EMEET firmware hangs on
   rapid stream open/close.
6. Check: `systemctl --user status iris-tts iris-listen iris-voice-relay`, and
   `deploy/voice/smoke-test.sh <tts-bin> <kokoro-model-dir>` after every listener change.
   It covers the wiring in `main.rs` that the unit tests in `lib.rs` cannot reach.

## Music

Iris plays music on a headless Spotify Connect speaker called **Iris**: Spotify Soloist,
Spotify's official headless Connect client, playing to the default sink, the EMEET,
whose echo cancellation keeps the music out of the mic. It runs as the user service
`soloist.service` (`deploy/voice/soloist/soloist.service`). Hermes picks and plays music through
its official `spotify` plugin (the Spotify Web API; playback needs Premium), and the
relay's local fast path pauses, skips, changes volume and starts a track by name through
`soloist ctl`, the command line of the running Soloist daemon (the name is looked up by
`iris_spotify_search.py`, which uses the same plugin and login, see
[The local fast path](#the-local-fast-path)). Soloist has no MPRIS, so `playerctl` cannot
see it; the relay checks `soloist ctl status` for `active device: yes` on each music
command and falls back to the `playerctl` path otherwise (see
[The local fast path](#the-local-fast-path)). The desktop Spotify app is not used for this: the box logs in
automatically, so the GNOME login keyring stays locked and the app waits on its password
prompt.

spotifyd 0.4.2 was dropped: Spotify blocks the audio keys that librespot-based clients
need, so playback fails with "Audio key response timeout" (librespot issue #1649).

Once per machine:

1. Install the binary. `soloist-update` (installed by `deploy/voice/install.sh`) does
   this, or by hand:
   `curl --fail --location -o soloist.tar.gz https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz`,
   `tar -xzf soloist.tar.gz`, `install -m 755 soloist ~/.local/bin/soloist`. A Soloist
   build expires 90 days after its build date and then exits with code 10, so keep it
   current: `soloist-update.timer` re-runs the update weekly, and `soloist.service`
   does not restart on exit 10.
2. `deploy/voice/install.sh` installs the units and helpers; it never enables them.
3. Store the API key from the "Soloist API Key" page of the Spotify for Developers
   dashboard in `~/.config/soloist/soloist.env` as `SOLOIST_API_KEY=...`, mode 0600.
   The `soloist-set-key` helper writes it without showing the key, or create the file
   by hand. The unit does not start without that file.
4. `systemctl --user enable --now soloist soloist-update.timer`.
5. Pair once: in a Spotify app on the same network, pick the device **Iris**.
6. `hermes plugins install spotify --enable`, then `hermes tools enable spotify
   --platform api_server` (and `matrix`, `cli`).
7. Create a Spotify developer app (Web API, redirect URI
   `http://127.0.0.1:43827/spotify/callback`) and run
   `hermes spotify login --client-id <id>`; approve in the browser on the box.
   `hermes spotify status` shows the login.

Check the daemon with `soloist ctl status` (running, logged in, active device) and
`soloist ctl now` (the track, its state and the volume). The relay uses these `soloist ctl`
commands: `status`, `now`, `play`, `play <uri>`, `pause`, `next`, `prev` and `volume <0-100>`.
Soloist restores its login once, at start, and stays running logged out when that fails,
so `soloist.service` first waits (up to 120 s) for Spotify's name to resolve: without
that wait, a reboot left it logged out and Hermes got "no active playback device". If
`soloist ctl status` shows `logged in: no`, `systemctl --user restart soloist`.

The relay tells Hermes (`INSTRUCTIONS` in the relay) that a TV may be on, that "Friday" is
another name for her (and that she never starts a reply with the word, so her own voice
cannot wake her), and to play on the Spotify Connect device of the desk speaker unless
he names another device or something is already playing elsewhere. That device is given by its id from `SOLOIST_DEVICE_ID_FILE`
(default `~/.local/share/soloist/.device_id`; the relay only reads the file), or by the
name Iris when the file is missing or unreadable as one plain token. For a named song the
local path declined (or a playlist, album or artist), the instructions give Hermes the
exact `tool_call` path, so it does not search for tools or describe them: one call to `spotify_search` (the query, `types` of `track`, `limit` 1),
then one to `spotify_playback` with `action` `play`, the first track's URI and the
`device_id`. Music therefore takes two model calls. With no id file the instructions tell
it to look the id of the device named Iris up with `spotify_devices` first. It never just
resumes.

## What is kept, and where

Under `~/.local/share/iris/`:

| Path | Content | Kept because |
|---|---|---|
| `voice-samples/` | `<ms>-wake.wav` / `<ms>-command.wav` and `index.jsonl` (`file`, `kind`, `text`) for each utterance that woke Iris and each follow-up in his own wake or follow conversation (`command`). Speech heard only in the answer window and a lone `heard` command are not saved. | Harshit asked to keep them, to train a wake-word model on his voice later. |
| `voice-notes/` | every session the relay handled: `<ms>.wav` and `<ms>.json` (with the transcript) | The recording posted to the room. No retention timer yet: nothing prunes it. A session the relay drops is deleted (both files), and the recording of an `[IGNORE]` run is deleted but its json stays. An unreadable spool file is kept as `<name>.json.bad`. |
| `voice-spool/` | sessions waiting for the relay, and the control files | Transient. |
| `ack/`, `working/` | the generated clips | Regenerate with `make-clips.sh`; the texts are in `services/iris-voice-relay/phrases/`. |
| `wake-sessions/` | guided recording sessions from `record-wake-session.py`: `session.wav`, `clips/`, `labels.csv` | Wake-word training and a held-out test on his voice. Mode 0700; never copied into a repo or the vault. |
| `voice-notes-room` | the room id | Read by the relay. |

Privacy: speech is transcribed on the box. On the box, audio is kept in four places
only:

- `voice-spool/`, briefly: a session waits there for the relay. A lone `heard` command and
  speech in the answer window (an `armed` session) are spooled too, before the relay
  decides what to do with them.
- `voice-notes/`, for every session the relay handled, until someone deletes it (there is
  no retention timer yet). A session it drops, and the recording of an `[IGNORE]` run, are
  deleted.
- `voice-samples/`, for training: utterances that woke Iris and follow-ups in his own wake
  or follow conversation (`SAVE_DIR`). Speech heard only in the answer window is never
  saved there.
- `wake-sessions/`, for training: the guided sessions he records on purpose with
  `record-wake-session.py`.

Everything else (speech without a wake phrase that is neither a follow-up nor a media
command) is transcribed in memory and dropped, except for the `EMPTY_DIR` debug switch,
which stays unset. Transcripts also reach the user journal: the listener's `SESSION` lines
(and `HEARD` lines for a lone media command) carry the text, and `WAKE_DEBUG`, also unset,
would add the text of everything dropped. The relay's own log carries lengths and
intent names and timings (the `latency:` lines), not what he said, and `iris-tts` logs
only the length of the text it speaks. A handled session's text is sent to Hermes (which keeps its
own session history, not covered here) and its audio and transcript go to the encrypted room.

## Troubleshooting

- Status: `systemctl --user status iris-tts iris-listen iris-voice-relay`. Logs:
  `journalctl --user -u iris-tts -u iris-listen -u iris-voice-relay`.
- Speech starts late: read the relay's `latency:` lines (see step 7 of
  [Data flow](#data-flow)) to see whether the time went to Hermes (`first_text`) or to
  the synthesiser (`synth`). A `synth` of several seconds, or `tts socket failed` and
  `tts socket refused` lines, mean the resident server was not used and the relay spawned
  `IRIS_TTS_BIN`, which loads the model every time. When the socket file is simply missing
  the relay falls back without a log line. Check `systemctl --user status iris-tts`: the
  server is not enabled by `install.sh`, and exits at start without its model.
- Mic silent: `wpctl get-volume @DEFAULT_AUDIO_SOURCE@` and look for `[MUTED]`.
- The EMEET firmware hangs on rapid stream open/close. Press the power button on the
  device, then rebind xhci `0000:04:00.3`. Do not restart `iris-listen` in a loop (the
  unit uses `RestartSec=30` for this reason).
- Stale `voice-spool/.speaking` or `.barge` after a power cut: the relay clears them on
  start.
- A session that is not spoken or answered: look in `voice-notes/` for `<ms>.json.bad`, a
  spool file the relay could not read; the journal has the reason.
- `HOTWORDS off (...)` at start: hotword boosting is not on and Parakeet decodes greedy. The
  reason names the unset variable or the missing file; `install.sh` copies both files to
  `~/.local/share/iris/` and the unit points at them.
- The listener dies at start with a sherpa-onnx error about tokens or model files: a line in
  the keywords file holds a token that is not in the spotter's `tokens.txt` (the old BPE
  keywords do not fit the phone model), or `KWS_STEM` does not match the files in the spotter
  directory.
- A spoken "Iris" that logs a `KWS` line but no `WAKE`: the transcript decides, so look at
  it as below. A `WAKE` with `SHADOW ... kws=no`: the spotter missed it, which only matters
  for weak wakes under `enforce`.
- No `WAKE` lines for a spoken "Iris": set `WAKE_DEBUG=1` to see the transcript Parakeet
  produced, and add the spelling to `WAKE` in `services/iris-listen/src/lib.rs` (with a
  test). Unset it afterwards: it writes whatever the TV said into the journal.
- A short music command with no wake word does nothing: the listener needs a media word
  (song, songs, music, track, spotify, player, playback, volume, louder, quieter, softer),
  at most `HEARD_MAX_WORDS` words and `HEARD_MAX_S` seconds, and no open wake window or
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
  or hold her name (Iris) anywhere, or start with "Friday" under the start-only rule, and
  a loose spelling of a bare "Iris" counts; a false hit costs one acknowledgement. The
  sound-alike (weak) wakes need the spotter only under `KWS_MODE=enforce`; the unit runs
  `shadow`, so they still wake her. Background audio inside the window after a wake
  reaches Hermes, which then has to answer `[IGNORE]`. Without a wake word, a short TV
  line that holds a media word ("turn the music up") can still move the player, and a
  short "yes" or "no" from the TV in the 20 s after one of her own questions can answer
  it (a Hermes approval needs "Iris, yes" and cannot be answered that way). Speaker
  identification, to accept only Harshit's voice, is pending (`training/speaker-id`).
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
- The fast tier's model decides on its own whether a request is a plain question; one it
  wrongly keeps is answered from general knowledge, one it wrongly escalates costs half a
  second. It never answers `[IGNORE]`: background speech it escalates reaches Hermes as
  before.
- A sentence streamed before an `[IGNORE]` token is seen has already been spoken: a
  reply that puts a reason in front of the token is silenced from there on, not from its
  first word.
- The speech models (and the VAD model) are still the feasibility download under
  `~/Developer/feasibility/models`; the Kokoro binary is now `iris-tts`, built from this repo.
