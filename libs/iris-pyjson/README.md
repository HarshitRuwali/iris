# iris-pyjson

How Python reads a JSON value, for the Rust programs that replace Python ones. The relay and the
Matrix plugin test what they decoded with `if value:` and `bool(value)`; a Rust program that must
decide the same way needs Python's truth value, not Rust's.

- `truthy(&Value)`: Python's truth value of a JSON value. `null`, `false`, zero (`0`, `0.0`,
  `-0.0`), the empty string, the empty array and the empty object are false; everything else is
  true.

The `py` module (feature `py`) holds a value as Python would, keeping the order of object keys:

- `py::Py`: a decoded value, with `py::loads` and a conversion from `serde_json::Value`.
- `dumps`, `str`, `repr`: the text `json.dumps` (with or without `indent`), `str()` and `repr()`
  give, including how Python writes a float.

The Rust `iris-memory` and `iris-notify` use it where their output must match the Python programs'.

`iris-matrix` (the `ok` of a plugin reply) and `iris-spool` (the flags of a session json) both use
it, so neither carries its own copy.
