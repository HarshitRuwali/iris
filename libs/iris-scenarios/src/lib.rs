//! Black-box scenarios for the voice relay.
//!
//! The relay's own tests load its Python module and patch its insides, so they cannot drive
//! another implementation. This crate runs a relay as a *process* in a sandbox, feeds it what the
//! listener, the gateway and the fast tier would, records everything it does, and compares that
//! with a recorded transcript. The same scenarios run against the Python relay today and the
//! Rust relay later: a scenario is a statement about behaviour, not about an implementation.
//!
//! | module | what it is |
//! |---|---|
//! | [`sandbox`] | the temporary home, the explicit environment, the fakes started on port 0 |
//! | [`gateway`], [`fast`], [`sockets`], [`shim`] | the fakes: agent gateway, fast tier, speech and voiceprint sockets, command shims |
//! | [`watch`] | the listener's side of the control files |
//! | [`relay`] | starts, waits for and stops a relay process |
//! | [`inputs`] | puts sessions and control files into the spool over time |
//! | [`recorder`], [`normalise`], [`transcript`] | the ordered record of effects, the rules that make it repeatable, the comparison |
//! | [`scenario`], [`runner`], [`cli`] | the file format, running one scenario, the command line |
//!
//! Standard library, `serde_json` and `iris-core` only; no async runtime.

pub mod cli;
pub mod error;
pub mod fast;
pub mod gateway;
pub mod http;
pub mod inputs;
pub mod jv;
pub mod normalise;
pub mod phone;
pub mod recorder;
pub mod relay;
pub mod runner;
pub mod sandbox;
pub mod scenario;
pub mod shim;
pub mod sockets;
pub mod transcript;
pub mod watch;
