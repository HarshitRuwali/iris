# iris-core

What every Iris program needs, from the standard library alone: no configuration framework,
no logging framework, no features. Anything that reads the environment takes it as a parameter,
so a test never touches the real one.

- `paths`: the data directory (`IRIS_DATA_DIR`, default `~/.local/share/iris`), the Hermes home
  (`HERMES_HOME`, default `~/.hermes`), the runtime directory (`XDG_RUNTIME_DIR`, else
  `/run/user/<uid>`) and `~/.local/bin`, resolved from an `Env`.
- `envfile`: the `KEY=value` secrets file, parsed as the Python programs read it (the rules are in
  the module's doc comment). Values are `Secret`s that never print.
- `atomic`: whole-file writes a reader never sees half done: replace through a temp file
  (`write`, `write_private` for mode 0600 from the first byte), or publish a new name without
  replacing one (`publish_new`, the spool's hard-link scheme).
- `log`: the journal line the Rust services print, one function so new programs match.
- `text`: Python's `strip()` and `splitlines()`, so a file reads the same on both sides.
- `seqmatch`: Python's `difflib.SequenceMatcher` (`ratio`, `opcodes`), the same numbers, for the
  rules the relay states with it.
- `scratch`: a temporary directory for a program's own tests, removed when dropped.
- `enumerate`: every sequence of up to `n` items of a small alphabet, and every `char`, for the
  exhaustive invariant checks catalogued in `docs/invariants.md`.

`cargo test -p iris-core` runs the checks; each rule in the doc comments has one.
