# Development

  after the window. Nothing waits or holds a lock during the window. Run
  `python3 -I services/iris-voice-relay/tests/test_yes_no.py` to check the classifier, and
  `python3 -I services/iris-voice-relay/tests/test_threads.py` to check that the background threads
  survive failures, `python3 -I services/iris-voice-relay/tests/test_intents.py` for the local fast
  path, `python3 -I services/iris-voice-relay/tests/test_basic_mode.py` for the hybrid-mode rules
  (origins, arming, the question queue, history, what reaches the room),
  `python3 -I services/iris-voice-relay/tests/test_listener_intent.py` for the listener's
  `intent` and `early` keys (dispatch, the checks that ignore an intent, drift logging,
  the `early=yes` tag), and
  `python3 -I services/iris-voice-relay/tests/test_fast.py` for the fast tier (answers, the route
  header and its repair rule, the lookup lane and its fallbacks, queued requests, drops and their
  guards, escalation, failures and the breaker, the weather report, the off switch; the model
  and Hermes are stubbed),
  `python3 -I services/iris-voice-relay/tests/test_streaming.py` for speaking a reply as it streams
  in (sentence order, the sentence limit, `[IGNORE]`, the `iris-tts` socket and its
  fallback, synthesising ahead, barge-in, the history cut, the slow-run notices and the
  `latency:` lines). `test_streaming.py` stubs Hermes, the synthesiser and the player.
  `python3 -I services/iris-voice-relay/tests/test_latency.py` covers the `iris-latency` report
  (made-up journal lines, no journalctl).
  `python3 -I services/iris-voice-relay/tests/test_spotify_search.py` covers how the track
  search picks a result (an exact title over Spotify's first hit, artists, errors; made-up
  results, no network).
  `python3 -I services/iris-voice-relay/tests/test_parallel.py` covers the held Hermes run
  (adopted, stopped or restarted by the fast tier's decision, with a fake Hermes) and the
  weak wake in a busy room, and `python3 -I services/iris-voice-relay/tests/test_duck_pending.py`
  the `.duck` volume commands and the `.pending` claim.
  `python3 -I services/iris-voice-relay/tests/test_announce.py` covers what other programs
  hand the relay through the spool (announcements, the mic notice, the listener's `bare` and `heard_ms` keys)
  and `python3 -I services/iris-voice-relay/tests/test_background.py` the background-job note
  (the data framing, workers that died, the long-work instruction).
  `python3 -I services/iris-voice-relay/tests/test_work_room.py` covers the work mark (the
  header and its near-misses, the work terms, the plugin's marker files) and its routing (the
  work room, no work room, a personal session, approvals, `[IGNORE]`, the "rest is in"
  notice, the fast tier's history; the real poster runs with a recording stand-in for
  `iris-matrix-send`), `python3 -I hermes/plugins/work-mark/test_work_mark.py` the plugin, and
  `python3 -I tests/make-work-room-test.py` the room script (a fake homeserver).
  Every test file first calls `guard_speaker()` from
  `services/iris-voice-relay/tests/speaker_guard.py`, which puts stub `pw-play`, `hermes`,
  `iris-tts`, `soloist` and `playerctl` commands first on PATH and in the relay's settings,
  sets `IRIS_DATA_DIR` to a fresh temporary directory, `HERMES_API` to `http://127.0.0.1:9/`
  (nothing listens there) and `HERMES_ENV_FILE` to a file that does not exist, all before the
  relay loads (it also pins `IRIS_PARALLEL_HERMES=0`, so a held Hermes run does not put a call in
  front of every test that counts them; `test_parallel.py` turns it on), so a test that forgets a fake can never play through the desk speaker, post to
  the room, call Hermes with the real key, drive the music player or touch the live state
  directory (real "on it" clips played at the desk during test runs on 2026-10-19 before
  the guard existed).
