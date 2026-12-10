# The fast tier and the warm session

## The fast tier

Between the local commands and Hermes sits a small model: `qwen3.8-27b` by default
(`IRIS_FAST_MODEL`), on a model server of the owner's own (`IRIS_FAST_URL`, default
`http://127.0.0.1:8099/v1/chat/completions`, the OpenAI chat completions shape,
streamed). Every fresh request the local commands do not take goes to it first (`FastTier`
in the relay): it gets a short prompt (who she is, the time now, the names the recogniser
mangles, the four routes, the weather report when the request mentions the weather), the
same recent conversation Hermes gets, and the request. Its reply starts with one header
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

### Repair with context

The model repairs better when it knows what he is likely to say. Each call carries a
reference block (`iris_repair.py`) at the very end of the system prompt, after the fixed text
and the weather line, apart from the transcript, which stays the user message alone. It is
last because it is the one part that changes from request to request: everything before it is
the same text and stays covered by the model server's prompt cache. The block opens with a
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
path's play, play by name or artist, pause, resume, skip and volume commands, the time and
the date, and setting, checking or cancelling a timer) runs locally instead of on Hermes:
"Leave from a chelsea", repaired to "Play music by Chelsea", plays the artist on Soloist in
about a second, logged as `fast: repair is a local command (play_artist)`. No other local
command runs from a repair. If the local command declines (nothing found), Hermes gets the
repair as usual.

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
`fast: drop refused (short)`, `fast: route hermes (header not understood)`,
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
`max_tokens: 1`, `reasoning_effort: "none"` and the single message "ping", 10 s to
answer, through the same `http.client` code as every fast request. The first one goes out
soon after the relay starts. Only a failure is logged (`fast: keepalive failed:
<exception name>`, at most once per interval), and a keepalive never turns the tier off:
only a real request that fails does.

The weather comes from Open-Meteo (no key) for `IRIS_WEATHER_LATLON` ("latitude,longitude"
of his place, named by `IRIS_PLACE`): the temperature and sky now, today's and tomorrow's
high, low and rain chance, fetched (3 s) only when the request holds a weather word.
Without the variable, or when the fetch fails, the prompt says there is no report and a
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

The held run has a Hermes session of its own and his raw transcript, exactly the body a
normal run for the request gets. While it is held the relay reads its event stream into a
buffer and does nothing with it: no speech, no clip, no Matrix post, no history entry, no
approval prompt or yes/no question and no follow window. Then:

| The fast tier | The held run | Latency `spec` |
|---|---|---|
| answers (its reply is spoken) | stopped | `stopped` |
| routes to `=> drop` (a wake session's drop is refused, so this is a safeguard) | stopped | none (nothing is answered) |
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
it is not [a weak wake in a busy room](#a-weak-wake-in-a-busy-room); `IRIS_WARM_SESSION`
is not `1` and `IRIS_MEMORY_URL` is empty (those paths keep working as they are); and a
slot of the 4 parallel runs is free. A held run holds a slot, so a request that arrives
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

Off by default (`IRIS_WARM_SESSION` unset): every voice request starts a new Hermes session
`iris-voice-<ms>`, so the gateway rebuilds its prompt and reads about 11,000 tokens again each
time. With `IRIS_WARM_SESSION=1`, new requests share one session,
`iris-voice-desk-<ms of its start>`. The switch stays off until the warm mode has been measured
at real desk gaps: it saves the rebuild only when the next request comes soon enough for
Hermes's prompt cache to still hold, which has not been measured yet.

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

Every voice run also carries `model_options.reasoning.effort` (`IRIS_VOICE_REASONING`, default
`low`; empty sends nothing), a separate switch from the warm session. Hermes's
`agent.reasoning_overrides` in `~/.hermes/config.yaml` already maps the Sonnet, Opus and Haiku
5.5 models to `low`, and the API server applies it to `/v1/runs` when the body names no effort,
so the setting is a guarantee that does not depend on that file.

With only `IRIS_WARM_SESSION` unset or not `1` (and the memory pre-fetch at its default, off), a
request body is what the relay sent before the warm session: a session of its own, the recent
conversation as `conversation_history`, the changing notes in the instructions and nothing in
the input but his words (plus `model_options` while the reasoning switch is on).
