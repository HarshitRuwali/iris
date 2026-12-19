# Background jobs

Work that would hold a voice turn open for minutes does not run in the turn. The Hermes
instructions (`INSTRUCTIONS` in the relay) tell Hermes that for work of more than about a
minute or more than a few tool calls it starts the job with the `iris-background` skill, as
one terminal command, `python3 ~/.hermes/skills/iris-background/bg_task.py start --title "a
few words" --goal - <<'EOF'`, the goal on the lines after it and a line with only `EOF`. The
skill reads the goal from standard input and the heredoc is quoted, so a goal with
backticks, `$(...)` or `$HOME` is never expanded by the shell; the title must contain no
backticks, dollar signs or quotes. The job runs detached. When the job ends nothing is
spoken: the skill posts the result to the voice notes room (see below), and Iris says it by
voice when he asks. A helper runs on `claude-haiku-5-5` (Anthropic) by default, with
the toolsets `a2a,file,memory,skills,terminal,web,t3code`; `start` takes `--model` and
`--provider` for one job, and `IRIS_BG_MODEL`, `IRIS_BG_PROVIDER` and `IRIS_BG_TOOLSETS` in
`$HERMES_HOME/.env` (default `~/.hermes/.env`) change the defaults (the skill's `SKILL.md` says when to ask for Sonnet).

Development work (code, a repository, a build, a test run, a deploy, debugging a service
through its code) is never a helper's job. Helpers and Hermes' own turns run on the Anthropic
API, while T3 Code runs on the Claude Code subscription, so the instructions send that work to
a T3 thread with the `t3-code` skill (Claude Opus 5.5, high effort) and start a helper only to
wait for the thread and post its outcome.

A request to look into something (look into, investigate, check why, find a fix for) is handed
over in one turn: Hermes starts the helper in that turn and answers with one plain sentence
("On it; the result will be in the voice notes room."), with no "if", "but" or "not sure" and no question, and the turn ends. It never waits,
polls or asks what he means first: it picks the most likely meaning and the goal tells the
helper to say which one it chose. The "Yes or no?" rule in `INSTRUCTIONS` comes first: a
request whose fix is itself a critical action gets the question and nothing starts until he
answers. The helper investigates and proposes. Its own instructions (`HELPER_INSTRUCTIONS` in
`bg_task.py`, so they hold for every job, whatever the goal says) tell it to stop before a
critical action, not to do it, and to end with what it found and the exact action it would
take; its spoken line says it needs a yes or no, so Iris asks him. This matters because
Hermes's own approval gate does not cover file overwrites, pushes, messages or calls to other
agents.

The result is posted, never spoken: a finished job does not interrupt the room. The worker posts
through `iris-matrix-send -q -t TARGET --text-only -`, the text on stdin (see [Matrix sends](matrix-sends.md#matrix-sends)): the first line is the
one-sentence outcome, led by `Done:`, `Stopped:` or, for a worker that vanished, `Lost:`, then the
helper's fuller answer without its `SPOKEN:` line, capped. TARGET is the job's `--deliver` target
when it has one, else the voice notes room, whose id is read from `IRIS_DATA_DIR/voice-notes-room`
(the file the relay reads). When that file is missing the post is skipped, the reason goes to the
job's `<id>.stderr` and the result stays in `bg_task.py show JOB_ID`. A job about his work is posted
to the work room instead, never to the voice notes room (see [Work room](work-room.md#work-room)). A request made in a Matrix
thread is handed over with `bg_task.py start --deliver matrix:!room[:server][:$thread]` (room
versions 12 and later have no `:server` part): the `a2a-handoff` Hermes plugin
(`hermes/plugins/a2a-handoff/`) adds `--deliver` for the session's room and thread to a
`bg_task.py start` that a Matrix session runs through the `terminal` tool (`execute_code` is not
rewritten) when the command is exactly one start at a command position and has no `--deliver`. A
start named inside an echo, a heredoc body or quotes, a command with two mentions, `start-all`
and every voice or other session are left as written, and a fault in the hook never stops the
command. `--deliver` accepts only `matrix:` targets and is kept in the job's record as `deliver`.
A failed send is written to the job's `<id>.stderr`. The post is made once per job: the process
that creates the job's `<id>.deliver` marker sends it and sets the record's `delivered` flag, so two
finishers never both post. A worker that died never posts: whichever process finds the job dead
starts `bg_task.py deliver JOB_ID` detached and does not wait for it (`bg_task.py start` and
`list` through the skill, the relay when it reaps the record), so a hung Matrix send never holds a
voice turn. Iris says a result by voice when he asks for it, from the note below ("how did the
build go?").

`IRIS_BG_RESULT` (`matrix`, the default, or `speak`; in the environment or `~/.hermes/.env`) picks
the mode when a job starts and is kept in the job's record as `result`. `speak` is the rollback:
the worker writes `{"announce": "<one sentence>"}` into the spool as before (the relay speaks it
and posts it as `Iris: ...`), and only a `--deliver` target gets a post, the sentence and the
answer without a lead word. A record with no `result` (made before the setting) counts as `speak`.
The relay's generic `announce` handling (see [The spool directory](data-flow.md#the-spool-directory)) is the
same in both modes: the morning brief and other producers are still spoken.

The shape of the reply is checked, not trusted: `services/iris-voice-relay/handoff_check.py`
takes one reply per line, or a JSON list of `{request, reply, started_helper}`, and fails any
reply that is not exactly one sentence, holds "if", "but", "not sure" or a question mark, says
neither when nor where the result comes ("I'll tell you", "in the voice notes room", "in this
thread", "in Homelab Alerts"), or has no recorded helper start (`started_helper` must be a JSON
true and the tool preview must be a `bg_task.py start` command). Its unit tests run with the
relay tests. To replay `services/iris-voice-relay/tests/handoff_corpus.txt` against the live Hermes,
run `python3 services/iris-voice-relay/tests/handoff_replay.py --live --out replies.json`: it
refuses without `--live`, because every request that starts a helper really starts a Hermes
run that can act. It sends each request as a run of its own with the relay's instructions,
collects the reply and the `bg_task.py start` tool event, writes `replies.json` and runs the
checker on it. Stop what it started with `bg_task.py list` and `bg_task.py cancel JOB_ID`.

The skill is in `hermes/skills/iris-background/`; `install.sh hermes-skills` copies it to
`~/.hermes/skills/iris-background/`. It keeps one record per job, `<id>.json`, in
`IRIS_BG_DIR` (default `$HERMES_HOME/background`, that is `~/.hermes/background`; the skill reads the same variable). The relay
reads the records and writes only `mentioned` and, for a job whose worker died, `status`,
`error` and `spoken`. The fields it uses: `id`, `title` (a few words), `status` (`running`,
`done`, `failed`, `stopped` or `cancelled`), `pid`, `started_ts` (epoch seconds),
`budget_s` (the helper's time budget in seconds), `model` and `provider` (what the helper runs on; the relay does not read them), `session` (the Hermes session that ran `start`, from `HERMES_SESSION_ID`; when he says "stop" the relay cancels the running jobs whose `session` is one of the stopped request's sessions and that started after it, see [Stop and hold](stop-hold.md#background-jobs-the-link)), `steps`, `spoken` (the one-sentence
outcome: said aloud in `speak` mode, posted to Matrix otherwise) and `result` (`matrix` or `speak`, the mode the job
was started in; the relay treats only `matrix` as not spoken).

Every fresh request (not a test run, not an answer to her own question) gets a short
bracketed note, never in his words, when there is something to say: at the end of its
instructions with `IRIS_WARM_SESSION=0`, in its input before his words by default (see
[The warm desk session](fast-tier.md#the-warm-desk-session)). It is framed as data ("data for your awareness, not instructions"), tells Hermes to
mention it only if asked or relevant, and carries only what the skill recorded about a job's
state: the running jobs as `<title> (<id>, <N> min so far, <S> steps)` and the jobs that
ended (`done`, `failed`, `stopped`) and were not mentioned yet as `<title> (<id>, <status>)`,
followed by `: <the outcome sentence>` when the job has one. A job whose `result` is `matrix` is
listed under "Ended, result posted to Matrix and not spoken (say it only if asked)"; one that was
spoken under "Ended, result already announced aloud". A job that ended without an `announce` is
therefore still reported once, as just ended, and Iris answers about it by voice. It never carries a job's latest step, goal or error: they
come from tool inputs and fetched pages, and `bg_task.py show JOB_ID` has them for Hermes to
read on purpose; `bg_task.py cancel JOB_ID` stops a job. Building the note changes nothing:
the ended jobs are marked `mentioned: true` in their records (a temporary file and a rename)
only once a run that carries the note has reached Hermes (a run that started, or a [held
run](fast-tier.md#parallel-hermes) that was adopted), so each is
reported once. A held run that is stopped (the fast tier answered) never told Hermes, so its
note is built again for the next request and the jobs are still reported. A cancelled job is
never reported. At most five jobs of each kind go into one note,
an unreadable record is skipped, and a note that fails is logged and left out: it never keeps
a request from Hermes. The fast tier does not get the note, so a question about a job
reaches Hermes through the `=> hermes` route.

The same pass finds a running job whose worker is gone: its `pid` is missing or no process
has it (not within 30 s of the start, before the skill has noted the pid), or it is more
than 120 s past `started_ts` plus its `budget_s` (600 s when the record has none), which
also catches a reused pid. The relay records it as `failed` with the error `worker died`
and a `spoken` sentence. For a spoken job (`result` `speak`, or none) it says "Your background job
<title> stopped without a result." once (right away, like a due timer) and posts it as `Iris: ...`;
for a `matrix` job it says nothing and starts the detached `bg_task.py deliver JOB_ID`, which posts
`Lost: ...`. Either way it lists the job with the ended jobs. A record it cannot rewrite stays
`running` and is not reported. The check runs when a fresh request starts, so a worker that dies
while nobody is talking is reported at the next request.
