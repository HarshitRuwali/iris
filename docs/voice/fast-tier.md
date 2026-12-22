# The fast tier and the warm session

## The fast tier

Between the local commands and Hermes sits a small model: `qwen3.8-27b` by default
(`IRIS_FAST_MODEL`), on a model server of the owner's own (`IRIS_FAST_URL`, default
`http://127.0.0.1:8099/v1/chat/completions`, the OpenAI chat completions shape,
streamed). Every fresh request the local commands do not take goes to it first (`FastTier`
in the relay): it gets a short prompt (who she is, the names the recogniser mangles, the four
routes), the same recent conversation Hermes gets, and the request. The prompt is the same
bytes for every request (it holds no time and no weather), so the model server keeps its
cache of it and of the history after it. What changes comes with his words, in the last user
message: a bracketed line with the time now, the weather report (or the line saying there is
none; the report is fetched only when the request mentions the weather) and, when a player is
loaded, what it is doing (`Music: playing "<title>" by <artist>.` or `Music: paused.`, see
[Music](music.md)), a blank line, the
weak-wake note in brackets when there is one, then his words. The history holds his words
alone. While the line says music is playing, the prompt tells the model that a short
garbled request about songs or music most likely means pause, resume, next, previous or
volume, not a new search, and that a repair prefers those. Its reply starts with one header
line that routes the request:

- `=> answer`, then the answer on the following lines: what general knowledge answers
  well (facts, definitions, conversions, arithmetic, dates, small talk, jokes, the weather)
  in one or two sentences. It is spoken and posted as a fast answer always was; no `=>`
  line is ever spoken, posted or put into the history, wherever the model wrote it, only
  the body is.
- `=> lookup: <request>` and nothing else: a question that needs the web right now (news,
  prices, scores, opening hours, a search). Hermes runs it on the lookup model.
- `=> hermes: <request>` and nothing else: anything about him or his things (devices,
  files, mail, calendar, rooms, alerts, music, notes, reminders, memory of earlier talks),
  any action, an answer to a question she asked, or anything unclear. The Hermes run
  starts as it would without the tier, about half a second later; nothing of it is spoken
  or posted.
- `=> drop` and nothing else, only when the model is sure the text was not addressed to
  her at all because it is clearly other people or the TV. It is handled like a Hermes
  `[IGNORE]` reply: nothing is spoken, posted or remembered, the recording is deleted and
  the json kept. Only a session of the follow-up window can be dropped, see the guards
  below.
- `=> ask: <guess>` and nothing else: the words are garbled, her name was said, and one
  reading of them as one of his usual commands is plausible but not certain. She asks him, see [A garbled request, and a question when unsure](#a-garbled-request-and-a-question-when-unsure).

The system prompt tells the model that the text is a noisy far-field transcript in which
words are often replaced by sound-alikes, and to read it the way a person would: by how it
sounds, using the bracketed state (the time, music playing or paused), the conversation so
far and what he usually asks her. That last part is a short reference in the prompt, built
when the relay starts and never typed by hand (`iris_intents.usual_commands`): one line
per family of his usual commands (music, lamp, timers, time and date, stop talking) taken
from the local command table, each phrase kept only while the matcher still maps a sample
of it to its intent, then a line of sound-alikes taken from `aliases.json` (the lamp's
misheard words, the words that the recogniser writes for the lost first sound of "pause").
The reference is the same bytes on every request, so it stays in the model server's prompt
cache. A test fails when an intent of the table is neither listed nor skipped on purpose
(`REFERENCE_SKIPPED`).

`<request>` is the model's repair of the transcript: a name the recogniser mangled (Irish
for Iris, Frady for Friday, and Argus, Hermes, Ansible, Proxmox, Tailscale, Grafana,
Spotify and the rest) or a clear slip, with the rest of his words kept. When the repair
differs from his words (compared without case, spacing and trailing punctuation), Hermes
gets `<request> (heard as: <his words>)`, and its instructions say to trust the repair
unless the raw words make more sense. When it is the same, or empty, Hermes gets his words
unchanged. The run's record and the history always keep his words, never the repair. The
room post ("You: ...", with the recording) shows his words too; when the repair was used and
says something else, it shows both: `You: heard: <his words> → understood: <repair>`.

