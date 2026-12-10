# iris-spool

The spool contract between the listener and the relay, as Rust types. The listener places each
finished session in the spool directory as `<ms>.json`; the relay takes the oldest, moves it to
`voice-notes/` and acts on it (the table of files is in
[The spool directory](../../docs/voice/data-flow.md#the-spool-directory)). This crate reads those
files exactly as the Python relay does, so every Rust program that touches the spool agrees on
what a file means.

Reading, with one writer (`announce::write`, below): nothing else here creates, renames or
deletes a file. The listener's own publish step stays in `iris-core` (`atomic`), and claiming or
deleting a session comes with the relay's port.

- `parse(bytes)`: one session json, as `take_job` reads it. It gives a `Session` (`text`,
  `audio`, `test`, `origin`, `bare`, `heard_ms`, `spooled_ms`, `intent`, `early`, `weak`, `busy`,
  `name_at`) or an `Announce` (`{"announce": ...}`, which is not a session), or a `ParseError` for
  a file the relay cannot read. Every key is optional, an unknown key is ignored, and a value of
  the wrong type for a flag takes its default. `Session`'s `Debug` shows the length of the words,
  never the words.
- `Controls::read(spool, now)`, and `read_call`, `read_duck`, `read_mic_silent`, `present`:
  `.arm`, `.follow`, `.pending`, `.duck`, `.call`, `.call-wake` and `.mic-silent`, with the
  tolerance the relay has (a `.call` that is stale, not a number or unreadable counts as off, a
  `.duck` that is not a whole number from 0 to 100 is ignored). The relay deletes such a file;
  these functions only report it.
- `announce::write(spool, text, now_ms)`: places `{"announce": "<text>"}` as the first free
  `<ms>.json` from `now_ms` on, byte for byte what the morning brief's `write_announce` writes. It
  goes through a temp name and a hard link, so it never replaces a file another writer placed.
- `names::list(dir)`: the `<ms>.json` and `<ms>.json.bad` files of a directory, oldest first.

The tests are tables over real shapes (the listener's `spool_body`, the data-flow page) and a
parity run against the Python relay: the `python_parity` test feeds a few thousand generated
files through the relay's real `take_job` in a `python3` subprocess and requires the same
accept or reject and the same fields. It prints why and passes when `python3` is missing.
