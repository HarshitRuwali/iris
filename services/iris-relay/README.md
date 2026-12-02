# iris-relay

The voice relay's port to Rust, as far as it has got. Today it only **watches**: in shadow mode it
reads the sessions the live Python relay (`services/iris-voice-relay`) has handled, decides what a
Rust relay would have done with each, and prints one line per session, so the decisions can be
compared with what the Python relay really did. It never acts.

```
iris-relay --shadow [--once] [--from <session>] [--interval <seconds>] [--env-file <path>]
iris-relay compare [--lines <file|->] [--journal <file|->] [--only-differ]
```

With neither it prints the usage and exits 2. The runbook (build, install, start, read the lines,
compare a day of journal, stop and remove) is in
[Watching the relay](../../docs/voice/development.md#watching-the-relay-with-iris-relay).

## What exists

- **`--shadow`** reads `voice-notes/`, where the relay moves every session it takes (a rename, so
  each file is byte for byte what the listener spooled, and its change time is when the relay took
  it). It never opens the spool, so it cannot race the relay for a file, and it opens every file
  read-only. It keeps its own state (the last session it processed, and what it remembers of the
  relay's state) in `$XDG_STATE_HOME/iris-relay-shadow/`, and writes nothing else anywhere.
- **The decision**, per session, in the order of the relay's `take_job` and `on_session`: the
  origin; call mode; the voiceprint gate's reason to judge the session (never a score); the
  filler skip; the local command (the focus, the listener's intent, a request said as several
  commands, the phrase matcher) with and without music playing; a garbled follow-up's short
  question; and then `fast` (the fast tier takes it) or `gateway`. It stops where the choice
  depends on a model's reply. The line format is in the `line` module and in the runbook.
- **`compare`** pairs those lines with the relay's journal and says per session whether they
  agree.
- **Tests that hold it to the Python.** The `engine_parity` test runs generated sessions through
  the real relay's `on_session` and the engine and compares route, commands, gate, follow chain and
  the rest; `phrases_parity` does the same for the text rules; `safety` proves that nothing is
  written, spawned or connected to.

## What does not exist

No speech, player, Matrix post, gateway call, fast tier, timers, history or phone endpoint. No
network code and no process is started; there is no mode that acts, so there is nothing to start by
accident. A session the relay drops (it deletes the files) or an announcement (it deletes the file)
is not kept, so the shadow cannot see it; `compare` lists those journal lines as journal-only.

## The staged plan

1. **Shadow** (this crate): watch, decide, log, compare.
2. **Local commands**: run the plain commands (time, music, lamp, timers, call mode) in Rust behind
   a switch, leaving everything else to Python.
3. **Speech and the room**: the speaker queue, the `iris-tts` socket and the Matrix posts through
   `libs/iris-matrix`.
4. **The model path**: the fast tier, Hermes runs, history, questions and the follow window.
5. **Cut over**: Rust claims the spool, the Python relay is retired and leaves a tombstone.

It uses `libs/iris-spool` (the spool contract), `libs/iris-intents` (the phrase matcher) and
`libs/iris-core` (paths, the env file, the journal line).
