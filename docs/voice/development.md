# Development

## Running the tests

`tests/run-tests.sh python` runs every Python test in the repository and
`tests/run-tests.sh shell` every repo-level check; CI runs the same two commands. Each test
also runs alone as `python3 -I <file>`. The naming rules are in `tests/README.md`.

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

`hermes/plugins/work-mark/test_work_mark.py` covers the work-mark plugin and
`tests/make-work-room-test.py` the room script (a fake homeserver).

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
