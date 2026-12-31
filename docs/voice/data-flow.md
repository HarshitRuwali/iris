# Data flow and the spool

## Data flow

```
EMEET mic -> pw-record -> iris-listen -> voice-spool/<ms>.wav + <ms>.json
                              |                      |
                              | ack clip (pw-play)   v
                              |             iris-voice-relay -> Hermes /v1/runs (one run per request)
                              |                      |
                              |  .arm/.follow/.barge +-> spoken reply (iris-tts -> pw-play, EMEET speaker)
                              +<---------------------+-> Matrix room "Iris voice notes" (iris-matrix-send)
```

1. `pw-record` pipes s16le mono 16 kHz PCM into `iris-listen`.
2. With `WAKE_TEXT=1` (the production setting) every chunk louder than the noise floor
   plus 15 dB starts a capture (with the half second of audio before it as lead-in, kept
   for every chunk so a capture right after another one gets the real preceding audio).
   The floor stays between -75 and -50 dBFS (so the trigger is between -60 and -35 dBFS):
   it never goes below -75, so digital silence from a muted microphone cannot sink it and
   make every faint sound a capture, and it never goes above -50, so speech at the desk
   (-23 to -32 dBFS) always starts a capture, even over loud background sound. While the
   level stays above it, it drifts up by 0.5 dB per second of audio (never past the level
   minus 6 dB), on every chunk without speech, inside a capture too, so a microphone whose
   level rose for good (up to -35 dBFS) stops starting captures within about a minute. A
   capture is transcribed, and the transcript decides:
   - **Wake.** The transcript starts with a wake phrase ("Iris", "Hey Iris" and the
     spellings Parakeet produces for the owner's voice), or her name "Iris" stands alone, first or
     last in it, or it starts with "Friday" under the start-only rule below
     ([The Friday rule](behaviour.md#the-friday-rule)): a session opens, origin `wake`. Where the
     name stands is decided after the leading address and filler words are dropped, and the
     command is the text after the name (first) or before it (last); a name in the middle of a
     sentence ("did you ask Iris about it") does not wake her, and that utterance is routed like
     any speech without a wake phrase ([Where her name
     stands](wake.md#where-her-name-stands)). A short utterance of one to three words spelled
     close to a bare name also counts as a bare wake (within one edit of "iris", "hey iris" or
     "hi iris"). Such a sound-alike wake is weak and silent: no acknowledgement clip and no duck,
     though it opens the follow window and waits for the command (only a bare name wake can make
     a `bare` session, see [The spool directory](#the-spool-directory)). "Friday" is never
     matched by spelling. A bare name wake plays a short acknowledgement clip, turns the music
     down and waits for the command. "Friday" is matched on the
     transcript only: the keyword spotter has no Friday entry. The mic stays open while the clip plays,
     so a command he starts over it or right after it is kept ([The acknowledgement](#the-acknowledgement-and-speech-over-it)). Each wake is a name wake
     or a weak one, and `KWS_MODE` decides whether the spotter has a say in a weak one
     (see [Wake detection](wake.md#wake-detection)).
   - **Follow-up.** No wake phrase, but the speech began inside the window a wake phrase
     or a spoken reply (the relay's `.follow`) opened (`FOLLOW_S`; origin `follow`) or
     the answer window the relay's `.arm` opened
     (`ARM_S`; origin `armed`), or it is the next phrase of a wake or follow session that
     has not been written out yet (see step 3). It joins the open session, or starts one.
     When his own wake or follow window is already open at the time of the `.arm`, `.arm`
     only lengthens it (to `ARM_S` from the touch, if that is later) and it stays a follow
     window, so his speech keeps the origin `follow` and is saved like any follow-up.
   - **Heard.** No wake phrase, outside any wake or follow window (or inside only the
     answer window) and with no wake or follow session open: a lone short media command
     (see [Hybrid mode](behaviour.md#hybrid-mode)). It is
     written to the spool at once as a session of its own, origin `heard`. It never joins
     an open session, plays no acknowledgement, is not saved for training and does not
     touch either window.
   - Anything else is dropped (`ignored`).

   The keyword spotter hears every chunk, captures included. A hit is logged and
   remembered with its audio time; it starts no capture. What it does to a weak wake is
   `KWS_MODE`; see [Wake detection](wake.md#wake-detection).
3. An utterance ends when the Silero VAD (`VAD_MODEL`) hears no speech for `END_SILENCE_S`,
   or, without a VAD model, when the level stays near the noise floor for that long; music
   without a voice does not hold it open. A pause longer than `END_SILENCE_S` therefore
   ends an utterance, but it does not send the session: while a capture that has heard
   speech is open the session waits, and the next utterance joins it. The session is
   written to the spool `DISPATCH_S` after the end of the last utterance, once he has
   stopped talking (a long stretch of talking is cut at `MAX_UTTERANCE_S`). When the text
   ends a sentence the shorter `DISPATCH_FINAL_S` applies instead, except for an `armed`
   session and a bare yes or no, which always wait the full `DISPATCH_S`. So "Yes. ...
   but don't restart it" with a short pause in between goes out as one session, never as a
   bare "Yes". A pause longer than `DISPATCH_FINAL_S` after another finished sentence splits
   a request: the first sentence goes out alone, and the rest is a follow-up only while the
   `FOLLOW_S` window is open; after it, the rest is ignored. With a VAD model, a capture in which the VAD never heard speech (music
   without vocals) is dropped without running Parakeet (`ignored (no speech)`). For
   `FOLLOW_S` after a wake phrase, or after a reply of hers was spoken to the end (the
   relay's `.follow`, step 6), speech needs no wake word: it joins the session if that
   is still open, otherwise it starts a new session, which is dispatched on its own. Only
   a wake phrase, a spoken reply or the relay's `.arm` opens or restarts that window; a
   follow-up does not extend it, so a TV that keeps talking cannot hold it open, and the
   window starts closed, so nothing is a follow-up before the first wake. A long request with pauses in
   it does not depend on the window: speech with no wake word joins a still-open wake or
   follow session whenever it arrives, until the session holds `SESSION_MAX_S` seconds of
   audio. After that the session is written out as usual and further speech is routed as
   if none were open, so background speech with short gaps cannot hold a session open for
   ever. Nor does such a session wait for the utterance that is being said, unless that one
   began inside the window: it could not join any more. A session opened only by the answer
   window (`armed`) never takes speech this way.
4. The relay takes the session and looks at its `origin`. A `wake` or `follow` session is
   a request: a plain command is answered locally (see
   [The local fast path](fast-path.md#the-local-fast-path)); anything else goes to a small local
   model that routes it (see [The fast tier](fast-tier.md#the-fast-tier)): it answers a plain question,
   sends a question that needs the web to Hermes on the lookup model, drops a follow-up
   that was clearly not meant for her, asks "Did you mean ...?" when her name was said and
   the words are garbled but could be one of his usual commands (see [a garbled
   request](fast-tier.md#a-garbled-request-and-a-question-when-unsure)), does what the
   conversation and the state of the room make clear when the garbled words have one
   clear reading, in his voice (`=> do`, same section), and hands the rest to Hermes. A Hermes run starts at once
   (`POST /v1/runs`, the warm desk session or, with `IRIS_WARM_SESSION=0`, its own session
   `iris-voice-<ms>`, see [The warm desk session](fast-tier.md#the-warm-desk-session)), in parallel with
   runs still going (up to 4; more wait for a slot, and a run holds its slot from the moment it
   is decided, while its POST is still in flight, see [The relay lock](development.md#the-relay-lock)). A `heard` or `armed`
   session may be the TV, so it never starts a request of its own: an `armed` one can
   answer a question of Iris's own that has been spoken (which tells Hermes the answer),
   either may run a media command locally, and anything else is dropped. The run start
   itself refuses a request with no wake phrase (`heard`, `armed`, or an origin the relay
   does not know), whoever asks, so no code path can send one to Hermes (see
   [Origin gating](fast-path.md#the-local-fast-path) and [The rules the owner set](behaviour.md#the-rules-the-owner-set)).
   The relay keeps its own conversation (it feeds the fast tier, and a run in a session of its
   own, which is every run with `IRIS_WARM_SESSION=0` and a request that arrives while the desk
   session is busy): each finished exchange is added at
   the end, so a run that gets it as `conversation_history` sees the same start of it every
   time and Hermes's prompt cache can match that start. When it passes 24 messages it is cut back in one go to the newest 12
   (whole exchanges), rather than losing its oldest pair on every request.
5. Replies are spoken one at a time, never overlapping. A Hermes reply is spoken while
   Hermes is still writing it (streaming): the relay reads the run's `message.delta` text,
   cuts it into sentences (a very long sentence is cut at a comma or semicolon) and hands
   each one to the speaker as soon as it is complete. The next sentence is synthesised
   while the one before it plays, so the gap between sentences stays short. When the run
   ends, only the part not yet spoken is said, never a sentence twice. Some text waits for
   the end of the run instead: a start that could be `[IGNORE]` (so the token is never
   read out), and a closing "Yes or no?" (it goes out with the last piece, so the mic is
   armed only after the question has been spoken). At most three sentences of a Hermes
   reply are read out, then "The rest is in the voice notes room." (the work room, for a work
   reply, see [Work room](work-room.md#work-room)) when something was left out, and never
   otherwise: a long reply of three sentences or fewer is read whole, and nothing else
   (`speech_text`) shortens or adds to what is said. The room always gets the whole reply.
   Talking over her drops the rest of that reply, queued or still
   streaming in; a "Yes or no?" it ends with is still put. A reply that contains
   `[IGNORE]` anywhere is background audio: nothing more is spoken, posted or remembered
   (a sentence streamed before the token was seen has already been said). Two exceptions,
   both because she has already spoken for the request: it came right after an
   acknowledged bare wake (`"bare": true` in the spool json, see
   [The spool directory](#the-spool-directory)), or, with `IRIS_WAIT_CLIPS=1`, a clip was
   played while the run worked (the "on it" clip after `WORKING_AFTER_S`, or a tool-kind
   progress clip). She
   had answered to her name or said she was on it, or the request was plainly addressed to her (her name
   first, last or alone, two words or more, his voice by the voiceprint), so she says "Sorry, I didn't catch
   that." instead, the room gets his words (with the recording) and that line, and
   nothing is remembered. For a request that was only plainly addressed to her she says it at most
   once a minute, so trying again and again is not answered each time. It is the same when the fast tier sent the request to Hermes and
   Hermes then ignored it; an answer to her own question and a test run are never
   answered this way, and a request older than 120 s only gets the post. Hermes replies
   come in request order: a later reply waits for an earlier request only while that
   request is younger than 20 s, counted from when it started or last handed a sentence to
   the speaker; after that it is spoken without waiting. A local reply (see below) is
   spoken right away, ahead of Hermes replies that are held back, and is not cut at three
   sentences. Every handled session is also posted to the room: his words ("You:", with the
   recording; when the fast tier's repair was used and differs, `You: heard: <his words> → understood: <repair>`, see [The fast tier](fast-tier.md#repair-with-context)) and Iris's reply. While the speaker is silent, each of those posts that is also spoken (a local reply,
   a Hermes reply, an announcement, a timer, "didn't catch that", an approval) starts with
   `(speaker muted) `. Silent means muted or turned down below 5 % (`wpctl get-volume` of
   `IRIS_SINK`, else the default sink), or the card's own hardware level is silent: its playback
   switch is off or its playback volume is at a minimum that is silence (a card whose dB range is
   unknown, bogus or starts at mute; read through libasound by
   `iris_speaker.py`; a speakerphone with a bogus dB range gets 0 at any sink volume under 100 %
   unless the soft-mixer rule of `install.sh speaker` is active). The answer is reused for 10 s, and
   a check that fails or is slow counts as audible. A spoken line nothing posts (a failure notice, a reminder, the
   "slow" notice) is posted that way by the speaker, once; the journal says
   `speaker muted: reply posted to Matrix` and never the text. Playback still runs. Test
   sessions are neither checked nor posted. A dropped session, and a run whose reply contains
   `[IGNORE]` (the bare-wake exception above aside), post nothing.
6. Once a reply has been spoken to the end (the last piece of a Hermes reply, a local
   reply, the "didn't catch that" line) the relay touches `.follow`: for `FOLLOW_S` his
   follow-up needs no wake word and arrives as a `follow` session, a request like any
   other. Not after a question (that is the answer window below), a reminder, a timer, an
   announcement, a reply he talked over or one that said nothing (only posted, or
   `[IGNORE]`). Follow-ups do not chain forever: once `IRIS_FOLLOW_CHAIN` follow-ups in a
   row have been answered (a model reply to a follow session that was spoken; one that
   arrives, or one the model ignores, does not count) without her name in between, a model
   reply no longer reopens the window (the log says `follow window not reopened`). A
   wake session or a follow-up that ran a local command starts the count again, and a
   local reply always reopens it. A reply that ends in a question (the last spoken
   sentence ends in "?", not the "Yes or no?" one) reopens the window even then, for at
   most `IRIS_QUESTION_CHAIN` such replies in a row without her name, and makes his next
   follow session within 30 s an answer to it: it skips the fast tier and reaches Hermes
   with her question in `ANSWER_HERMES_NOTE` instead of `FOLLOW_HERMES_NOTE`, since the
   recogniser garbles short answers. One answer per question; an `[IGNORE]` to it is the
   one case of a follow-up where she says "Sorry, I didn't catch that." A follow-up on its way to Hermes carries a bracketed note before his words
   (`FOLLOW_HERMES_NOTE`): it came without her name, so unless it is a request to Iris or
   responds to her last reply (an answer, a correction, a complaint or a challenge, after
   which she checks again with her tools), the reply is `[IGNORE]`, never a question asking
   him to repeat garbled words. The relay arms the mic only when it has put a yes/no question to him: it touches
   `.arm` once the question has been spoken (a reply ending "Yes or no?", a Hermes
   approval request, the next queued question) and again when the "was that a yes or a
   no" reminder is spoken, so he can answer without the wake word for `ARM_S` (an approval
   still needs "Iris, yes", see [Hybrid mode](behaviour.md#hybrid-mode)). The reminder is said at most
   once per question, and only for one whose prompt has been spoken. A prompt whose
   question was answered or lapsed while it waited is skipped and arms nothing. An
   ordinary reply, playback or a busy run never arms it, and neither does a test session.
7. A run that takes time says nothing until its reply, except for [the bridge
   line](fast-tier.md#the-bridge-line): when the fast tier gave the request one, it is said once
   if no reply text has come 1 s after the hand-off. That is one line about this request
   ("Checking tomorrow's calendar."), not the generic clips below, which are off by default
   and `IRIS_WAIT_CLIPS=1` brings back. With them on, it gets two notices at most.
   At the first `tool.started` event of a
   known kind (the event on the run stream carries `tool`, the tool's name, `preview` and
   `tool_call_id`; `tool` and `preview` match web, mail, calendar, schedule, music,
   files, memory, home or terminal; a tool that only looks another tool up, such as
   `tool_search`, has no kind yet, the tool that follows decides), the pre-rendered clip of
   that kind plays ("Searching the web.", "Checking your mail.", from
   `progress/<kind>.wav`) if that tool is still running 1 s later (`PROGRESS_AFTER_S`) and
   she has not started speaking the reply, once per run. A tool whose `tool.completed`
   event comes sooner (the date, a quick command) plays nothing, and the next tool of a
   known kind gets the same chance. The journal shows `progress <kind>`, never the
   preview. The generic clip is the
   fallback: when no kind clip played (no tool of a known kind yet, or no clip rendered
   for its kind), the short "on it" clip plays once the run has been working for 3.5 s and
   she has not started speaking its reply, once per run. A run never gets both.
   Whatever `IRIS_WAIT_CLIPS` says, if the run has produced no text at all after 40 s, she says once "Hermes is slow right
   now; I'll post the answer when it comes." The run is still watched (a run that waits
   for his approval is not slow). Its reply is posted whenever it comes, and spoken only
   if she has said nothing of it yet and it arrives within 120 s of the request; a later
   one is only posted, and a "Yes or no?" at the end of it is not asked, since nobody
   would hear it. For every answered request the relay logs one line, `latency:
   first_text=... first_audio=... synth=... run=... path=... listen=... fast=... spec=...`, and
   `latency: local first_audio=... path=local listen=...` for a local command. The first four
   are seconds from the session reaching the relay to the first text, the first sound and the
   end of the run, and the time the first sentence took to synthesise (`-` for a stage that
   did not happen). The fields after them are appended, so a parser of the old fields keeps
   working: `path` is who answered (`local`, `fast` for the fast tier answering itself,
   `lookup` for a request it routed to the lookup model, `hermes` for every other run; the
   path is the route the fast tier chose, so a lookup retried on the default model stays
   `lookup`, but a lookup that adopted the held run (which runs on the default model, see
   [Parallel Hermes](fast-tier.md#parallel-hermes)) is `hermes`, so the `lookup` row of `iris-latency`
   is the lookup model only);
   `listen` is the seconds from the end of his speech (the spool json's `heard_ms`) to the
   relay taking the file, which is the silence timer, the decode and the dispatch pause, and
   is left out for a json without `heard_ms`; `fast` is the seconds the fast tier took to
   decide (its route header or first words, or how long it held a request it then failed),
   and is left out when it did not run for the request; `spec` says what became of the
   Hermes run held beside the fast tier (`adopted`, `stopped` or `restarted`, see
   [Parallel Hermes](fast-tier.md#parallel-hermes)) and is left out when there was none. A local line
   ends with ` early=yes`
   when the session's json carried `"early": true` (the listener closed the capture early
   on a complete command, see [The spool directory](#the-spool-directory)); it is left out
   otherwise, and `iris-latency` ignores it and `spec` (words, not times). The lines carry no
   transcript text.
   `iris-latency` reads them back as a P50 and P95 table per path
   ([Reading the latency lines](operations.md#reading-the-latency-lines)).

### The acknowledgement and speech over it

Only a bare name wake plays the clip; a sound-alike wake plays none, so nothing below is
remembered or cut for it. The listener only learns that a bare "Iris" was said after its capture
has closed (`END_SILENCE_S` of quiet, then the decode), so the acknowledgement clip starts about a second
after the name, and a command said without waiting for it starts before or during the clip. The
mic is therefore never deaf while the clip plays. The listener remembers when the clip started
and how long it is, and a capture whose first sound came before the clip's end plus
`ACK_TAIL_S` (0.4 s: the player's start-up and the room's echo) is treated as overlapping it:

- the clip's own words at the start of its transcript are cut off ("Yeah? change the lamp to
  music" is the command "change the lamp to music"). The words are the lines of
  `services/iris-voice-relay/phrases/ack.txt`; the recogniser's usual misspellings count
  ("yes" for "yeah", "hear" for "here"). A test keeps the list in step with that file;
- what is left joins the bare-wake session as the command, as any follow-up does;
- when nothing is left, the capture was the clip itself and is dropped
  (`ignored (acknowledgement)`): it is not a command, it does not end the wake window and it
  is not counted as a missed try. The same cut is made on the partial transcripts the early
  close reads, so a command spoken over the clip can still close early.

The alternative, stopping the clip and not listening when speech is heard, cannot tell his voice
from the clip: the clip is speech, and the voice activity detector flags it too. Cutting it from
the transcript works on what was heard, whatever the room's echo does to the level.
A capture that began after the tail is never cut, so "Yeah, change the lamp" said after the
clip keeps its "yeah". A bare wake followed by a real pause and then a command is unchanged.

### Early close

A small command does not need to wait for the end-of-utterance timer and the dispatch
pause. For a capture that belongs to a wake or follow conversation (a wake or follow
session is open, or a follow window covers the start of the capture), or whose first
partial carries a wake phrase, the listener decodes the capture so far every
`EARLY_POLL_S` of audio and asks its grammar whether the command text could still become
one of the plain commands the relay runs locally (time, date, music transport and
volume, play by name or artist, timers, thanks, goodbye, stop talking, call mode; the same intent
and argument names as [The local fast path](fast-path.md#the-local-fast-path)). It stops decoding
that capture as soon as the text cannot become one ("what is the weather") or has entered
a free-text slot ("play bohemian", "remind me to call"), when the capture reaches
`EARLY_MAX_S`, or with `EARLY=0`. A capture that is not part of a conversation costs no
decode of its own, as without the early close: only one that already carries a
keyword-spotter hit is decoded once, at 1.2 s, to look for a wake phrase, and a partial
the barge-in check decoded (while she speaks) serves too. The decode is the barge-in
decode: one partial per chunk serves both.

When a partial is a finished command and `EARLY_CONFIRM_S` of silence follows the last
speech, the capture closes at once. A finished command is an exact match of the relay's
patterns with every slot filled, no trailing "and", "then", "also", "but", "or", "the",
"a", "an", "my" or "some", and no free-text slot: `play <name>`, `play songs by <artist>`
`play the playlist <name>` and the reminder of `remind me ... to <what>` take any words, so a pause inside them
("play Bohemian ... Rhapsody") cannot be told from their end and the normal end of the
utterance handles them. Nor is a command closed on that one or two more words would turn into
a different command: "play the song" begins "play the song <name>", "play music" begins "play
music by <artist>", "lamp music" begins "lamp music off". The capture stays open, and the
command runs at the normal end of the utterance. The whole capture is then decoded as usual; if that final text is
a finished command too, the session is spooled at once, skipping `DISPATCH_S`, with
`"early": true` and the matched `"intent"` in the json, and the journal shows
`EARLY intent=<name> after_s=<seconds>` and then the `SESSION` line with ` early=yes`. If
the final text disagrees, `EARLY unconfirmed` is logged and the session waits for
`DISPATCH_S` like any other; its `SESSION` line still shows the silence the capture waited
(`EARLY_CONFIRM_S`) as `silence_s`. Speech after the close starts a new utterance. A lone
"play", "stop" or "cancel" is never closed on early: each opens a longer command that
means something else ("play <name>", "stop the music", "cancel the timer"). Nor is "turn the
lamp" (`lamp_toggle`), which begins "turn the lamp off": the relay runs it once the utterance
has ended.

`EARLY_CONFIRM_S` is 0.4 s so that a short pause inside a request does not cut it ("set a
timer for an hour ... and a half"). A pause that long after words that already make a whole
command still closes the capture; a longer request has to be said without one.

### Semantic end of turn

The early close only helps a plain command. For any other request the listener waits
`END_SILENCE_S` and then `DISPATCH_S` after his last word. `TURN` (off unless set) asks a small
end-of-turn model at a pause of `TURN_PAUSE_S` inside a wake or follow request whether he has
finished, and closes the capture at once when the answer is confident, skipping both timers
(spooled at once, ` turn=model p=<score>` at the end of the `SESSION` line, no new key in the
json). Anything else, an unfinished turn included, keeps the timers above exactly. How it works,
the settings and the measurement that decided it ships off are in [Semantic end of
turn](turn.md).

A session spooled the normal way carries `"intent"` too, without `"early"`, when the
relay's own matcher would run the text locally for the session's origin: the same intent
and arguments, only an exact match (a command word one edit off is never written), a bare
"play" only for `wake`, and for `armed` and `heard` only the music and volume commands that
carry a media word (`HEARD_OK` and `MEDIA_WORDS` of `iris_intents.py`; `play_playlist` is never written for them, since the relay runs it only inside a music context). The relay runs
that intent after its own checks instead of matching the text again, and logs a
`listener intent differs` line when its own patterns would have chosen another (see
[The local fast path](fast-path.md#the-local-fast-path)). With `EARLY=0` the json has neither `early`
nor `intent`.

The grammar tolerates a slip in a command word of five letters or more, one edit per five
letters ("pasue the music"), only to keep a partial transcript alive; such a match is never
closed on and never written as `intent`, because a slip can change the command ("play sons
of anarchy" would be an artist request, "stop the time" a timer cancel). Slot values
(numbers, units, names) stay exact, and "skip this off" is not "skip this song".
The grammar is `libs/iris-intents`, which is held to the relay's `iris_intents.py` by one shared
phrase fixture and a parity run (see [One grammar, two readers](fast-path.md#one-grammar-two-readers)),
so a pattern changed on one side shows up on the other.

## The spool directory

`SPOOL_DIR` (production: `~/.local/share/iris/voice-spool`) is the protocol between the
two programs.

| File | Written by | Meaning |
|---|---|---|
| `<ms>.wav` | listener | The session's audio. Written first. If it cannot be written the json still is, and the relay acts without the recording (`SPOOL failed (wav: ...)` in the listener's journal). |
| `<ms>.json` | listener | `{"text": ..., "audio": "<ms>.wav", "origin": "wake", "heard_ms": ..., "spooled_ms": ...}`. `heard_ms` and `spooled_ms` are integer unix milliseconds: when his speech ended (the moment the capture closed, minus the silence that closed it, `END_SILENCE_S` or, for an early close, the `EARLY_CONFIRM_S` silence; a capture cut at `MAX_UTTERANCE_S` ended while he was talking, so its close time is used) and when the json was written; `"early": true` and `"intent": {"name": ..., "args": {...}}` may follow them, see [Early close](#early-close) (neither is written with `EARLY=0` or by an older listener); a `wake` session also carries `"wake": "name"` or `"weak"` and `"busy": <n>` right after `bare`, with `EARLY` on or off, see [Missed wakes](wake.md#missed-wakes-and-the-busy-count) (never for `follow`, `armed` or `heard`); the relay reads a missing `wake` as a name wake and a missing `busy` as 0, so an older listener's json works, and uses the two for [a weak wake heard over other talk](fast-tier.md#a-weak-wake-in-a-busy-room); `"name_at": "alone"`, `"first"` or `"last"` follows `busy` when the wake was by her name ([Where her name stands](wake.md#where-her-name-stands): the name alone, the command after it, or the command before it), and is absent for a sound-alike wake, for "Friday" and for an older listener's json; the relay reads it for [the voiceprint gate](voiceprint-gate.md#when-a-session-is-judged), which judges a name that stands `first` or `last` in any room (a `first` one whose command is a local command excepted) and never judges `alone` for its position; a session that began with a bare name and got its command later, as a follow-up, keeps `alone`; a reader takes a missing key as unknown, and the relay logs `listen=` from `heard_ms`. The relay runs `intent`, after its own checks, instead of matching the text (see [The local fast path](fast-path.md#the-local-fast-path)) and adds `early=yes` to the local latency line. `origin` says how the session came to be, see the list below. `"bare": true` follows `origin` only when a bare name wake ("Iris" alone, `WAKE ... (waiting for command)`, not a sound-alike such as "It is.") opened the session, its acknowledgement clip actually played (it is skipped while she is speaking or without `ACK_WAV`) and the command came after it; the key is absent for a sound-alike wake, a wake without an ack, a wake phrase that carried its command and for `follow`, `armed` and `heard` sessions, and a missing key means false. The relay uses it to say it did not catch the command when nothing answers. Written last and whole, under a temp name of the listener's own and then given its name without replacing a file that has it (see below), so the relay never sees a half-written session; the name is bumped by a millisecond if a file of the same millisecond exists. A person testing the relay may add `"test": true`: that run is silent, uses its own session and is never posted, and such a file may leave `origin` out (that counts as `wake`). A test session that reaches Hermes may only read: see [Test sessions](development.md#test-sessions). |
| `<ms>.json` from `iris-judge` | `iris-judge` | A session for an utterance the listener's rule ignored and the judge (a local model, see [Wake-free listening](wake-free.md)) decided was meant for her: the listener's keys with `"origin": "wake"`, plus `"judged": true` (only a JSON true counts) and `"judge_mode": "name"` or `"all"` (what the judge was asked to judge; only labels the benchmark's outcome line). A yes said while he was talking with her also carries `"judge_reason": "conversation"`, and a request the judge's own rule found `"judge_reason": "rule"`; the relay does not read it. The relay always judges such a session by voice, in any room, and drops it when no score comes back ([The voiceprint gate](voiceprint-gate.md#how-a-request-is-judged)). A missing key reads as false and `""`, so an older writer's json works. |
| `<ms>.json` with `announce` | any program (the morning brief; the background skill only with `IRIS_BG_RESULT=speak`) | `{"announce": "<text>"}`, optionally with `"test": true`. Not a session: the relay says the text at once, like a due timer (ahead of replies that are held back, never over another reply), posts it as `Iris: <text>`, and deletes the file. Said to the end, it opens his follow window (`.follow`) like a reply, so he can answer it without the wake word. It never reaches Hermes, joins no history and is not kept in `voice-notes/`. The text must be a non-empty string of at most 300 characters; anything else is dropped (`announce dropped (<reason>)` in the journal, never the text). With `"test": true` it only logs `test: announce`. Write it to a temporary file that only your process uses (`.<pid>-<n>.json.tmp`, as the morning brief does) and publish it with a hard link to `<ms>.json`, which never replaces a name another writer has taken; on `FileExistsError` take the next millisecond, then remove the temporary file. |
| `.arm` | relay | "A yes/no question was just put to him: take the next utterance without the wake word." The listener deletes it and opens the answer window (`ARM_S`); if his own wake or follow window is open it only lengthens that window. Polled twice a second. |
| `.follow` | relay | "A reply, a due timer or an announcement was just spoken to the end: take his follow-up without the wake word." The listener deletes it and opens his follow window (`FOLLOW_S`), or lengthens the one that is open; it never opens an answer window, and an answer window that is open stays as it is. Polled twice a second, also while he is talking (an utterance he began as she finished is covered). |
| `.speaking` | relay | Exists while Iris talks. The listener then watches for barge-in. |
| `.pending` | relay | Exists while any wake or follow request is in flight: from the relay taking the session until its spoken reply has ended, or the request was dropped, declined, ignored, answered locally or its run failed. Reference counted over overlapping requests; a test session never touches it; a reply he cuts off ("stop") releases its claim at once, however long the Hermes run goes on; a "yes" to a question of Iris's own claims the confirm run's token at once and the run keeps it, so the 2 s veto window has no gap; a request older than 120 s no longer counts; removed when the relay starts. The listener restores the music it ducked only when `.pending` and `.speaking` are both absent (the gaps between the pieces of one reply have no `.speaking`), and also at its own 90 s cap. See [Ducking the music](music.md#ducking-the-music). |
| `.duck` | listener | The volume, as an integer percent, Soloist was at before the listener ducked it on a wake while music plays. Written (through `.duck.tmp` and a rename) before the volume is lowered; the listener restores it and deletes the file when the conversation is over, see [Ducking the music](music.md#ducking-the-music). While the file exists a Soloist volume command from him takes over: "louder" and "quieter" step from this value, not the ducked level, "set the volume to N" applies as asked, "mute" remembers this value for "unmute", and after the command worked the relay deletes the file so the listener does not restore over his choice. A file that is unreadable or not a whole number from 0 to 100 is ignored and deleted. Another player (playerctl) leaves it alone, and so does a command that failed. |
| `.call` | relay | Exists while [call mode](call-mode.md) is on. One line, the unix time in seconds (an integer or a float) at which call mode ends. Written only by the relay, through `.call.tmp` and a rename. Absent, unreadable, not a finite number or a time in the past means call mode is off; the relay deletes a stale or bad file (a file still in the future at start is honoured), the listener only reads it (cached for about a second, checked twice a second) and never deletes it. |
| `.call-wake` | listener | Touched when the listener drops a wake that said her name (not a sound-alike) during [call mode](call-mode.md). The relay deletes it and, at most once per 2 minutes while call mode is on, posts `Iris: Still in call mode until HH:MM. Say: Iris, call's over.` to the room. Never spoken. |
| `.barge` | listener | Her name (Iris), a "Friday" wake at the start of the utterance or a stop word was heard while `.speaking` existed, or a stop or hold phrase was heard while a request was working. One line, written through `.barge.tmp` and a rename: `name` (stop speaking, nothing is cancelled; an empty or unknown file means the same, so an old listener keeps working), `hold` (a hold phrase, whole) or `stop` (a stop phrase, whole or leading); a partial transcript heard while she speaks is classified the same way. A weaker kind never replaces a stronger one that is still there (`stop` over `hold` over `name`). The relay takes it (by renaming it away) and acts: `name` stops her and, after `IRIS_BARGE_SETTLE_S`, drops the rest of the reply; `stop` cancels the requests in flight; `hold` pauses their replies (see [Stop and hold](stop-hold.md)). The whole-utterance phrases are consumed: such an utterance is never spooled and never offered as a request, and where the listener keeps a room log its `route` is `barge`. See [Stop and hold](behaviour.md#stop-and-hold). |
| `.mic-silent` | listener | The microphone delivered digital silence for `MIC_SILENT_S` seconds. One line: `unmuted` when `MIC_UNMUTE_CMD` ran and exited 0 (the mute is lifted), `silent` otherwise (no command set, or it failed). Written via `.mic-silent.tmp` and a rename, when `MIC_UNMUTE_CMD` has ended (at most 5 s after the silence is noticed; at once when no command is set); the relay reads and deletes it. |
| `.mic-state` | listener | The microphone's durable state, json: `{"state": "silent", "since": <unix seconds>, "unmute": "ran"|"failed"|"none"}` when `MIC SILENT` is logged (`since` is when the digital silence began; `unmute` says what `MIC_UNMUTE_CMD` did, `none` when no command is set or it has not ended yet, rewritten when it ends) and `{"state": "ok", "since": <unix seconds>}` at the first sound after the listener starts and at `MIC OK`. Written by one thread of its own (the audio loop only hands it the new state, and the end of the unmute command goes through the same thread, so the file never goes back to `silent` once `ok` was handed over) through a temp file and a rename, without `fsync`, on a change only (never per audio chunk). A listener that starts while the file says `silent` keeps that `since` for its first silence, so a restart during a mute does not reset it. Unlike `.mic-silent` nothing deletes it, so it says how long the microphone has been silent. Read by `iris-deploy-check` (the `microphone` check, a `WARN`) and, in Rust, by `iris_spool::read_mic_state`; a missing or malformed file reads as unknown. The listener never unmutes the microphone on its own. |

The listener writes the two session files through temp files of its own, `.<pid>-<n>.wav.tmp`
and `.<pid>-<n>.json.tmp` (other writers in the directory use `.<ms>.json.tmp`, and two that
picked the same millisecond would write the same temp file). Each is then given its name with a
hard link, which fails when the name is taken and never replaces a file that has it: the
recording first, the json last, so the relay sees the json only when it is whole and the
recording is already there. When a name is taken (another writer's `<ms>.json`, say) the session
moves to the next millisecond, so `<ms>` is not always the millisecond the session was
dispatched in. A failure is logged as `SPOOL failed (<what>: <error>)`, see
[the listener's event lines](config/iris-listen.md).

The relay answers `.mic-silent` itself, in the room only: it reads the word, deletes the file
(also when it cannot be read; a file it cannot remove is looked at again after 60 s) and
posts `Iris (mic): my microphone went quiet and the listener unmuted it` (`unmuted`) or
`Iris (mic): my microphone is giving me silence (muted, or the speakerphone is off)`
(`silent`), at most once per 60 s (a file that arrives sooner is deleted and nothing is
posted). Nothing is spoken: he mutes the EMEET with its own button during calls, and a
spoken notice would go into the call. Any other word is ignored.

The `origin` values:

- `wake`: any utterance in the session held a wake phrase ("Iris", or "Friday" at the start of an utterance).
- `follow`: speech inside the `FOLLOW_S` window a wake, a spoken reply, a due timer or an
  announcement (`.follow`) opened.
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

One relay serves the spool: it holds an exclusive lock on the directory for as long as it runs, and
a second one exits ([Two relays on one spool](relay-switch.md#two-relays-on-one-spool)).
The relay moves each session (`.wav` and `.json`) to `voice-notes/` as it takes it, and
deletes both again for a session it drops (see [What is kept, and where](operations.md#what-is-kept-and-where)).
It clears stale `.speaking`, `.barge` and `.pending` files at start (a power cut can leave them).
