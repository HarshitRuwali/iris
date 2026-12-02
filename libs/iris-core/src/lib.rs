//! What every Iris program needs, and nothing more: where its files are ([`paths`]), the
//! `KEY=value` secrets file ([`envfile`]), whole-file writes that a reader never sees half
//! done ([`atomic`]), the journal line ([`log`]), the Python-compatible text rules the
//! first two share with the Python side ([`text`]), a scratch directory for tests
//! ([`scratch`]) and the helpers of the parity tests that hold a Rust program to its Python
//! original ([`probe`]).
//!
//! Standard library only, no configuration framework, no logging framework, no features.
//! Anything that reads the environment takes it as a parameter ([`paths::Env`]), so a test
//! never touches the real one.

pub mod atomic;
pub mod envfile;
pub mod log;
pub mod paths;
pub mod probe;
pub mod scratch;
pub mod text;