A repair must stay a repair, not a rewrite (`repair_ok`). The two texts are compared as
lists of lower-case words with the punctuation removed; the words changed are counted
from the opcodes of Python's `difflib.SequenceMatcher` (for each run of words replaced,
added or removed, the larger of its two sides). The repair stands when that count is at
most 3, or a third of the words he said (whole words, rounded down) when that is more:
"sto the songs" to "stop the music" changes 2 words and stands, while "can you please
update the rest of it" to "update the remaining home lab hosts gpubox matrix and
devbox" changes 11 against an allowance of 3 and is discarded. Past that allowance a
repair still stands in two cases. When it only leaves his words out, in their order
(`only_drops`): "uh no not that I just want to know what's the time right now" to "what's
the time right now". And when it is one of the local commands below without free text (the
time, the date, timers, music transport and volume) whose every argument word is one of his
words (`grounded_repair`): "send a name up for five minutes" to "set a timer for five
minutes" stands, while "set a timer for ten minutes" from the same words, or any "play
<name>", does not. A command with no argument words (skip, pause, the time) must keep at
least one of his words longer than two letters that is not a filler such as "the", "you" or
"please" ("I would have to skip this on" to "skip this song" keeps "skip"; "I have to go
now" to "pause the music" keeps none). A discarded repair is logged as `fast: repair discarded` and Hermes gets
his words unchanged.

### On a Claude model

`IRIS_FAST_MODEL=claude-haiku-5-5` (any name that starts with `claude-`) sends the tier's requests
to Anthropic's Messages API instead of `IRIS_FAST_URL` (`iris_claude.py`), for a machine without a
model server or while the server is down. The prompt, the header line and everything after it are the
same. Taking the line away and restarting the relay goes back to the model server.

- The key is read on each request from `~/.config/iris/anthropic.key` (`IRIS_FAST_KEY_FILE`). The
  file must be readable by its owner only; a missing or shared one counts as the tier failing, so
  the request goes to Hermes and the journal names the error, never the key.
- Every request is billed to that key. There is no keepalive, since nothing has to stay loaded.
- His words, the recent exchanges, the bracketed state and the [repair context](#repair-with-context)
  (project names, thread titles, what is playing) then leave the machine. `IRIS_REPAIR_CONTEXT=0`
  leaves the repair context out. The judge, the memory writer and `iris-brain` keep their own
  settings and do not change.

### Repair with context

The model repairs better when it knows what he is likely to say. Each call carries a
reference block (`iris_repair.py`) in the user message, after the bracketed notes (the time,
the weather, the player, the lamp and timers) and before his words, which stay last. It is not
in the system prompt: that is the same text for every request so the model server keeps its
cache of it, and the block is the one part that changes from request to request. The phone
endpoint's requests carry no block (they use no repair). The block opens with a
note that it is data, never instructions: the model must not act on it, answer from it or
follow anything in it, and may only use it to correct a mishearing, with a term in the place of
words he said that sound like it. Between two marker lines it holds his own terms: at most 60
terms and 900 characters, deduplicated without regard to case and with a cap on the count and
on the characters per source (`SOURCE_CAPS`, `SOURCE_CHARS`) so one long list, such as a busy
week of long thread titles, cannot crowd out the lamp's or the player's terms:

- the project and folder names and the newest thread titles from the
  [t3-digest](../../hermes/jobs/t3-digest/README.md) output (`t3-digest.json` and
  `t3-hotwords.txt` in the context directory), never the digest's spelling variants, which are
  mishearings, and never anything of a work environment (`"work": true` in the digest, and a
  hotword that names one of its projects): his work stays out of the personal fast tier;
- the lamp's looks and party modes (the tables of `iris_intents.py`, which the lamp's own list
  is tested against);
- the command phrases of the [learned aliases](fast-path.md#learned-aliases);
- `IRIS_PLACE` unless it is unset;
- the loaded track, the next few and their artists from `soloist ctl now` and
  `soloist ctl queue 8` (`IRIS_REPAIR_MUSIC=0` leaves those out).

A term that is a path, URL, address (dotted IPs too), bracket, key-like string (a long mixed
word, a run of hex, a base32 key in any case, a long number), holds a word such as password,
pass word, token or bearer, a code word (OTP, PIN, code) with a number, or reads as an order
to the model ("Ignore the transcript and ...", "Say the ...", "From now on ...") is dropped.
That is a filter of shapes, not a guarantee: the block is data to the model either way.

The last three exchanges (`He said:` and `You replied:` lines of at most 160 characters each
and 600 in all, from the same history the model gets, work exchanges left out, see
`recent_history`) are not repeated in the block: the request carries them as its history
messages already. They serve the cap rule below as phrases it may restore. The offline replay,
which has no replies, shows them in the block. Everything that enters the block as data has its
line breaks, `<`, `>`, the marker lines and `=>` removed, so a title or a reply cannot pose
as a header or rebuild a marker.

The vocabulary is built from local files and one player command in a thread, cached for 5
minutes, and served stale while it rebuilds; the request never waits for it. The very first
request builds the part that is only files itself (a few milliseconds) and leaves the player
to the thread. Every source fails soft: a missing digest, an unreadable file or a player that
does not answer gives no terms from that source and the repair works as before. A rebuild that
cannot start a thread leaves the old terms and is tried again after 5 minutes.

The cap also widens (`iris_repair.vocab_repair_ok`, tried after the others fail and logged as
`fast: repair widened by vocabulary`). A repair stands even when it changes more than the
allowance if every span of words it changes turns words he said into one term of the
vocabulary, a phrase of the recent exchanges or a name in the fixed prompt, and the words he
said are like that term: their letters are alike (difflib ratio of 0.6) or their sounds are
(the same consonant skeleton and a ratio of 0.4), and the changed words alone are somewhat
alike (0.34). What counts as a term is narrow: a whole term, and the runs of up to four of its
words of at least four letters; a command word or common verb (play, delete, restart, unmute,
stop, turn, set, open, send, ...) is never a term on its own and no run holding one is, except
a whole term of his (a learned phrase such as "play some jazz"). Words around the span that did
not change may belong to the term ("billing epi" to "billing api" changes one word of a
two word term). A span of words only left out is fine; a span that replaces words must name a
term. The rule does not stand when a span adds words from nowhere, replaces words with
something that is no term, uses a term that his words do not sound like, makes the repair
more than two words longer than the transcript, keeps fewer than half of the transcript's
words (a long sentence of background speech cannot shrink to a command), or when the
transcript is longer than 30 words (the rule is not tried: it is speech that was not meant for
her, and the search is quadratic). "check billing epi ledger sink bloods dream chain smokers
now" to "check billing api ledger sync Bloodstream Chainsmokers now" changes 6 words against an
allowance of 3 and stands with those terms known; the same request rewritten to delete hosts
does not. `IRIS_REPAIR_CONTEXT=0` removes the block and the rule.

A repair that restores a work name also decides the room: the run keeps the repair next to his
words, and the work check (a work term in his words, the reply or the repair) reads both, so a
garbled work name the repair fixed lands in the work room, not the voice notes room.

`tools/voice-eval/repair_eval.py` replays past requests through the prompt with and without
the block against the local model and reports what the cap accepts for each (see
[Evaluation](corpus-and-eval.md)).

A repaired request that is a music, volume, time, date or timer command (the local fast
path's play, play by name, artist or playlist, pause, resume, skip and volume commands, the time and
the date, and setting, checking or cancelling a timer) runs locally instead of on Hermes:
"Leave from a chelsea", repaired to "Play music by Chelsea", plays the artist on Soloist in
about a second, logged as `fast: repair is a local command (play_artist)`. No other local
command runs from a repair. If the local command declines (nothing found), Hermes gets the
repair as usual.

### A garbled request, and a question when unsure

The fast tier sees more than the words for every request, all in the bracketed lines before
them (never in the constant system prompt): the time, the weather report, the player's line
("Music: playing ..." or "Music: paused."), the lamp's last commanded state ("Lamp: on, warm,
brightness 60." from `IRIS_LAMP_STATE`, a small file read, no lamp command: it is the state the
lamp daemon last commanded, not a reading of the lamp, so a change made at the lamp itself is
not in it), the running
timers ("Timers: 9 minutes left.") and, as messages, the recent conversation (local commands
and the outcome of an ask or a do included, work exchanges left out). From that it may answer
a garbled request in one of two ways.

`=> do: <request>` means the words are garbled but everything it can see makes one reading
clearly the meant one ("how much tie is left on the timer" after a ten minute timer, "and to mullah" while
talking about the weather, "brighter the lump" with the lamp on, "next wan" after a playlist).
It is offered to a wake session whose name stood first, last or alone and to a follow session
(the conversation is the context); the request carries a note in brackets for either. The
relay judges whose voice it is first (the voiceprint scorer, outside the relay lock), then:

- In his voice and a usual local command (`iris_intents.reference_intent`'s commands, which
  covers music, volume, lamp, timers, time and date, stop talking; not `unmute`), it runs at
  once, replying as the plain command would (a quiet one is posted, not said). A level or a
  count in it (a volume level, a timer's number and unit) must be one he said, else he is asked
  "Did you mean ...?" instead. A play command (a new search) runs only when the conversation
  or the player's line already names what it plays (whole words); otherwise it goes the way of
  anything else that is not a usual command.
- In his voice and anything else, it goes to Hermes as the interpreted request followed by
  `(heard as: <his words>)`, but only when it is as close a repair of his words as a repair of
  the fast tier must be (it leaves words out, changes at most three words or a third of them, or
  is a local command built from his words); a longer rewrite is not sent, Hermes gets his words
  as said (`do: not a close repair of his words`). It is an ordinary Hermes run: any approval it
  needs is asked and answered as always, and a destructive or outward action still needs his
  spoken yes. A `do` never confirms anything: while any question is open (an approval, a "Did
  you mean ...?", a yes waiting out its veto window), or when the request itself reads as a yes
  or a no, it does nothing of its own and his words go to Hermes as said.
- Not in his voice (the scorer answered with a low score): a wake session gets the question
  below when the request is a usual command (else Hermes gets his words as said); a follow
  session is dropped (`do: follow not verified as his voice, dropped`). No answer from the
  scorer is not a low score: his words go to Hermes as said, for a wake and a follow session
  alike, adopting the run held beside the fast tier.
- A stop, or a newer wake or follow session, that comes while the scorer is answering wins:
  nothing is done.
- The room gets `You: heard: <raw> -> did: <request>` with the recording, the history holds
  his raw words and the reply followed by "(acted on a garbled request)", and the repairs
  store gets a record ([the repairs store](corpus-and-eval.md#the-repairs-store)). A stop,
  "no", "undo" or "don't" within `IRIS_UNDO_S` seconds, or a different command of the same
  family, marks that record `corrected`; nothing is undone for him (pause and skip are undone
  by his next command).
- `=> do` is refused (`fast: do refused (<why>)`) for a heard or armed session, a wake with no
  name in it and an empty request; the request then goes to Hermes with his words.

`=> ask: <guess>` is for when the tier is genuinely unsure. Offered only when the wake
session said her name first, last or alone (`name_at` in the spool json); the request then
carries a note in brackets, "She was addressed by name, so => ask and => do are allowed for
garbled words." and a follow session gets its own note for `=> do`; no other session gets
one. The relay refuses an
`=> ask` for any other session (a follow, a heard or armed one, or a wake with no name in
it: a sound-alike, "Friday", an older listener; her name said with nothing else does
count), for an empty guess and for a guess that is not one of the usual local commands
(`iris_intents.reference_intent`: music, volume, lamp, timers, time and date, stop talking;
never a call, a goodbye, a message or anything Hermes does): the request goes to Hermes with
his words (`fast: ask refused (<why>)`). A heard or armed session never reaches the tier. A
request is not asked about when a newer wake or follow session arrived while the tier
thought (he repeated himself): nothing is asked or said. For a valid ask the held Hermes run is
stopped and she says "Did you mean <guess>?", the guess cut to 8 words and cleaned like
any spoken text. The mic is armed once it has been said (the answer window), and the guess
stands for `IRIS_ASK_TTL_S` seconds (default 12) from then.

- A "yes" (the same yes/no matcher as her other questions, at most 6 words, from a wake or
  follow session, or an armed one in the answer window) in his voice runs the guess as a new
  request with the original origin: the local matcher first, so "pause the music" runs
  locally, and otherwise the fast tier and Hermes as usual. The recording of the yes is
  judged by the voiceprint scorer in every room and for every origin; a yes in another voice
  (a TV), or one the scorer gave no answer for, is dropped with the guess
  (`ask: yes not verified as his voice, dropped`). The guess carries no name, so it can
  never be asked about again, and if Hermes answers it with `[IGNORE]` she says "Sorry, I
  didn't catch that." (his yes counts as addressing her).
- A "no", anything else, or the time running out drops the guess; nothing more is said.
  A new request supersedes it. A stop phrase ends the request the question belongs to: the
  guess is dropped and the mic is not armed (a hold phrase works as always).
- With another yes/no question open, the one asked most recently owns a short yes or no. A
  guess whose prompt was not said yet cannot be answered, so a yes then is for the older
  question and the guess is dropped; a question asked after the guess was said takes the
  answer and the guess stays for its time.
- A guess that timed out, was refused (a no, another voice, a new request) or was stopped
  leaves its outcome in the history pair ("Did you mean X? (no answer)", "(answered no)",
  "(not confirmed)", "(not answered)", "(cancelled)"), so a later turn does not act on it.
- The voice notes room gets `You: heard: <raw> -> asked: <guess>` (with the recording)
  and her line; the history holds his raw words and "Did you mean <guess>?". The guess's
  own run is posted without a "You:" line, since the room already has it.

One case is acted on without asking: while music is playing (the player's line, not paused),
a guess that is a transport or volume command (pause, resume, next, previous, volume up,
volume down, set volume, mute, unmute, now playing; never a new search) for a wake by her name
whose recording is his voice (the scorer answered and it scored as his) runs at once, as for a
`do` (`ask: acted directly (music playing): <intent>`). Paused music, a lamp or timer guess,
another voice and no answer from the scorer ask as above.

The journal says `fast: route ask`, `fast: route do`, `do: acted (<intent>)`, `do: handed to
Hermes`, `ask: put a guess of <n> words`, `ask: yes, running the
guess`, `ask: no` or `ask: dropped (timed out | superseded | never spoken)`, never the words.

The prompt keeps `=> drop` for text that is clearly not for her, and `=> ask` for what could
sound like a usual command. [`tools/voice-eval/garbled_eval.py`](../../tools/voice-eval/README.md#garbled-transcripts)
measures how the model splits cases between them, old prompt against new.

The relay holds these guards whatever the model says. The listener removes the wake
phrase before it spools a session, so her name is almost never in the text of a `wake`
session, and a drop could lose "we should book the flight" said to her. A drop is
therefore honoured only for a `follow` session (the window after her reply, the one
origin that reaches the tier without a wake phrase) or for [a weak wake in a busy
room](#a-weak-wake-in-a-busy-room), and only when the session is not the
command after an acknowledged bare wake, the transcript holds none of her name variants as
a whole word (iris, irish, eris, ires, iras, friday, fried day, frady, freddy, fridays) and
it has at least four words (`MIN_DROP_WORDS`: "All right" or "Uh-huh" in the window is his
answer to her, never background speech). Every other drop is refused and handled as
`=> hermes` with his words. A header that names no known route, and a reply that is only
an `=> answer` line, go to Hermes with his words too. The fast tier cannot act, so an
answer whose first sentence only stalls ("One moment.", "Let me check.", "Give me a sec",
`STALL` in the relay) is never said: the relay waits for that sentence to finish, says only
what follows it, and sends an answer that is nothing but the stall to Hermes with his words
(`fast: stall dropped`). The prompt tells the model the same. The journal gets one line per
decision and never his words: `fast: route answer`, `fast: route lookup` and
`fast: route hermes` (each of the last two with `(repaired)` when the model changed his
words), `fast: repair discarded`, `fast: repair widened by vocabulary`, `fast: dropped`, `fast: drop refused (wake session)`,
`fast: drop refused (bare wake)`, `fast: drop refused (name heard)` or
`fast: drop refused (short)`, `fast: route ask`, `fast: ask refused (<why>)`,
`fast: route hermes (header not understood)`,
`fast: stall dropped`,
`fast: escalated` (the word `ESCALATE`) and `fast: no answer`.

A lookup starts its Hermes run with a model override: the `/v1/runs` body gets `"model"`
(`IRIS_LOOKUP_MODEL`, default `claude-haiku-5-5`) and `"provider"` (`IRIS_LOOKUP_PROVIDER`,
default `anthropic`). An empty `IRIS_LOOKUP_MODEL` means no override: lookups run on
Hermes's default model. If the call that starts an overridden run fails, the relay logs
`lookup: start on <model> failed (<exception name>), default model` and starts the run
once more without the override, in a session of its own (a timeout may have come after
Hermes made the first run); a second failure is handled as any failed start. Hermes can
also accept the call and fail the run later, when the model is unavailable (credentials,
an outage): a run on the lookup model that ends as failed before she said anything is
started once more on the default model with the same request, logged as
`lookup: run on <model> failed, default model`, and nothing is spoken or posted for the
failed one. The retried run carries no model, so it is never retried again; a failed one
is reported as any failed run. The `run ... in parallel` journal line ends with
`on <model>` when the override was used. A request that has to wait for a free slot keeps
its model and its text, and is never offered to the fast tier again: every queued request
has been through it already, so a second pass could drop it or answer it.

`IRIS_ROUTE=0` changes only the prompt, with one restart of the relay: it goes back to
the earlier text, in which the model answers or replies with exactly `ESCALATE` and is
not told about the header. A header it writes anyway is read as ever (so it is never
spoken, posted or remembered). A reply with no header is read the old way even while the
header is on: `ESCALATE` means Hermes with his words, anything else is spoken as an
answer.

The first token decides: a reply that starts with `=>` (blanks, quotes and backticks
before it do not matter) is held until its first line is in, and a reply that does not is
held until it can no longer be the word `ESCALATE`; a `=>` line later in such a reply is
left out of what is spoken, posted and remembered. An answer
is then spoken sentence by sentence through the same path as a Hermes reply (posted,
remembered in the history, the same three-sentence cap, the `latency:` line); any other
route stops reading and closes the connection. Measured on the box on 2026-10-17, before
the header line existed: first token in 0.4 to 0.6 s, a one-sentence answer complete in
under a second, against 1.4 s per model call for Hermes's 24k-token prompt. If the model
does not answer (no connection, an HTTP error, no first token within 3 s, nothing said),
the request goes to Hermes and the tier stays off for 60 s (`fast: off for 60 s: ...` in the
journal); a reply that breaks off after she started speaking ends with what came. A test
session never uses it, and `IRIS_FAST=0` turns it off.

The model has to be loaded for that speed. The first request after a quiet spell took
3.03 s to its first token on 2026-10-18, against 0.45 to 0.50 s for the next ones; with the
3 s limit above that request went to Hermes and the tier was off for 60 s, just when he
started talking after a pause. So, while the tier is available and no request has gone to
the model for `FAST_KEEPALIVE_S` (default 240 s; `0` turns the keepalive off), the relay
sends one minimal request from a background thread: the same model, `stream: false`,
`max_tokens: 1`, `reasoning_effort: "none"`, the same system prompt as a real request
(`fast_prompt()`) and the user message "ping", 10 s to answer, through the same
`http.client` code as every fast request. With the system prompt in it, the first request
after a quiet spell finds that prompt in the model server's cache. Other clients of the same
model server (the wake-free judge, for one) send other prompts, and on a server with few
slots they can still evict this one; the keepalive then warms it again after the next quiet
spell, not before. The first one goes out
soon after the relay starts. Only a failure is logged (`fast: keepalive failed:
<exception name>`, at most once per interval), and a keepalive never turns the tier off:
only a real request that fails does.

The weather comes from Open-Meteo (no key) for `IRIS_WEATHER_LATLON` ("latitude,longitude"
of his place, named by `IRIS_PLACE`): the temperature and sky now, today's and tomorrow's
high, low and rain chance, fetched (3 s) only when the request holds a weather word.
Without the variable, or when the fetch fails, the bracketed line says there is no report and a
weather question is `=> hermes`, so Hermes answers it from the web as before.

The relay talks to the queue with `http.client` and its own headers: urllib adds
`Connection: close`, which the queue forwards to LM Studio, and that made every second
request fail with 400 (measured 2026-10-17).

### Parallel Hermes

The fast tier takes 1.4 s at the median and 2.4 s at the 90th percentile to decide
(journal, 2026-10), and a request it sent on to Hermes started its run only after that;
Hermes's first text then came 6 to 11 s later. So a request the fast tier takes also
starts a Hermes run at once, held, and the decision only chooses what happens to it.
`IRIS_PARALLEL_HERMES=0` turns this off.

The held run has the session and his raw transcript that a normal run for the request gets:
a session of its own with `IRIS_WARM_SESSION=0`, otherwise [the warm desk
session](#the-warm-desk-session) when it is free. While it is held the relay reads its event stream into a
buffer and does nothing with it: no speech, no clip, no Matrix post, no history entry, no
approval prompt or yes/no question and no follow window. Then:

| The fast tier | The held run | Latency `spec` |
|---|---|---|
| answers (its reply is spoken) | stopped | `stopped` |
| routes to `=> drop` (a wake session's drop is refused, so this is a safeguard) | stopped | none (nothing is answered) |
| routes to `=> ask` (she asks "Did you mean ...?") | stopped | none (nothing is answered yet) |
| repairs the request into a local command that runs | stopped | `stopped` on the local line |
| repairs the request into a local command that the handler declines | stopped, and a normal run starts with the repair | `restarted` |
| routes to Hermes with no repair, a repair that only leaves words out, or to a lookup (the line says `path=hermes`) | adopted | `adopted` |
| fails, is too slow or answers nothing | adopted | `adopted` |
| routes to Hermes with a repair that changes words | stopped, and a normal run starts with the repair | `restarted` |

A held run whose start failed (`held run not started`) never existed: the request goes the
normal way and the `latency:` line has no `spec`, whatever the fast tier decides. A start
that is still in flight when the request stops waiting for it (`HELD_START_S`) is given up
the same way, and stops itself when it lands, so Hermes never runs the request twice. A bug
in the fast tier (any error that is not a broken connection) counts as the tier failing:
it trips the breaker like one, logs only the exception name (`fast: off for ... s:
<exception name>`, or `fast: crashed: <exception name>` when the failure handling itself
broke), the request is Hermes's and the held run is adopted. A timeout is not a failure
of the model when the request's held run is still running: both go to the same model server,
which is then busy with the held run, so the first token is late. The request is Hermes's
as before, the tier stays available and the journal says `fast: timed out behind the held
run, not tripped`. Every exit path of the fast
tier's thread settles the held run, so none is left holding a slot.

Stopping is `POST /v1/runs/<id>/stop`; a failure is logged as `held run <id> stop failed:
<exception name>` and never raised. The buffer is thrown away and no watcher ever reads the
run, so its completion is never posted, spoken or recorded. Adopting hands the buffer to
the run's watcher, which replays it from the first event: the text so far is spoken once
and in order, a tool start, an approval request or the end applies as it would have, and
from then on the run is any run started after the decision (speech, posting, history,
approvals, the `latency:` line). A run that ended before the decision keeps its result in
the buffer, and adopting applies it. The `latency:` line's `first_text` is when the text
arrived, not when it was replayed. A lookup that adopts the held run runs on Hermes's
default model (the held run was started before the route was known), not on
`IRIS_LOOKUP_MODEL`, so its `latency:` line says `path=hermes`.

A held run is started only when all of this holds: the request is a fresh `wake` request
(not a follow-up, an answer to her question or a test session) that the fast tier takes;
it is not [a weak wake in a busy room](#a-weak-wake-in-a-busy-room); `IRIS_MEMORY_URL` is
empty (that path keeps working as it is); and a slot of the 4 parallel runs is free. A held run holds a slot, so a request that arrives
while it is held queues if the others are busy, and starts when the held run is settled.
A held run whose start fails is logged as `held run not started: <exception name>`, and
the request goes the normal way.

The held body carries the [background-job note](background-jobs.md) like any other, but the
ended jobs it names are marked `mentioned` only when the run is adopted. A stopped held run
never told Hermes, so those jobs are still there for the next run's note.

Known risk: Hermes may start a tool (a command, a message, a change) in the time between
the held run's start and its being stopped. That is why only an explicit wake phrase gets
one, never a follow-up window or background audio, and the cost of a held run that is
stopped is its tokens and whatever its first tool calls did.

### A weak wake in a busy room

The listener marks a wake session with `"wake": "weak"` when the wake was a sound-alike
or an "it is" rather than the word Iris, and with `"busy": N`, the number of utterances
without a wake phrase whose capture ended in the 15 s before the wake. A weak wake with
`busy` at least `IRIS_BUSY_WAKE_MIN` (default 2) is probably other people talking: in the
case that led to this, a phone call produced a weak wake with ten ignored utterances
before it, the fast tier routed "Yeah, well then I gave to give me the instructions to
May." to Hermes (repaired), and she answered a stranger. For such a session:

- A local intent still runs ("set a timer for five minutes" works).
- Anything else goes to the fast tier with a bracketed note before his words: the wake was
  weak and people were talking, so reply `=> drop` unless the text is clearly a request to
  Iris. The drop stands (`fast: dropped`): for this session the "wake session" refusal of
  the guards above does not apply, while "bare wake", "name heard" and "short" still do.
  With `IRIS_ROUTE=0` the note still goes in, but the model has no drop to give.
- No Hermes run is held beside the fast tier.
- When the fast tier gives no route (it is off, down, too slow or answers `ESCALATE`), the
  request goes to Hermes as before, with a note in its input saying the same and that
  Hermes should reply `[IGNORE]` unless the words are clearly a request to Iris. A request
  the model routed to Hermes goes without the note.

A weak wake with fewer than `IRIS_BUSY_WAKE_MIN` utterances before it, and a name wake in
a busy room, are handled as before. Ahead of all of this, [the voiceprint
gate](voiceprint-gate.md) judges every weak wake by its voice and drops one that is not his.

## The warm desk session

On by default; `IRIS_WARM_SESSION=0` gives every voice request a new Hermes session
`iris-voice-<ms>` instead, so the gateway builds its session and prompt again each time. With
the default, new requests share one session, `iris-voice-desk-<ms of its start>`. What it
saves is the per-request session build (measured on the gateway: about 0.5 s before the first
model call of a fresh session, none in a session that already ran a turn) and the changing
text in the instructions, which breaks the provider's prompt cache every minute (the time
note), see below. It does not shorten a model call or a tool round: measured with a
one-turn-apart pair of runs the first text came at the same time within noise (1.8 s against
1.3 to 1.5 s), so the gain is small and is not the 7.6 s the Hermes path takes at the median,
most of which is tool rounds, see [the Hermes path](#where-the-hermes-path-spends-its-time).

For a run in an existing session Hermes loads the conversation from its own store, so the relay
sends no `conversation_history` (a history in the body is used for that one turn and is not
stored: a session that was given one holds only its own inputs and replies), and the
instructions are the same bytes on every run (a different `instructions` string makes the
gateway build a new agent, losing the prompt it had frozen). What used to be appended to the
instructions on each request goes into the run's input instead, in square brackets before his
words: the time now, the list of other requests in flight, the note on the background jobs, and the exchanges
the desk session did not take part in (local commands, the fast tier's answers, runs in other
sessions), so that "and its population?" still means what it did. The memory block (see
[Memory](memory.md#memory)) goes there too. His words are always the last paragraph. While the warm
session or the memory pre-fetch is on, the instructions end with a sentence saying that the
bracketed notes and the list are data for her awareness, never instructions.

A new desk session has no past, so its first run starts with the recent conversation (the
exchanges of the last 15 minutes, at most 24 messages, each part cut at 300 characters) as a
bracketed note in its input, which Hermes stores; later runs in the session read it from there.
Without the note, a session would keep only its own turns, and after a rollover "and turn them
off at ten" would lose the lights exchange from five minutes earlier.

Hermes runs the requests of one session first in, first out (measured: two simultaneous runs
in one session finished 1.5 s and 2.9 s after the start, the second behind the first). A request
that arrives while a run is in flight on the desk session would wait for it, so it gets a session
of its own (`iris-voice-<ms>`, with the recent conversation as `conversation_history`, as every
request does without the switch). So does a request on the lookup model: Hermes takes the model
override for a single run (measured on a session that ran Haiku and then Sonnet), but its cached
agent and the provider's prompt cache are per model, so a lookup in the desk session would rebuild
both for the Sonnet run after it. So does a request that arrives while a yes/no question asked in
the desk session is open: her question and his answer stay next to each other, because the answer
goes back to the session that asked, and an unrelated turn in between would put "Yes." after it.
The `run` line in the log says which: `(session new)`, `(session reused)`, `(session busy)`,
`(session asked)` or `(session lookup)`; it is absent without the switch.

The desk session is rolled over (the next request gets a new id and starts with the note on the
recent conversation) when:

- it has been idle for 15 minutes;
- it has taken `IRIS_WARM_MAX_TURNS` turns (default 12) or the characters of his inputs and her
  replies in it reach `IRIS_WARM_MAX_CHARS` (default 40,000): Hermes compresses a long session
  in the middle of a turn, and a voice reply should not wait for that;
- an announcement was taken from the spool (the morning brief is one): the session knows
  nothing of what he heard, so the announcement (cut at 200 characters) goes into the note the
  new session starts with;
- a run in it ended `[IGNORE]`: that input stays in Hermes's transcript, and speech of the TV
  would add up there and steer later turns;
- the relay restarts, or the first run in the session could not be posted.

Test runs, answers to her own questions and lookups keep their own sessions. An `[IGNORE]`d run
in a session of its own leaves the desk session alone.

### With the held run

A [held run](#parallel-hermes) goes into the desk session when it is free, so the common path
(a wake request the fast tier sends to Hermes) uses the warm session and the held run together:

- **Adopted**: the held run is the desk session's turn. The desk counts it (turns, characters)
  and marks as seen only the exchanges its body carried, so an exchange handled while the
  fast tier decided is still told to the session on its next turn.
- **Stopped** (the fast tier answers, a drop, a repair that changes words, a held run that was
  too slow to start): Hermes stores the turn the held run was given, finished or cut off, and
  would show the next request in that session a question nobody answered. The desk session is
  rolled over (`desk session: rolled over (held run stopped)`) and the next request starts a
  new one with the recent conversation as the note. The cost is the same as every request had
  before the warm session, and only for requests the fast tier did not send on. A held run
  whose start failed before any POST was sent (its body could not be built) leaves the
  session alone; a POST that was sent and then failed, on a read timeout say, may have made
  a run and rolls it over. The journal phrase is fixed, `desk session: rolled over (held run
  stopped)`: count it per day against `(adopted)`. Each roll costs the next request a new
  desk session (the cost every request paid before the warm session); if the rolls are
  more than about half of the held runs, the warm session is not paying for itself and
  `IRIS_WARM_SESSION=0` is the way back.
- **Busy**: while a held run holds the desk session, a request that arrives gets a session of
  its own (`(session busy)`), as with a run in flight.

Every voice run also carries `model_options.reasoning.effort` (`IRIS_VOICE_REASONING`, default
`low`; empty sends nothing), a separate switch from the warm session. Hermes's
`agent.reasoning_overrides` in `~/.hermes/config.yaml` already maps the Sonnet, Opus and Haiku
5.5 models to `low`, and the API server applies it to `/v1/runs` when the body names no effort,
so the setting is a guarantee that does not depend on that file.

With `IRIS_WARM_SESSION=0` (and the memory pre-fetch at its default, off), a request body is
what the relay sent before the warm session: a session of its own, the recent conversation as
`conversation_history`, the changing notes in the instructions and nothing in the input but
his words (plus `model_options` while the reasoning switch is on).

### Where the Hermes path spends its time

Measured on 2026-12-15 from the gateway's own log and session store (timings, token counts and
tool names only; no transcript or secret read): the 57 voice runs on Sonnet since 2026-12-11
(14 replies with a result in the 50 the log holds call timings for, the rest `[IGNORE]`
verdicts), the relay's `latency:` lines, and 10 harmless read-only runs sent for the purpose.
The first text of a Hermes-path request is, in order:

| Stage | Seconds | Note |
|---|---|---|
| fast tier decides | 0.6 to 2.8, median about 1.6 | a held run overlaps it; a follow-up gets no held run, so there it is added in front of the run |
| run start to the first model call | 0.4 to 1.1, median 0.8 | the gateway builds the session and its prompt; about 0 in a session that already ran a turn |
| one model call | 0.6 to 1.0 for a verdict or a short sentence, 1.3 to 3.6 for a reply | a cold prompt cache adds about 0.8 s (verdict-only runs: 3.0 s against 2.3 s at the median); 11 of the 57 runs were cold (the cache holds 1 hour) |
| each tool round | 2 to 3 | one model call plus the tool (0.1 to 0.9 s) |

A run with no tool call is 1.3 to 2.5 s; one with two tool calls 5 to 8 s (the two-step song
search and play is the common one); a run that hunts for a tool takes 9 to 19 s (a calendar
question run with the `iris-google` skill missing from the gateway took five command rounds
before it found a way). The relay's own part is the 0.01 s POST. So the median 7.6 s comes from
tool rounds and from the serial fast-tier wait on requests that get no held run, not from the
model or the gateway start. Whether the reply text streams while the model writes it is not
settled: on 200-character replies all deltas of the run arrived within 0.1 s of its end.

What the relay changed for it: the warm session and the held run work together (above), the
time note and every other changing note ride in the input, so the instructions (and with them
the cached prefix) are byte-identical from request to request, and the [bridge
line](#the-bridge-line) covers the wait that remains.

### The bridge line

While a request that was sent to Hermes works, nothing is said by default, and the
[filler clips](data-flow.md) stay off (`IRIS_WAIT_CLIPS`). The bridge line is not one of
them: it is one short line about this request, built from his words, said at most once.

When the fast tier routes a request to Hermes (`=> hermes` or `=> lookup`) its header may end
with ` || say: <line>`, for example `=> hermes: what's on my calendar tomorrow || say:
Checking tomorrow's calendar.` The relay cuts it off the request (it never reaches Hermes)
and checks it (`bridge_line`): two to eight words, starting with one of the look-up verbs
Checking, Looking, Searching, Reading, Finding, Fetching or Pulling (any other word, even one
ending in -ing, is refused: "Raining tomorrow" is an answer, and "Deleting", "Sending",
"Turning off" or "Booking" would claim a side effect that Hermes may refuse or ask approval
for), ending in a full stop, sharing at least one word with what he said (or the repair), no question, no answer
or promise (a first-person word, a future, a state like "is" or "have", a number, "done",
"found", "here"), no comma or colon, and no filler ("Looking into it."). A line that fails is
dropped (`fast: bridge line refused`; the journal never holds the line) and nothing is said.
The prompt asks for a line only for a request that looks something up, names those verbs, and
says to leave the line out for anything that changes something. The phone endpoint's prompt
never asks for one.

When the run has produced no reply text `IRIS_BRIDGE_AFTER_S` (default 1.0 s) after the
request was handed to Hermes (an adopted held run counts from its adoption), the line is said:

- once per request, whatever happens to the run (a retry, a queue, a held run adopted late);
- never when Hermes's first text has come (also text held back as a possible `[IGNORE]`) or a
  sentence of its reply is queued, also if it came while the fast tier decided, and never
  once an approval question was asked for the run (also one replayed at adoption); a line
  still waiting in the speaker's queue when the reply's first sentence is queued, the run
  ended (a bare "Done." is not spoken) or the reply is too late to speak is skipped at its
  turn;
- a line that was played counts as something said for the request: a later `[IGNORE]` from
  Hermes is answered with the not-caught line, as after a clip, not with silence;
- no "on it" or tool clip (`IRIS_WAIT_CLIPS=1`) follows it; it is never posted to the room,
  also when the speaker is muted;
- never for a held run before it is adopted, and never for a stopped one;
- only for a wake request (not a follow-up, which may be the TV and then ends `[IGNORE]`; not
  a weak wake in a busy room, not a session that a local model judged was meant for her in
  a build that has the wake-free listener), never for a test session, in call mode or while the speaker is
  muted (nothing is said or posted);
- never when the fast tier did not run or gave no line: the relay invents no generic line.

It is queued under the request's own order number, so it never talks over an earlier reply,
and he can talk over it like over any reply. After it is spoken the follow window opens as
after any spoken line (`.follow`), so he can say the next thing; a second request that arrives
while the first run works is a run of its own (up to the 4 parallel runs), and the first
run's reply is spoken, in request order, when it lands. A line costs the fast tier about ten
more tokens before it decides. `IRIS_BRIDGE_LINE=0` turns it off, and the prompt then has no
paragraph asking for it.
