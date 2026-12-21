//! What every Iris program needs, and nothing more: the command line read as Python's `argparse`
//! reads it ([`argparse`]), where its files are ([`paths`]), the
//! `KEY=value` secrets file ([`envfile`]), whole-file writes that a reader never sees half
//! done ([`atomic`]), the UTC date of a day count ([`date`]), the journal line ([`log`]), the Python-compatible text rules the
//! first two share with the Python side ([`text`]), a scratch directory for tests
//! ([`scratch`]), the helpers of the parity tests that hold a Rust program to its Python
//! original ([`probe`]) and the exhaustive enumeration of the invariant checks ([`enumerate`]).
//!
//! Standard library only, no configuration framework, no logging framework, no features.
//! Anything that reads the environment takes it as a parameter ([`paths::Env`]), so a test
//! never touches the real one.

pub mod argparse;
pub mod atomic;
pub mod date;
pub mod enumerate;
pub mod envfile;
pub mod log;
pub mod parity;
pub mod paths;
pub mod probe;
pub mod scratch;
pub mod text;
