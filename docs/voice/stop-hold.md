# Stop and hold

Saying "stop" ends what she started: every Hermes run, queued sentence, bridge line, open
approval and background job of the voice requests in flight, and nothing else happens.
Saying "wait" or "hold on" only pauses her reply, which "go on" speaks from the sentence she
was cut in. This page is the relay's half of the contract with `iris-listen`; the
listener's half (which utterances become a `.barge`, and when it checks) is in
[wake.md](wake.md) and [data-flow.md](data-flow.md#the-spool-directory).

## The words

One list per kind, in `iris_intents.py` (`STOP_PHRASES`, `HOLD_PHRASES`, `RESUME_PHRASES`,
`barge_phrase`), the same words the listener uses. A phrase counts only as the whole
utterance, after dropping a leading "hey", "hi", "ok", "okay", "so", "um", "uh", "hmm", her
names ("iris", "friday") and a trailing "please" or her name; said twice ("stop stop") it is the same
phrase. Punctuation and apostrophes are dropped first, so "iris's" becomes "iriss": it is not her
name and is not stripped (a phrase around it matches nothing).

| Kind | Whole utterance is one of |
|---|---|
| stop | stop, stop it, stop that, stop talking, cancel, cancel it, cancel that, never mind, nevermind, forget it, forget that, enough, that's enough, shut up, be quiet, quiet |
| hold | wait, wait a sec, wait a second, wait a minute, hold on, hold up, one sec, one second, just a sec, just a second, hang on, pause |
| resume | go on, continue, carry on, go ahead, resume, keep going, ok go on, okay go on, yes go on, you can continue, please continue |

A phrase with an object ("stop the music", "cancel the timer") is the command it names. A stop
phrase that only leads a longer utterance ("stop, play some jazz instead") is a stop for the
listener, which writes `stop` into `.barge` and still spools the utterance; the relay acts on the
file, and the session is then handled as any session is. A hold phrase that leads a longer
utterance is a plain barge-in (`name`). A session that is only a phrase is consumed by the relay
too (below). While she is silent and the room is busy, the listener takes a bare stop or hold
phrase only with her name: "Iris, stop". While she speaks, no name is needed.

The listener has its own switch for all of this (`STOP_HOLD`, see
[config/iris-listen.md](config/iris-listen.md)); it and the relay's `IRIS_STOP_HOLD` go on and off
together, and the relay is deployed first: a relay that reads `.barge` words with a listener that
only writes empty files behaves as before, the other way round a `stop` word would be read as a
plain barge-in.

## `.barge`

`SPOOL/.barge` holds one word: `stop`, `hold` or `name`. An empty file, an unknown word or an
unreadable file is `name`, today's barge-in, so an older listener keeps working. The relay
takes the file by renaming it away first (a word the listener writes meanwhile is never lost,
and only one of the speaker and the serve loop gets it), reads it and acts:

- While she speaks, the speaker takes it (checked every 0.1 s, and before each item starts).
- While she is silent, the serve loop takes it on every pass (`Relay.check_barge`). The listener
  writes it then too, while `.pending` exists.
- `name` is the plain barge-in, but provisional. The listener writes it from the first partial,
  and `stop` or `hold` follows about half a second later, when the whole utterance is known. So
  the audio stops and the rest of the reply is paused like a hold, but the request is not
  released for `IRIS_BARGE_SETTLE_S` (1.5 s). A `stop` in that time cancels the request, a
  `hold` keeps the pause (a real hold from then on), and a new session or the timeout drops the
  rest and posts `Iris (interrupted)`, as a barge-in always did. Nothing is cancelled by a
  `name` itself. With no request in flight it is today's barge-in at once.
- A `.barge` only acts on the requests that began at or before the file's modification time: a
  session taken after the stop was said is not the one he stopped. The serve loop also checks
  `.barge` before it takes a session file.
- With `IRIS_STOP_HOLD=0` every `.barge` counts as `name`, and a stop or hold phrase in a
  session is handled as before.

A wake or follow session that is a stop, hold or resume phrase and nothing else (`Relay.barge_session`) does
the same as the file, before any other handling. It is consumed: no Hermes run, no `You:`
post. A bare "stop" while no request is being worked on and nothing of hers is being said is
not consumed, so the music and lamp focus rules in [fast-path.md](fast-path.md#follow-ups-and-focus)
apply as before. A request a local command took ("what time is it") counts as in flight only while she
speaks.

## Stop

Every voice request in flight is cancelled, except the stop session itself (`Relay.cancel_locked`).
The registry (`Relay.requests`, one `Flight` per `.pending` token, kept after the token is released for as long as one of its runs is going) finds what each started in
the relay's own state, so nothing is kept twice:

| What | Cancelled by |
|---|---|
| Hermes runs, adopted and fast-tier answers | the run entries of `Relay.runs` for the request: `POST /v1/runs/<id>/stop` for a Hermes run |
| a held parallel run | claimed as stopped and `HeldRun.stop`; the fast tier's later decision finds the request cancelled and starts nothing |
| a run whose POST is not sent yet | `send_launch` sees the cancelled request and sends nothing (or stops the run when the POST was already out) |
| queued sentences, kept (held) sentences, the bridge line, text still arriving | `Voice.cancel` drops the queue; the request's `RunWatcher` and streams are cut (`RunWatcher.cancel`), its bridge timer stopped |
| the audio now playing | the speaker stops it (`Voice._silenced`) |
| an open approval or question | the question is closed; an approval is answered "no" at the gateway, silently |
| background helper jobs | `bg_task.py cancel JOB_ID` for each running job whose record names one of the request's Hermes sessions and that started after the request did; the sessions are kept on the request when its run is registered, so a job is still found after the run ended and she is saying "Started it" |
| a "yes" in its veto window | a stop or hold counts as the no those words always were: the confirm is closed and nothing runs |
| `.pending` | the request's token is released |
| a request waiting for a slot | removed from the queue |

Then exactly one `Iris (stopped)` goes to the voice notes room. Nothing is said, no follow window
opens, and what the stopped run reports when it ends is neither said, posted nor remembered
(`finish_run` checks the request). A request that has no `.pending` token (a phone run, a
Matrix-origin run, a test session) is never touched. What a run already did (a message sent,
a lamp switched) is not undone.

### What the stop really kills

Checked against the installed Hermes on 2026-12-15 (gateway source and live probes, runs in
sessions named `rt-stop-probe-*`):

- `POST /v1/runs/<id>/stop` (`gateway/platforms/api_server_runs.py`, `_handle_stop_run`) calls
  `request_hard_interrupt` on the run's agent and then reaps the background processes the run's
  turn registered. The hard interrupt sets the interrupt flag for the agent's tool threads;
  the terminal tool polls it while a foreground command runs
  (`terminal_backends/environment.py`, `_wait_for_process`) and kills the command's whole process
  group and its scope (`terminal_backends/local.py`, `_kill_process`). An MCP call is cancelled
  the same way (the wait loop of Hermes's MCP runtime checks the same flag).
- Probe 1: a run asked to run `sleep 40 && touch <marker>` in the terminal; the stop was sent
  3 s after `tool.started`. One second later neither the `bash` wrapper nor the `sleep` was
  alive, at 2, 3, 6, 11, 21, 41 and 61 s there was still none, the marker file never appeared,
  and the run ended as `cancelled`.
- A background helper (`bg_task.py`) is not part of the run: it lives in its own systemd scope
  so a gateway restart does not kill it, and the stop of the run does not reach it. That is why
  the relay cancels the jobs itself (probe 2: a helper running `sleep 150` in its scope;
  the relay's `cancel_jobs` ran `bg_task.py cancel`, and the scope and the process were gone
  afterwards and the record said `cancelled`).
- Limits: an MCP server's own work is cancelled at the client, which the server may or may not
  honour; a process a command detached on purpose (`setsid`, a double fork) that left the
  command's scope is not reached by the run's stop; a helper started with no `HERMES_SESSION_ID`
  (a shell, not the terminal tool) has no session in its record and is not found.

### Background jobs: the link

`bg_task.py start` writes `session` into the job record: the value of `HERMES_SESSION_ID`,
which Hermes sets in the environment of every command its terminal tool runs (probe: a run in
session `rt-stop-probe-...` printed exactly that id). The relay already knows the session of
every run it started, so the link needs no cooperation from the model (a request id the
skill instructions told Hermes to forward would depend on the model remembering it). The warm
desk session is shared by successive requests, so the job also has to have started at or after
the request's own start (`started_ts`): a job of an earlier, finished request in the same
session is left running. The jobs are looked for twice, 2 s apart, because a job may be started just as the stop
lands.

## Hold

"Wait" pauses the reply of every voice request in flight; the work underneath goes on
(`Relay.hold_locked`).

- Speaking: the audio stops at once. The sentence she was cut in is kept from its start, then the
  queued sentences, then whatever still streams in (`Voice.pause`). Her audio made ahead for
  them is thrown away.
- Silent (the request is still working): the requests are marked paused, and their reply is
  buffered when it arrives instead of spoken.
- The follow window opens, so a resume phrase needs no wake word, and it is opened again every
  4 s while a reply is held (the listener's window is shorter than the hold), so "go on" works
  at any time inside `IRIS_HOLD_RESUME_S`. While held, the run's slow notice, "on it" and
  progress clips are not said, and its `Iris: ...` post waits: it is posted on resume, or the
  held text takes its place, so the room never gets the same reply twice. A bridge line is dropped, not
  held. An approval question is still asked.
- Resume (within `IRIS_HOLD_RESUME_S`, default 20) speaks what was kept from the cut sentence on,
  in order. A resume phrase when nothing is held is an ordinary request.
- A stop while held cancels everything, the held reply too.
- Any other request (a wake or follow session that is not a yes or no), or the timeout, drops the
  held reply silently, cuts its stream, releases `.pending` and posts
  `Iris (held): <what was kept>` to the voice notes room. The run itself goes on, and its whole
  reply is posted when it ends, as always.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_STOP_HOLD` | unset (on) | `0` turns this page off: every `.barge` is a plain barge-in and stop and hold phrases are handled as before. |
| `IRIS_HOLD_RESUME_S` | `20` | Seconds a held reply is kept for a resume phrase. A value that is no positive number gets the default. |
| `IRIS_BARGE_SETTLE_S` | `1.5` | Seconds a plain barge-in stays provisional (see `.barge`). A value that is no positive number gets the default. |

Both are listed with the other relay variables in [config/iris-voice-relay.md](config/iris-voice-relay.md).

## Tests

`services/iris-voice-relay/tests/test_stop_hold.py` drives the real relay with a fake Hermes: stop
while silent, speaking, in an approval, with a held run, with an adopted run, with two requests,
with a bridge line, with a background job, before the POST is sent, as a session phrase; hold
while speaking and while silent, resume, the timeout, a new request, a stop while held; the legacy
barge; the focus rules; `IRIS_STOP_HOLD=0`. The scenario recordings are in
`libs/iris-scenarios`. See [development.md](development.md).
