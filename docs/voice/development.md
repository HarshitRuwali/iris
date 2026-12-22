# Development

## Running the tests

`tests/run-tests.sh python` runs every Python test in the repository and
`tests/run-tests.sh shell` every repo-level check; CI runs the same two commands. They run
several tests at a time (`-j N`, `IRIS_TEST_JOBS`; `-j 1` for one at a time) and print the
results in a fixed order. Each test also runs alone as `python3 -I <file>`. The naming rules and
the runner's options are in `tests/README.md`.
`cargo test --workspace` runs the Rust tests, among them the black-box scenarios of the relay
([The relay scenarios](#the-relay-scenarios)).
The Rust crates also hold `proptest` property tests, each stating the rule a fixed bug broke over
generated input; `tests/bug-properties/rust.tsv` lists them by the commit they cover, and
`tests/README.md` describes the ledger. A failing property writes its input to the crate's
`proptest-regressions/` folder, which is committed.

## The relay's tests

All under `services/iris-voice-relay/tests/`:

| Test | Covers |
|---|---|
| `test_yes_no.py` | the yes/no classifier |
| `test_threads.py` | the background threads survive failures |
| `test_intents.py` | the local fast path |
| `test_basic_mode.py` | the hybrid-mode rules (origins, arming, the question queue, history, what reaches the room) |
| `test_listener_intent.py` | the listener's `intent` and `early` keys (dispatch, the checks that ignore an intent, drift logging, the `early=yes` tag) |
| `test_fast.py` | the fast tier (answers, the route header and its repair rule, the lookup lane and its fallbacks, queued requests, drops and their guards, escalation, failures and the breaker, the weather report, the off switch; the model and Hermes are stubbed) |
| `test_streaming.py` | speaking a reply as it streams in (sentence order, the sentence limit, `[IGNORE]`, the `iris-tts` socket and its fallback, synthesising ahead, barge-in, the history cut, the slow-run notices and the `latency:` lines); Hermes, the synthesiser and the player are stubbed |
| `test_latency.py` | the `iris-latency` report (made-up journal lines, no journalctl) |
| `test_spotify_search.py` | how the track search picks a result (an exact title over Spotify's first hit, artists, errors; made-up results, no network) |
| `test_parallel.py` | the held Hermes run (adopted, stopped or restarted by the fast tier's decision, with a fake Hermes) and the weak wake in a busy room |
| `test_warm_held.py` | the warm desk session with the held run (adopted as the desk's turn, stopped so the desk is rolled over, a restart in a new desk session, a request that arrives while a held run holds the desk, exchanges that came while the fast tier decided, failed and slow starts) |
| `test_bridge.py` | the bridge line (the header and its checks, which lines are refused, once after the delay, not when the reply came first or for a held run, a follow-up, call mode, a muted speaker or a refused line, the follow window after it, a second request while the first works) |
| `test_stop_hold.py` | stop and hold (`.barge` words, stop while silent, speaking, in an approval, with a held run, two requests, a bridge line and a background job; hold, resume, the timeout and a new request; the legacy barge and the focus rules; with a fake Hermes) |
| `test_duck_pending.py` | the `.duck` volume commands and the `.pending` claim |
| `test_speaker_hw.py` | the hardware-speaker reader `iris_speaker.py` (a bogus-dB card with its PCM at 0 is silent, the same card with the soft-mixer rule and PCM 40 is audible, a switch that is off is silent, every way the card cannot be read is unknown, a hung mixer call is bounded, the verdict and its fix lines); `wpctl` and `libasound` are fakes |
| `test_speaker_muted.py` | a spoken reply while the speaker is muted or turned down, or silent in the card's hardware (the `wpctl` check and the stubbed hardware reading: parsing, failing open, the 10 s cache) reaches the room once with the `(speaker muted) ` note (a local reply, a Hermes reply, an announcement, a timer, a line nothing posts, a streamed reply); nothing extra when audible or in a test session; `wpctl` and the poster are stubbed |
| `test_announce.py` | what other programs hand the relay through the spool (announcements, the mic notice, the listener's `bare` and `heard_ms` keys) |
| `test_background.py` | the background-job note (the data framing, workers that died, the long-work instruction) |
| `test_work_room.py` | the work mark (the header and its near-misses, the work terms, the plugin's marker files) and its routing (the work room, no work room, a personal session, approvals, `[IGNORE]`, the "rest is in" notice, the fast tier's history; the real poster runs with a recording stand-in for `iris-matrix-send`) |
| `test_compound.py` | commands said together in one request (his words posted once, the parts in order, a declined part alone to Hermes with a note of what ran) |
| `test_failures.py` | failures said once and by their kind (a refused approval answer, the gateway line against the plain one, a hand-over that raises, a failed synthesis leaving no file, misplaced docstrings) |
| `test_name_gate.py` | the voiceprint gate's name rule: a table over where her name stands, a local command, the room, the score and the scorer; the log reason, the busy hold, the switch, the matcher running once; the owner-only rule: each mode against presence, the allowed commands, a drop that holds nothing, a TV follow-up while away |
| `test_lock_io.py` | nothing that can block runs under the relay lock (see [The relay lock](#the-relay-lock)): a slow gateway, a stop in the gap, a failed POST, the parallel limit, an approval answered twice, and a record of every gateway call, process start and job-file read with whether the lock was held |

### Property tests

Each fixed relay bug is also a property: a test that states the rule the bug broke and checks it
over generated inputs, with a fixed seed so CI is deterministic. The module `prop` beside the tests is the helper
(a seeded generator, `forall`, shrinking; no dependency). `IRIS_PROP_SEED=<n>` explores another
seed, `IRIS_PROP_CASES_X=<n>` multiplies the cases and `IRIS_PROP_ONLY=<text>` runs the tests
whose name holds the text. `tests/bug-properties/relay.tsv` lists every fixed defect with the
property that covers it and whether the bug, put back, made it fail.

| Test | Rule it checks |
|---|---|
| `test_prop_intents.py` | free text is never rewritten by an alias; a heard or armed session needs a media word in what was said; every bent pause and skip is repaired, and only while music plays |
| `test_prop_gate.py` | the voiceprint gate against a model of its rules (weak wakes, the busy hold, the owner-only rule with generated mode and presence, no answer lets a session through; the playlist request without a wake phrase is in `test_intents.py`); call's over is never judged in call mode |
| `test_prop_files.py` | the morning brief never replaces another writer's spool file; the call end time announced is the one stored |
| `test_prop_work.py` | work content reaches the work room or nowhere, never the voice notes room; the rest notice; `speech_text` only strips markup |
| `test_prop_relay.py` | a generated run of events: no I/O under the relay lock, no leaked slot, nobody stranded, a background note told once; approvals; failures said by their kind |
| `test_prop_voice.py` | follow-up chains, fast-tier repairs and stalls, due timers, filler clips, synthesis leftovers, Matrix posts, docstrings, clip phrases |

`hermes/plugins/test-session-guard/` holds the tests of the plugin that keeps a test session
read-only ([Test sessions](development.md#test-sessions)). `hermes/plugins/work-mark/test_work_mark.py` covers the work-mark plugin and
`tests/make-work-room-test.py` the room script (a fake homeserver).

## The relay lock

`Relay.lock` (a `RelayLock`) guards memory only: the run registry, the pending requests, the
history and the open questions. The speaker takes it for every item it is about to say, so
nothing that waits on the network or on a child process runs while it is held. The rules:

- **Starting a run** (`launch_run`). Under the lock the relay reserves the slot: an entry in
  `Relay.runs` under the key `starting-<seq>`, marked `"starting"`, which counts toward
  `MAX_PARALLEL`, is listed by `active_runs` (a later reply waits behind it as behind the run),
  is named in the parallel note of the next request and holds its session (so the warm desk
  session is not handed out twice), and builds the body from the relay's state (`draft_body`).
  The lock is released; then `send_launch` reads the background jobs, POSTs, and takes the
  lock again to move the entry to the run's id (`launch_done`) and start the watcher. A POST
  that fails removes the entry and starts a request waiting for the slot (`launch_failed`); the
  error is raised from the same place a failure of the old inline POST was raised, so it is said
  once. A failed POST of a request that had waited for a slot is logged and released, as before.
- **Approval answers** (`deliver_approval`). The answer is decided under the lock and the
  question marked `posted`; the POST goes out after the lock is released (`send_approval`) and
  the outcome (a refusal, the next question) is applied under the lock again (`approval_sent`).
  A second answer for the same question in between sends nothing.
- **The music probe.** `on_session` resolves what a session means as a local command
  (`local_plan`, which may run `soloist ctl now`) before it takes the lock; `try_local` reads
  the answer. The listener-intent drift check, which matches again, runs after the lock is
  released and after the dispatch.
- **The background report** (job files, a process for a dead worker) is read in `send_launch`,
  or in the held run's start thread, never under the lock; only the in-memory part of the body
  is built under it (`draft_body`, `complete_body`). `request_body` does both in one call and
  is for callers that hold no lock (the tests). The phone endpoint still asks for the report
  under the lock.
- **How it works.** Work that must not run under the lock is queued with `lock.later(fn)` and
  runs on the same thread right after the lock is released, so a call that used to POST
  inline still has posted by the time its `with self.lock:` block ends, and an error is
  raised there (logged instead when the block was already raising). Where no lock is held
  `later` runs the work at once.
- **What stays under the lock** is file work that cannot wait on a peer: the `.pending` claim,
  the work-mark markers, reading `.call`. The serve thread still waits for the POST of the
  session it is handling (the next spool file is taken after it), as before; the speaker, the
  timers, announcements and every other thread do not.
- **Order.** The relay lock is never taken while holding the speaker's condition lock, and the
  pending lock is only taken inside the relay lock; queued work never nests either.

## Test sessions

A spool file with `"test": true` (see [The spool directory](data-flow.md#the-spool-directory))
is for testing the relay by hand, and `iris-deploy-check` writes them too. What such a run does:

- **The relay's own work is only logged.** A local command (`test: local <intent> would run`),
  a dropped `heard` session and an announcement are logged and not run. Nothing is spoken,
  posted to Matrix, kept in `voice-notes/` or added to the owner's history, and the mic is
  never opened.
- **A session that reaches Hermes is a real run**, on a session of its own named
  `iris-voice-test-<ms>`, and costs a real model call. The `test-session-guard` plugin
  (`hermes/plugins/test-session-guard/`) limits what that run can do. In a session whose id
  starts with `iris-voice-test-`, and only there, its `pre_tool_call` hook blocks every tool
  call that could change anything outside the run. The model gets the block as the tool's
  result, a line such as `test session: not run (would have run terminal: iris-lamp on)`, so
  it can still answer with what it would have done.
- **Allowed** in a test run: web search and extract, `session_search`, `tool_search` and
  `tool_describe`, `skills_list` and `skill_view`, `read_file` and `search_files`, vision and
  video analysis, `cronjob` with `action=list`, `process_manage` with a read action (`list`,
  `poll`, `log`, `status`), read-only calls of the T3 Code MCP server (thread, project,
  environment, worktree, issue and pull request reads), and `terminal` commands the matcher
  finds free of side effects.
- **Blocked**: `execute_code`, every other `cronjob` and `process_manage` action,
  `send_message`, `delegate_task`, `a2a_call`, memory and skill writes, `write_file` and
  `patch`, speech, Spotify playback, Home Assistant service calls, computer use, any other T3
  tool, and every tool the plugin does not know (when unsure, it blocks).
- **`terminal` is an allowlist and fails closed.** A command passes only when every simple
  command in it (split at `;`, `&`, `&&`, `||`, `|` and newlines, and inside `$(...)`,
  backticks and `<(...)`) is a program from this list, called as described, and writes
  nowhere but `/dev/null`:
  - any arguments: `cat`, `head`, `tail`, `tac`, `ls`, `wc`, `stat`, `grep`, `egrep`, `fgrep`,
    `cut`, `tr`, `jq`, `echo`, `printf`, `du`, `df`, `free`, `uptime`, `uname`, `id`,
    `whoami`, `ps`, `pgrep`, `which`, `true`, `false`, `pwd`, `test`, `[`, `sleep`, `cd`,
    `basename`, `dirname`, `realpath`, `readlink`, `sha256sum`, `md5sum`, `seq`, `nproc`;
  - checked arguments: `date` (no clock setting), `hostname` (no name), `sort` (no `-o`),
    `uniq` (at most one file), `file` (no `-C`), `rg` (no `--pre`), `find` (no `-delete`,
    `-exec`, `-execdir`, `-ok`, `-okdir`, `-fprint*`, `-fls`), `command -v`, `curl` (flags
    `-s -S -L -I -i -k -f -v -4 -6 -g`, `-m`, `--connect-timeout`, `--retry`, `-H`, `-A`; no
    method, body, output or config option; `http` and `https` URLs only), `git` (`status`,
    `log`, `show`, `diff`, `rev-parse`, `ls-files`, `describe`, and `branch` only to list;
    no `-c`, no `--output`), `systemctl` (`status`, `is-active`, `is-enabled`, `is-failed`,
    `show`, `cat`, `list-*`), `journalctl` (reading options only), `ip` (`addr`, `link`,
    `route`, `neigh` with `show`, `list` or `get`), `ss` (no `-K`), `ping` (needs `-c`),
    `dig`, `host`, `nslookup`, `iris-lamp status` and `list`, `iris-presence status`,
    `iris-latency --since`, and `bg_task.py list` or `show` (bare, or as the only script
    `python3` may run);
  - nothing else. In particular these are blocked: every wrapper (`sudo`, `env`, `timeout`,
    `nice`, `nohup`, `xargs`, `flock`, `stdbuf`, `watch`, `systemd-run`, `script`, `tmux`,
    `su`, `busybox`, `coproc`, `trap`, `eval`, `exec`), every interpreter and shell
    (`python3 -c` or a script file, `bash`, `sh`, `node`, `perl`, `sed`, `awk`, `uv run`),
    `hermes` (the CLI has global options that hide the subcommand and no subcommand was
    verified free of writes), `wget`, `iris-mail` and `iris-google`, any other `iris-*` command,
    a heredoc or here-string, a shell function, group or subshell, a variable assignment, a
    command name built by the shell (a variable, glob, brace or `$'...'`), a `${...}`
    expansion, a comment, and a redirection to anything but `/dev/null` (`>`, `>>`, `>|`,
    `&>`, `<>`, a network device). A glob or a substitution is allowed as an argument only
    to the "any arguments" programs, since the shell then decides what that argument is.
  - A command the matcher cannot parse with confidence (an unbalanced quote, nesting more
    than four levels deep, more than 4000 characters) is blocked. If the hook itself fails
    while judging, the call is blocked.
- **How a test run is recognised.** By the session id Hermes passes to the hook, or by its
  conversation id. Hermes renames the session when it compresses a long conversation, and the
  new id no longer starts with `iris-voice-test-`; the conversation id stays the original
  one (Hermes gives plugins the root of the compression lineage), so the run stays guarded. A
  Hermes build that gives plugins no conversation id would lose the guard at a compression;
  a short test run does not reach one. The process-wide `HERMES_SESSION_ID` is not consulted,
  since one value for the whole gateway could switch the guard on for another session.
- **Not covered.** This is a guard inside the agent, not a sandbox. A program on the list runs
  with its own effects: `git status` may refresh the index, and a `curl` GET of a URL that
  acts on a GET acts. A web tool is not judged by URL. A Hermes run that is not a test session
  is never touched, and outside a test session the hook costs two string comparisons. The
  plugin is copied by `deploy/voice/install.sh hermes-plugins` but never enabled by it: run
  `hermes plugins enable test-session-guard` and `systemctl --user reload hermes-gateway`.
  Until then a test run is not limited, and `iris-deploy-check` reports a `WARN` for its
  `test-session-guard plugin` check (a warning is not a failure, so the first deploy after
  the plugin lands is not rolled back; see [Deploy check](deploy-check.md#deploy-check)).

Its tests are `test_guard.py` (the matcher tables, including every command that leaked past
an earlier denylist version, the session check and the hook) and `test_properties.py` beside
it.

## The speaker guard

Every test file that loads the relay first calls `guard_speaker()` from
`services/iris-voice-relay/tests/speaker_guard.py`. It puts stub `pw-play`, `hermes`,
`iris-tts`, `soloist`, `playerctl` and `wpctl` commands first on PATH and in the relay's settings,
sets `IRIS_DATA_DIR` to a fresh temporary directory, `HERMES_API` to `http://127.0.0.1:9/`
(nothing listens there) and `HERMES_ENV_FILE` to a file that does not exist, all before the
relay loads. It also pins `IRIS_PARALLEL_HERMES=0`, so a held Hermes run does not put a call
in front of every test that counts them (`test_parallel.py` turns it on), `IRIS_WARM_SESSION=0`,
`IRIS_BRIDGE_LINE=0` and `IRIS_MUSIC_LINE=0` (all on by default; `test_warm_held.py`,
`test_bridge.py` and the music-line tests in `test_fast.py` turn them on), and
`IRIS_VOICEPRINT_SOCKET=off`, so the voiceprint gate never asks the live scorer (the gate
tests pass their own). A test that
forgets a fake can therefore never play through the desk speaker, post to the room, call
Hermes with the real key, drive the music player or touch the live state directory.

## The relay scenarios

The tests above load the relay's Python module and patch its internals, so none of them can drive
another implementation. The scenarios in `libs/iris-scenarios` can. A scenario runs a relay
**process** in a sandbox, feeds it what the listener, the agent gateway and the fast tier would,
records everything it does and compares that with a transcript recorded from the Python relay.
The Rust relay (`services/iris-relay-live`) passes the same scenarios without a change to them.

A scenario with a `phone` key has the phone endpoint on, with a scripted recogniser, and its `phone`
steps send real HTTP requests; the answers are a lane of the transcript.

What a run is made of ([the crate's README](../../libs/iris-scenarios/README.md) has the map):

- **A sandbox per run.** A temporary home holds the data, spool, background-job, runtime and
  command directories. The relay starts with an environment built from nothing: every variable it
  reads is set (to its default or to a path inside the sandbox), every address is `127.0.0.1` on a
  port of the sandbox's own fake, `PATH` holds only the sandbox's shims and `IRIS_PHONE_PORT` is
  `0`. The directory is removed afterwards, also when the scenario fails.
- **Fakes for everything the relay touches.** The gateway's runs API (scripted events, output,
  status, failures, a start that is slow, an approval the run waits for), the fast tier's streamed
  chat completions, the speech socket and the voiceprint socket, and a shim for each command the
  relay runs (`pw-play`, `wpctl`, `soloist`, `playerctl`, `iris-lamp`, `iris-matrix-send`, the synthesiser
  binary, and tripwires for `hermes`, `iris-listen` and `python3`). A fake listener consumes `.arm`
  and `.follow` and writes the control files a scenario asks for (`.barge`, `.mic-silent`,
  `.call-wake`, `.duck`).
- **One record of effects.** Matrix posts, what was synthesised and what was played (and cut),
  gateway and fast-tier requests, child commands, control files and the journal, each on a lane
  and normalised: times, durations, ids made from the clock and the sandbox path become
  placeholders, and the long fixed prompts become a hash (the rules and their reasons are in
  `libs/iris-scenarios/src/normalise.rs`, with a test each). The fields other programs parse in
  the journal (`latency:`, `fast:` and the rest) are kept apart from their numbers.
- **Comparison by lane.** The order of events inside a lane is part of the contract; the order
  between lanes is not, because the relay's threads race (a post and a spoken reply have no
  order), and the journal is compared as sorted lines for the same reason: a line that is
  missing, or written once too often, is a difference. A scenario that must
  say more lists lanes under `ordered` or `unordered`.
- **Time is real.** There is no fake clock: a scenario waits for effects ("until X or fail after
  N s", never a sleep longer than 500 ms) and ends when nothing has been recorded for its settle
  time, 500 ms by default. A timer of the relay itself is shortened through its own setting in
  the scenario's `env`, never by a fixed sleep: the approval that lapses runs with
  `IRIS_YESNO_LAPSE_S`, `IRIS_PENDING_MAX_S` and `IRIS_LATE_SPEAK_S` at 3 s instead of 120 s and
  still waits for the journal line that says it lapsed. A scenario that cannot do that and needs
  real minutes is marked `"slow": true`; `iris-scenarios run --skip-slow` and
  `IRIS_SCENARIOS_SKIP_SLOW=1` leave it out (no scenario is marked today).

Running them:

    cargo test -p iris-scenarios                       # all of them, against the Python relay
    cargo test -p iris-relay-live                      # all of them, against the Rust relay
    cargo build -p iris-scenarios
    target/debug/iris-scenarios run [name...]          # with a diff on a mismatch
    target/debug/iris-scenarios run --repeat 20        # each scenario 20 times: proof it is repeatable
    target/debug/iris-scenarios run --relay-cmd 'CMD'  # another relay: CMD starts it
    target/debug/iris-scenarios record [name...]       # write the transcript the relay under test makes
    target/debug/iris-scenarios list

`cargo test -p iris-scenarios` skips with a message when `python3` is missing. CI's `rust` job sets
up Python 3.14 before `cargo test`, so the scenarios run on the version the box runs.

**The rule: a change to the relay's behaviour updates a scenario in the same change.** A
behaviour is anything a scenario records: what is spoken, posted, run or asked of the gateway and
the fast tier, the control files, the journal lines. Change the relay, run the scenarios, read each
diff (it is the behaviour change, written out), and `record` the scenarios that moved; add a scenario
for a behaviour none covers. The Rust relay is held to the same transcripts, so the change is made
in both relays or its scenario fails. Never `record` to make a red run green without reading what changed.
`record` is for the reference relay: a transcript recorded from a new implementation proves
nothing about it.

The fast tier's system prompt is recorded as a hash (`fnv:...`), and it is built from the
relay's code, from the command table (`iris_intents.REFERENCE`) and from `aliases.json` (the
sound-alike line of the usual-commands reference). Editing any of them, `aliases.json`
included, changes the hash in every scenario that has a fast tier request: re-record all of
them (`iris-scenarios list`, then `record` each one that fails) and read that only the hash
moved.

To add a scenario, write `libs/iris-scenarios/scenarios/<name>.json` (name it for the behaviour;
the format is described in `libs/iris-scenarios/src/scenario.rs`), run `iris-scenarios record <name>`,
read the transcript against the docs (where it contradicts them, the relay is the reference: say so in the
commit), then run `iris-scenarios run --repeat 20 <name>` while the machine is busy. A scenario that
cannot be made repeatable does not go in: wait for the last effect of each lane before the scenario
ends, and normalise only what measures the machine.

The sandbox is held to its promise by `libs/iris-scenarios/tests/confinement.rs`: the relay's
own `/proc/<pid>/environ` must be exactly the sandbox's list; the relay started with only a home and
the XDG directories must find every command, socket and port at a tripwire inside that home; and the
relay's source is read for every environment variable it asks for, each of which must be set by the
sandbox (a new variable in the relay fails that test until the sandbox sets it).

## Watching the relay with iris-relay

`iris-relay` (`services/iris-relay`) watches; the Rust relay that acts is another program
([Switching to the Rust relay](relay-switch.md)). In shadow mode it reads the sessions the live Python relay handled, decides what a Rust
relay would do with each, and prints one line per session, so the decisions can be compared with
what the Python relay really did. It speaks, plays, posts and calls nothing, links no network code
and starts no process; the only file it writes is its own state, outside the data directory. Run
with neither `--shadow` nor `compare` it prints the usage and exits 2 (`--help` prints it and
exits 0), so no mode that acts exists to be started by accident.

### How it sees sessions, and what it cannot

The Python relay takes a session file from the spool within a tenth of a second (`SPOOL_POLL_S`)
and moves it to `voice-notes/` with a rename (`take_job`). A rename keeps the content, so the file
in `voice-notes/` is byte for byte what the listener spooled, under the same name (`<ms>.json`),
and its change time is the moment the relay took it. The shadow reads `voice-notes/`, oldest
session first, after the fact. It never opens the spool, so it cannot race the relay for a file and
cannot interfere with it, and it opens every file read-only. A session that arrives while it is
down is processed when it starts again (its state file says where it stopped); with no state it
starts after the newest session present (`--from 0` replays everything kept, `--once` processes
what is there and exits).

What `voice-notes/` does not keep, the shadow cannot see: a session the relay **drops** (a `heard`
or `armed` session that is no command, any session in call mode, a session the fast tier hands
back to a handler that declines it) is deleted with its recording, and an **announcement** is
deleted, as [What is kept, and where](operations.md#what-is-kept-and-where) says. For those the
shadow has no line (or `route=gone` when the file vanished between its listing and its read), and
`compare` lists the journal's drop lines as journal-only. The decisions where a wrong shadow would
matter most (a session it would run that the relay dropped) are therefore the ones it cannot yet
check. The smallest change to the Python relay that would give a complete view, not made here:
log `session=<ms>` (the name of the file) on the line that opens each session, which makes the
pairing exact instead of positional; and, for the length of a trial only, keep the json of a
dropped session (`Utterance.discard(audio_only=True)` in `drop` and `drop_in_call`, as the
`[IGNORE]` path already does), which keeps transcripts of dropped speech on disk against the
promise above and so wants a switch that is off by default.

### Build, install, start

```
nice -n 15 deploy/voice/install.sh relay-shadow
```

builds `iris-relay` and installs it as `~/.local/bin/iris-relay` with the unit
`deploy/voice/iris-relay-shadow.service` (`deploy/voice/install.sh --dry-run relay-shadow` shows the
plan first). It never enables the unit and never touches the voice relay. Look at it once before
starting it:

```
iris-relay --shadow --once --from 0
```

prints the decision for every session `voice-notes/` holds, then `shadow: done ...`, and changes
nothing; its state goes to `$XDG_STATE_HOME/iris-relay-shadow/state.json` (`~/.local/state/...` when
unset), and it refuses to start when that would be inside the data directory. Then:

```
systemctl --user daemon-reload
systemctl --user enable --now iris-relay-shadow
journalctl --user -u iris-relay-shadow -o cat -f
```

The unit runs at `Nice=15` with a low CPU weight and idle I/O, like the memory units, and reads
`~/.config/iris/env`, so it sees the voice relay's settings. `ProtectHome=read-only` is not
available to user units in general, so the unit relies on the program's own guarantees (the tests
prove them, see below) and asks for `ReadOnlyPaths=` on the data directory, which a user manager
honours where it can set up a mount namespace; if it cannot, the unit fails at start with
`status=226/NAMESPACE` and the line can be reset with `systemctl --user edit iris-relay-shadow`.
Settings are the relay's own variables (see [the relay's configuration](config/iris-voice-relay.md)):
`IRIS_DATA_DIR`, `IRIS_VOICEPRINT_SOCKET`, `IRIS_VOICEPRINT_NAME`, `IRIS_VOICEPRINT_BUSY`,
`IRIS_VOICEPRINT_HOLD_S`, `IRIS_CALL_MAX_MIN`, `IRIS_FOLLOW_CHAIN`, `IRIS_QUESTION_CHAIN`, `IRIS_CONTEXT_S`, `IRIS_MUSIC_CONTEXT_S`,
`IRIS_LAMP_STATE`, `IRIS_FAST` and `IRIS_FAST_URL`, plus `XDG_STATE_HOME`; the learned aliases are
read from `aliases.learned.json` in the data directory. `--env-file <path>` fills in what the
process environment lacks from a `KEY=value` file, and `--interval <seconds>` sets how often it
looks (default 2).

### Reading the lines

One line per session on standard output, every field always present, in this order and with no
transcript text in it (lengths, command names and arguments with free text shown as its length):

| Field | Meaning |
|---|---|
| `session` | the milliseconds in the file name, which is the session's id |
| `taken` | unix seconds at which the relay took the file (its change time), `0` when unknown |
| `origin` | `wake`, `follow`, `armed` or `heard`; `-` for a file that is no session |
| `test` | the json said `"test": true` (or any truthy value) |
| `wake` | `name` or `weak` for a `wake` session, `-` for any other origin |
| `name_at` | where her name stood: `alone`, `first`, `last`, or `none` |
| `busy` | the json's `busy` count |
| `call` | call mode as the shadow models it at that moment: `on` or `off` |
| `gate` | why the voiceprint gate would judge the session: `busy`, `weak`, `name-first`, `name-last`, `no-wake` (a `heard` or `armed` session that would run a playlist request), `none` (not judged) or `off` (the gate is switched off); it never scores. The live relay has one more reason, `judged` (a session `iris-judge` passed on, judged by voice in any room, and the one reason that fails closed: no score drops it); the shadow does not model it yet |
| `chain` | follow-ups answered in a row, after this session: a wake or a local command starts it again, and the relay adds one when a spoken reply to a follow session ends, which the shadow does not see |
| `route` | what the relay does with it, see below |
| `intent` | the local command or commands (joined by `+`), `none` |
| `args` | their arguments as JSON (an object for one command, a list for several), `-` for none |
| `if_playing` | `same`, or `<route>:<intent>` when the answer differs while music plays |
| `listener` | the listener's own `intent`: `none`, its name, `ignored:<why>`, or `skipped` (the focus decided first) |
| `agree` | whether the relay's own matcher finds the listener's intent: `yes`, `no`, `-` when not asked |
| `answer` | `yes` or `no` when the words would answer an open question, else `none` |
| `text_len`, `words` | the length in characters and the number of words |

`route` is one of `local` (one command), `compound` (several), `ask` (a garbled follow-up gets one
short question), `fast` (handed to the fast tier; what that model replies decides what follows, and
the shadow stops there), `gateway` (the fast tier is off: straight to Hermes), `dropped:call`,
`dropped:no-command`, `skipped:filler`, `announce` (`announce:dropped:<why>`, `announce:test`),
`unreadable:<why>` or `gone`; a test file has `test:` before its route. The shadow cannot ask the
player whether music plays, so it gives both answers: `intent` and `route` are for no music and
`if_playing` is what changes with music. What it cannot know and so models from the sessions it has
seen: the focus, call mode, the follow chain and the voiceprint gate's busy hold. What it cannot
model, and so a source of a later `differ`: a command that failed, the voiceprint score (a request
dropped for `busy` or `weak` holds the room busy longer, and after any drop the follow-ups
are judged for `after-drop` until a session gets through or 120 s pass), the owner-only rule (it depends on `presence.json` and
on the score, and the `gate` field never says `owner`), the fast tier's own decision and the
breaker that switches it off after a failure, and an open yes/no question.

### Comparing a day of journal

```
journalctl --user -u iris-relay-shadow -u iris-voice-relay -o cat | iris-relay compare
```

(add journalctl's own time window, for example one starting a day ago, to bound it) reads both programs' lines (or `iris-relay compare --lines <file> --journal <file>`; `-` is
standard input for one of them) and pairs them by session. Nothing in the Python relay's journal
carries a session id, so it pairs in order: by the kind of the line that opens a session, the
length it gives (characters, or words on a drop) and the origin on a drop line, with a short
look-ahead to step over a session one side lacks. The relay resolves a session before it routes it,
so the voiceprint line, `listener intent ignored` and `focus <subject>: <name>` come before the
opening line and are read as the next session's; `local <name>`, the fast tier's lines and `run`
come after, and are written by handler threads, so one can land after the next session's lines
(then the next session may show a route it did not have, or a lone `local <name>` after a session
for the model is called unchecked rather than different). The result, per session:

- `agree`, with `unchecked=<fields>` for what the journal gave no evidence about (no voiceprint
  line because the scorer was silent or off, no route line, an older relay's missing drift note);
- `differ fields=<list>` with the route, command and gate each side shows;
- `cannot-compare reason=...`, and `journal-only event=...` for a journal event with no shadow
  session (a dropped session, see above).

A line the parser does not know is counted, never fatal, so a relay older than this repository
(the machine may run one) gives `unchecked` and `cannot-compare`, not errors. The totals end the
report: `agree`, `differ`, `cannot-compare`, `journal-only`, and `unknown-lines`. `--only-differ`
leaves the agreeing sessions out.

### Stop and remove

```
systemctl --user disable --now iris-relay-shadow
rm ~/.config/systemd/user/iris-relay-shadow.service ~/.local/bin/iris-relay
rm -r ~/.local/state/iris-relay-shadow
```

Nothing else was ever written, and the voice relay is untouched throughout.

### Its tests

All under `services/iris-relay/tests/` and `libs/iris-spool/tests/`; `cargo test -p iris-spool -p
iris-relay` runs them, and the ones that run the Python relay print why and pass when `python3` is
missing.

| Test | Covers |
|---|---|
| `libs/iris-spool/tests/python_parity.rs` | a few thousand generated spool files through the relay's real `take_job` and through the Rust reader: the same accept or reject, the same fields |
| `services/iris-relay/tests/engine_parity.rs` | every phrase of the shared fixture in each origin, with and without music, and random sequences with the focus, call mode, the gate, the follow chain and listener intents, through the real `on_session` and through the engine; the real relay's log lines are then fed to `compare` |
| `services/iris-relay/tests/phrases_parity.rs` | `split_compound`, `COMPOUND_WORD`, `skip_slip`, `classify_yes_no` and the filler check against the Python originals |
| `services/iris-relay/tests/safety.rs` | a read-only data directory with every file byte-identical and nothing created afterwards, tripwire programs and sockets none of which is touched, the dependency closure, a scan for any call that writes, spawns or connects outside the state module, and the usage exit |
| `services/iris-relay/tests/docs.rs` | this section names every field, route and option the program has |
