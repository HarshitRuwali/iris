# Behaviour

## Hybrid mode

The mic is always open, but it is not an open conversation: a TV, a video or other people
must not move the player or reach Hermes. So what a spoken sentence does depends on how it
started (the relay's source calls the same rules "basic mode"):

- **With "Iris"** (alone, as the first word, or as the last word, never in the middle of a
  sentence: [Where her name stands](wake.md#where-her-name-stands)), **or "Friday" at the very
  start of the utterance** (see [The Friday rule](#the-friday-rule)), it is a request,
  and everything works: the local commands, music, anything for Hermes. For `FOLLOW_S`
  after that wake, and again for `FOLLOW_S` after a reply of hers has been spoken to the
  end, speech needs no wake word. Only a new wake or a spoken reply restarts that window;
  a follow-up does not extend it. A request with pauses in it stays one session: speech
  with no wake word still joins a wake or follow session that has not been written out
  yet, even after its window has ended, up to `SESSION_MAX_S` of audio in the session.
  A sound-alike of her name ("here it is", "alice") is only a weak wake, and a silent one: no
  acknowledgement and no music ducking, though a bare one still opens the window; what the
  keyword spotter adds to it is in [Wake detection](wake.md#wake-detection). A sentence that
  only mentions her ("did you ask Iris about it") is no wake: it is ordinary speech without a
  wake word.
- **Without a wake word, a short music command still works**: "stop the song", "next
  song", "volume down", "louder", "pause the music". It must be one utterance of at most
  `HEARD_MAX_WORDS` words and `HEARD_MAX_S` seconds, hold a media word (song, songs,
  music, track, spotify, player, playback, volume, louder, quieter, softer, playlist) and be said
  outside a wake window, with no wake or follow session open. It is spooled on its own as
  origin `heard` and the relay runs only the music and volume intents for it, locally,
  never through Hermes. A request to play a playlist ("play from the playlist ABC", with
  "play list" written as two words too) may be four words longer, because the name is free
  text, and the relay runs it only while music is on and only when it is his voice (see
  [Music](music.md#playing-one-of-his-own-playlists)).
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
    runs. Ordinary replies never open the answer window: after one, his follow window
    is open instead (the relay touches `.follow`, see step 6 of the data flow), so what he
    says next is a `follow` session, a request, never an answer.
- **A reply that asks.** When the last sentence she spoke ends in "?" (and it is not the
  "Yes or no?" question above), his next follow session within 30 s is taken as the
  answer, however the recogniser garbled it ("Wrist clap, obviously" for "desk lamp,
  obviously"): Hermes is told what she asked and to read the words as the closest sensible
  answer, and the fast tier is skipped. The window reopens after such a reply even when
  the follow chain is used up, for `IRIS_QUESTION_CHAIN` (default 4) question replies in a
  row without her name. A wake, a local command said in answer, or the 30 s passing ends the
  expectation. If Hermes still replies `[IGNORE]`, she says "Sorry, I didn't catch that."
  once for that question; the follow session after it is judged as any follow-up.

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
  is the case that matters in practice. The list is `REQUEST_STARTS` in `wake.rs`.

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
`friday_wake` in `services/iris-listen/src/wake.rs`.

## The rules the owner set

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
  after the window. Nothing waits or holds a lock during the window, or while the approval
  is posted, and a second answer for the same question sends nothing more. When the gateway
  refuses his answer to an approval (an HTTP error from `POST /v1/runs/<id>/approval`), she
  says "That did not go through." and the log has `approval post failed: <status>`. After a
  4xx (409: the approval lapsed or was answered already; 404: the run is gone) nothing is
  pending there and the question stays closed. After a 5xx the approval still waits, so a
  refused "yes" asks the question again (the line arms the mic) and his next "yes" is tried
  again; a refused "no" only says the line, as the approval lapses as a deny on its own. A
  lapse is silent. The tests are listed in [development.md](development.md).

- He can talk while she works or speaks. Saying her name (Iris), starting with "Friday"
  ("Friday, stop") or saying a stop word
  (stop, wait, quiet, enough, cancel, pause) over a reply stops it (barge-in): while
  `.speaking` exists the listener transcribes the first seconds of speech (at 1.2 s and
  again at 2.4 s) and writes `.barge` when the partial transcript holds one of those
  words (kind `name`, or `stop` or `hold` when the partial is already such a phrase). The
  relay then drops the rest of that reply, the sentences already queued and those still
  streaming in, after `IRIS_BARGE_SETTLE_S` (1.5 s) in which a `stop` or `hold` that the
  listener decides on once the whole utterance is in can still reach the request. Other
  speech, such as a TV, does not interrupt her. The utterance itself is then routed like any
  other, so it still needs a wake phrase or an open window to become a request, except for
  the whole-utterance phrases of the section below; what the relay then does is in
  [Stop and hold](stop-hold.md).

- The mic stays open, but only a wake phrase (or the window right after one, or right
  after a reply she spoke) lets speech reach Hermes; a `heard` or `armed` session never does. Background audio can still get
  through right after a wake, so the Hermes instructions say that when the text is not a
  clear request to her the reply is exactly `[IGNORE]`. The relay treats a reply that
  contains the token anywhere that way, because a weaker model was seen putting a reason
  in front of it: nothing more is spoken, nothing is posted to the room, the exchange is
  not added to the history, and the recording is deleted (its json stays, see What is
  kept). The exceptions are a request that came right after an acknowledged bare wake,
  one a clip was already played for, and one that was plainly addressed to her (her name
  first, last or alone, at least two words, and the recording scores as his voice): she
  says "Sorry, I didn't catch that." and the room gets his words and that line (Data
  flow, step 5). A request that only mentions her, or that is not in his voice, stays
  silent.
- **When she is unsure.** The recogniser garbles far-field speech, so she reads what she
  hears by how it sounds, with the music state and the conversation, as a person would.
  When her name was said and the words only might be one of his usual commands ("necks
  song" while music plays), she asks "Did you mean next song?" instead of guessing or going
  quiet. "Yes" runs it; "no", anything else or 12 s of silence (`IRIS_ASK_TTL_S`) drops it
  without a word. See [the fast tier](fast-tier.md#a-garbled-request-and-a-question-when-unsure).
- **When the context is clear.** She also reads the whole situation: the conversation so far,
  what is playing, the lamp, the timers. When her name was said (or in a follow-up) and the
  words are garbled but one reading is clearly the meant one, she does it instead of asking
  ("how much tie is left on the timer" after a timer, "next wan" while a playlist plays), when it is his
  voice: a local command runs, anything else goes to Hermes as the interpreted request, and
  a destructive or outward action still waits for his spoken yes. While music plays, a
  garbled pause, skip or volume request is acted on at once. The room gets `You: heard: <raw>
  -> did: <request>`; saying stop, no, undo or don't within `IRIS_UNDO_S` seconds is noted as
  a correction. Every such repair is kept as a labelled example, see
  [the repairs store](corpus-and-eval.md#the-repairs-store).
- Calls: he mutes the EMEET with its button; the mic then hears silence.
- Never restart the Hermes gateway from a voice run (it kills the run). Ask Argus over A2A.

### Stop and hold

The listener reads a stop or hold phrase, without a wake word, in three situations: while
`.speaking` exists (or a barge-in was written for that very utterance), while `.pending`
exists and she is silent (a request is working), and while the listener holds an open session
with a command in it that is not spooled yet ("Iris, check my mail ... never mind"). Anywhere
else routing is exactly as before, so a bare "stop" with nothing of hers working still reaches
the relay's music and lamp rules.

While she speaks the listener checks the partial transcript at 1.2 s and 2.4 s as well as the
final one, and a partial is classified with the same rules: a partial that already is a whole
stop phrase, or leads with one, writes `stop`; a whole hold phrase writes `hold`; her name or a
stop word anywhere else writes `name`, as before. This matters because "Stop." is shorter than
the lead-in and the closing silence, so it is still open at the first checkpoint and the relay
would otherwise act on a `name` and let the request go before the final transcript arrives.
The final transcript is classified too, and a `stop` replaces the `name` written earlier.

The text is normalised first: lower case, punctuation and apostrophes dropped ("that's" is
"thats", and "Iris's" is "iriss", which is not her name here or in the relay), leading "hey",
"hi", "ok", "okay", "so", "um", "uh", "hmm", her name and "Friday" skipped, a trailing "please",
her name or "Friday" dropped. The lists are `STOP_PHRASES` and `HOLD_PHRASES` in
`services/iris-listen/src/wake.rs`, kept equal to the relay's by
`tests/phrase-lists-match-test.py`.

| What he says (whole utterance, once or twice) | `.barge` | The utterance |
|---|---|---|
| stop, stop it, stop that, stop talking, cancel, cancel it, cancel that, never mind, nevermind, forget it, forget that, enough, that's enough, shut up, be quiet, quiet | `stop` | consumed |
| wait, wait a sec, wait a second, wait a minute, hold on, hold up, one sec, one second, just a sec, just a second, hang on, pause | `hold` | consumed |
| a stop phrase that starts a longer utterance after a punctuation break ("Stop, play some jazz instead.") | `stop` | routed as before |
| a hold phrase that starts a longer utterance ("Wait, make it Tuesday.") while she speaks | `name` | routed as before |
| "Stop playing", "wait for me", "pause the music", "stop the music", "cancel the timer" | none of these | routed as before |

Other voices. While she speaks a bare phrase is taken (the device removes her own voice from
the audio, and speed matters). While she is silent, a TV or the far end of a call could say a
bare "Stop." too, so when the room is busy the phrase needs her name ("Iris, stop"): busy is
the weak-wake rule's count, at least 2 utterances with words in them, without a wake phrase,
in the `WAKE_BUSY_S` before the capture. In a quiet room the bare phrase is enough. In the
silent window an `ignored` utterance that only starts with a stop phrase ("Stop, play some
jazz.") does not cancel unless her name leads it ("Iris, stop, ..."), and a leading hold
phrase does nothing there.

A consumed utterance is not spooled, is not a wake or a follow-up and opens no window, and the
room log, where one is kept, records it with `route` `barge`. Its log line is `BARGE stop` or
`BARGE hold`, never the words. A consumed stop also drops the listener's own open session that
is not spooled yet (`SESSION dropped (stop)`, no text); with only that session open and no
request in flight nothing is written to `.barge`, as there is nothing for the relay to cancel,
and a bare wake that has no command yet is left alone, so "Iris", then "stop" still reaches the
relay's music rules. A hold leaves the session. `.barge` is written through a temp file and a
rename and a weaker kind never replaces a stronger one, so a `stop` is not lost to a `name`
written a moment earlier. In call mode these phrases are not acted on (the far end may say
them). If `.barge` cannot be written the utterance is routed as before.

The listener's `STOP_HOLD` and the relay's `IRIS_STOP_HOLD` must be on or off together: with
only one off, `.barge` carries kinds the other side ignores or phrases it no longer consumes.
Deploy the relay first: it reads an empty or unknown `.barge` as `name`, so the old listener
keeps working against it, while a new listener writing `stop` or `hold` to an old relay would
be read as a plain barge-in. The relay acts on the kind it reads from `.barge`.
