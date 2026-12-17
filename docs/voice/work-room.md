# Work room

Anything from work may be spoken, but it never lands in the personal voice notes room. Work
means a T3 project on a work environment (the `t3-digest` job flags those projects
`work: true` in `~/.local/share/iris/context/t3-digest.json`) and, once it is added, the Google
`work` account that `hermes/jobs/iris-mail` reads. Such a session is posted to a separate
private room, "Iris · Work".

**The mark.** A session is work when any of three signs fires. They only ever add the mark;
nothing removes it, and a session with none of them is personal.

1. *The header.* Hermes starts a reply that holds work content with a first line holding only
   `=> work`, the same header shape the fast tier uses for its routes. The rule is in
   `INSTRUCTIONS` in the relay, which every voice run reads, and repeated in the skills that
   produce work content on master (`hermes/skills/t3-code/SKILL.md`,
   `hermes/skills/iris-mail/SKILL.md`, `hermes/skills/iris-google/SKILL.md`, `hermes/skills/t3-status/SKILL.md`). The relay fails closed on near-misses: any line that starts with
   `=>` (after blanks, quotes, backticks, `*`, `_` or a `>` quote mark) and whose first word
   after the arrow is `work` marks the reply, whatever follows (`=> work.`,
   `=> work The build failed.`, `**=> work**`, `"=> work"`). The line is read wherever it
   stands in the reply and is never spoken, posted or remembered. `=> worker` is not the
   mark. The header is for voice turns: a Matrix reply must not carry it.
2. *Words.* A work term in the owner's request or in the reply. The terms are
   `~/.local/share/iris/context/work-terms.json`, written by the t3-digest job (`hermes/jobs/t3-digest/`), and the owner's
   site file (below):

   ```json
   {"generated_at": "2026-11-26T11:55:09Z", "terms": ["acmecorp", "acme corp", "billing api"]}
   ```

   The site file is the safety net for when the generated file is missing or bad. Its path is
   `$IRIS_SITE_WORK_TERMS` when set, else `${XDG_CONFIG_HOME:-~/.config}/iris/work-terms`. It is
   plain text with one term per line; blank lines and lines starting with `#` are ignored and
   whitespace around a term is stripped. Each line is a term that always counts as work and
   also the label of a T3 environment that is always work (the work-mark plugin and
   `t3-digest` read the same file). No term is built into the code, so with no file the
   always-work list is empty. A site term takes the same normalisation and whole-word match
   as the others, and the five-character minimum applies to it in the relay, the notifier and the
   background helper as it does to the generated terms.

   Text and terms are normalised (lower case, hyphens and underscores as spaces, runs of
   spaces as one) and a term matches as whole words or a whole phrase. A term shorter than
   five characters after normalising is ignored. The relay reads the file again when its
   modification time changes. A missing or unreadable file is logged once
   (`work terms file missing: only the site terms apply`) and only the site terms
   apply; an unreadable site file is logged once too (`site work terms file unreadable:
   treated as missing`); the journal never holds the words matched.
