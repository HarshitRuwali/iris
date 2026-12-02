# iris-pyjson

How Python reads a JSON value, for the Rust programs that replace Python ones. The relay and the
Matrix plugin test what they decoded with `if value:` and `bool(value)`; a Rust program that must
decide the same way needs Python's truth value, not Rust's.

- `truthy(&Value)`: Python's truth value of a JSON value. `null`, `false`, zero (`0`, `0.0`,
  `-0.0`), the empty string, the empty array and the empty object are false; everything else is
  true.

`iris-matrix` (the `ok` of a plugin reply) and `iris-spool` (the flags of a session json) both use
it, so neither carries its own copy.
