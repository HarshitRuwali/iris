# Development

## Running the tests

`tests/run-tests.sh python` runs every Python test in the repository and
`tests/run-tests.sh shell` every repo-level check; CI runs the same two commands. Each test
also runs alone as `python3 -I <file>`. The naming rules are in `tests/README.md`.
`cargo test --workspace` runs the Rust tests, among them the black-box scenarios of the relay
([The relay scenarios](#the-relay-scenarios)).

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
| `test_duck_pending.py` | the `.duck` volume commands and the `.pending` claim |
| `test_announce.py` | what other programs hand the relay through the spool (announcements, the mic notice, the listener's `bare` and `heard_ms` keys) |
| `test_background.py` | the background-job note (the data framing, workers that died, the long-work instruction) |
| `test_work_room.py` | the work mark (the header and its near-misses, the work terms, the plugin's marker files) and its routing (the work room, no work room, a personal session, approvals, `[IGNORE]`, the "rest is in" notice, the fast tier's history; the real poster runs with a recording stand-in for `iris-matrix-send`) |
| `test_compound.py` | commands said together in one request (his words posted once, the parts in order, a declined part alone to Hermes with a note of what ran) |
| `test_failures.py` | failures said once and by their kind (a refused approval answer, the gateway line against the plain one, a hand-over that raises, a failed synthesis leaving no file, misplaced docstrings) |
| `test_name_gate.py` | the voiceprint gate's name rule: a table over where her name stands, a local command, the room, the score and the scorer; the log reason, the busy hold, the switch, the matcher running once |
| `test_lock_io.py` | nothing that can block runs under the relay lock (see [The relay lock](#the-relay-lock)): a slow gateway, a stop in the gap, a failed POST, the parallel limit, an approval answered twice, and a record of every gateway call, process start and job-file read with whether the lock was held |

`hermes/plugins/work-mark/test_work_mark.py` covers the work-mark plugin and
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

## The speaker guard

Every test file that loads the relay first calls `guard_speaker()` from
`services/iris-voice-relay/tests/speaker_guard.py`. It puts stub `pw-play`, `hermes`,
`iris-tts`, `soloist` and `playerctl` commands first on PATH and in the relay's settings,
sets `IRIS_DATA_DIR` to a fresh temporary directory, `HERMES_API` to `http://127.0.0.1:9/`
(nothing listens there) and `HERMES_ENV_FILE` to a file that does not exist, all before the
relay loads. It also pins `IRIS_PARALLEL_HERMES=0`, so a held Hermes run does not put a call
in front of every test that counts them (`test_parallel.py` turns it on), and
`IRIS_VOICEPRINT_SOCKET=off`, so the voiceprint gate never asks the live scorer (the gate
tests pass their own). A test that
forgets a fake can therefore never play through the desk speaker, post to the room, call
Hermes with the real key, drive the music player or touch the live state directory.

## The relay scenarios

The tests above load the relay's Python module and patch its internals, so none of them can drive
another implementation. The scenarios in `libs/iris-scenarios` can. A scenario runs a relay
**process** in a sandbox, feeds it what the listener, the agent gateway and the fast tier would,
records everything it does and compares that with a transcript recorded from the Python relay.
The Rust relay that replaces the Python one must pass the same scenarios without a change to them.

What a run is made of ([the crate's README](../../libs/iris-scenarios/README.md) has the map):

- **A sandbox per run.** A temporary home holds the data, spool, background-job, runtime and
  command directories. The relay starts with an environment built from nothing: every variable it
  reads is set (to its default or to a path inside the sandbox), every address is `127.0.0.1` on a
  port of the sandbox's own fake, `PATH` holds only the sandbox's shims and `IRIS_PHONE_PORT` is
  `0`. The directory is removed afterwards, also when the scenario fails.
- **Fakes for everything the relay touches.** The gateway's runs API (scripted events, output,
  status, failures, a start that is slow, an approval the run waits for), the fast tier's streamed
  chat completions, the speech socket and the voiceprint socket, and a shim for each command the
  relay runs (`pw-play`, `soloist`, `playerctl`, `iris-lamp`, `iris-matrix-send`, the synthesiser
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
  order), and the journal is compared as a set of lines for the same reason. A scenario that must
  say more lists lanes under `ordered` or `unordered`.
- **Time is real.** There is no fake clock: a scenario waits for effects ("until X or fail after
  N s", never a sleep longer than 500 ms) and ends when nothing has been recorded for its settle
  time, 500 ms by default. The one scenario that needs real minutes, an approval that lapses after
  120 s, is marked `"slow": true`; `iris-scenarios run --skip-slow` and
  `IRIS_SCENARIOS_SKIP_SLOW=1` leave it out.

Running them:

    cargo test -p iris-scenarios                       # all of them, against the Python relay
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
for a behaviour none covers. Never `record` to make a red run green without reading what changed.
`record` is for the reference relay: a transcript recorded from a new implementation proves
nothing about it.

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