3. *Tool use.* The `work-mark` Hermes plugin (`hermes/plugins/work-mark/`, installed by
   `deploy/voice/install.sh hermes-plugins`, enabled with `hermes plugins enable work-mark` and a gateway
   restart) writes an empty marker file `~/.local/share/iris/work-runs/<session id>` when a
   run makes a tool call whose arguments carry the environment id of a work T3 environment
   (or a key naming an environment whose value is a work environment's label), or a
   `terminal`, `execute_code` or `process_manage` call running `iris-mail` with
   `--account work` or `--account all`. A T3 environment is work when `t3-digest.json` flags
   its label `work: true` or its label is a line of the site file (read on every call). Its id comes from the digest when
   the digest carries one (`environmentId` on the environment), and from the plugin's own
   record of every `t3_environment_links` result (the ids of the work environments, in
   `~/.local/share/iris/work-environments.json`). The plugin only observes: it never blocks a
   call or asks for approval.

   Hermes gives a plugin hook the session id (`session_id`, which for an API run is also the
   `task_id`), not the relay's run id, so the marker is named after the Hermes session id the
   relay posted in `/v1/runs`. `Relay.finish_run` treats a session with a marker as work and
   deletes the marker, unless another run of the same session is still in flight (it keeps the
   marker for that run). Every call refreshes the marker's time, and a marker not touched for
   an hour belongs to a run that died and is ignored and deleted. A session reused by several
   runs can, at worst, mark a later reply as work.

**The routing.** The decision is `Relay.work_decision`. When a Hermes run ends as work,
`Relay.finish_run` posts his words ("You:", with the recording) and her reply (without the
header) to the room in `~/.local/share/iris/work-room` (one line, the room id; read on each
post, so a room made while the relay runs is used from the next post). The same session is
never posted to the voice notes room. With no work-room file, an empty one, or one that names
the voice notes room, the session is posted nowhere, and the journal says
`work post dropped: no work room`. Spoken output is the same either way. The same decision
covers the other posts a Hermes run makes:

- the tool-approval prompt (`Iris (approval needed): ...`) goes to the work room, or nowhere,
  when the run is work so far (the header streamed in so far, a work term in his request or in
  the approval text, or a marker: the plugin writes it before the approval is asked);
- an `[IGNORE]` reply that is still answered (after a bare wake or a clip) posts his words and
  "Sorry, I didn't catch that." to the work room when the session is work, and an `[IGNORE]`
  otherwise posts nothing, as before;
- the spoken notice for a reply over three sentences says "The rest is in the work room." for
  a work reply when the work room exists, and nothing when it does not (the rest is posted
  nowhere). The notice is spoken while the reply streams in, so it reflects the signs known
  by then; the final text decides where the post goes.

A session with no sign goes to the voice notes room as before, and so does every post that is
not a Hermes reply (barge-in note, local commands, timers, the mic notice).

**The history.** The history handed to the fast tier leaves out the work exchanges, so the
fast tier cannot answer a follow-up about them itself (its answers are posted to the voice
notes room). Such a follow-up goes to Hermes, which gets the whole history and marks its reply.

**Making the room.** `deploy/hermes/make-work-room.py` is a dry run by default (`--dry-run`
says so explicitly); `--apply` creates the private, encrypted room "Iris · Work" as @iris with
only the owner invited (the first `MATRIX_ALLOWED_USERS` entry, or `--invite`) and writes the
id to `~/.local/share/iris/work-room`, mode 0600. It refuses to replace an existing id file
without `--force`, and never writes the voice notes room's id. It does not ask the gateway:
the gateway's outbox socket (see [Matrix sends](matrix-sends.md#matrix-sends)) only sends, and the Matrix
adapter's `create_room` is not reachable from outside the gateway process and does not turn
encryption on. So it makes the same single `createRoom` request as
`deploy/voice/create-voice-notes-room.py`, as @iris, with the encryption event in the room's
initial state; it reads the homeserver, user and token from the Hermes env file in its own
process and never prints the token. Accept the invite from the owner's Matrix client. Do not
add the room to `MATRIX_ALLOWED_ROOMS` or `MATRIX_FREE_RESPONSE_ROOMS`: Iris only posts there.
No restart is needed.

The alternative is to make "Iris · Work" in Element, invite @iris and wait for it to join,
then run `deploy/hermes/make-work-room.py --adopt --apply`. It finds the joined room of that
name (exactly one), checks that it is end-to-end encrypted and that nobody but @iris and the
invited user has joined, and writes the id file. Without `--apply` it only says what it would
write.

**Background jobs.** A finished background job's result is sent to the owner channel (or, for a job about his work, posted to the work room; see [Background
jobs](background-jobs.md#background-jobs)), so a job about the owner's work goes to the work room, never to the voice notes
room. Hermes passes `--work` to `bg_task.py start` for a job about work, and `start` keeps it in the
record as `work`. A job is also work, flag or not, when its title, goal or answer carries the same
signs the relay reads: a header line whose first word after `=>` is `work` and a term of
`context/work-terms.json` or of the site file. The rules live in `services/iris-voice-relay/iris_work.py`,
which the relay and `bg_task.py` both load, and `install.sh relay` and `install.sh hermes-skills` copy into both places. The target is
`matrix:` plus the id in the work-room file. When that file is missing, empty or names the voice notes
room, nothing is posted: the reason goes to the job's `<id>.stderr` and the result stays in
`bg_task.py show JOB_ID`, and the voice notes room is never used instead. A work job's `--deliver`
target counts unless it is the voice notes room (or a thread of it), which is ignored. A work header
line is removed from the posted answer. The decision is made when the result is posted, so an answer
that names work counts. With `IRIS_BG_RESULT=speak` the spoken ending is unchanged and a post is made
only for a `--deliver` target that is not the voice notes room.

**Known limits.** The signs are a backstop, not a proof: a work reply that has no header,
no term in the words and used no work tool the plugin recognises (for example work content
the model recalls from the conversation history) goes to the voice notes room. A personal
reply that mentions a term goes to the work room: the safe side. The marker is keyed by the
Hermes session, so a context compression that gives the session a new id mid-run would miss
it (the header and the words still apply). `iris-mail` has no `--account` flag yet; the
plugin matches the flag the work account will use. The relay does not read the marker's
content. A background job's result is decided by `bg_task.py` with the same header and term rules
and no tool marker (see "Background jobs" above); an `announce` takes its own path and does not go
through this decision.
