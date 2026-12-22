//! iris-relay-live: the voice relay in Rust, the one that acts.
//!
//! It takes the listener's sessions from the spool, answers the plain commands itself, asks the
//! fast tier and the agent gateway for the rest, speaks, and posts. It is a port of
//! `services/iris-voice-relay` and is held to it by the scenarios of `libs/iris-scenarios`; the
//! watching half (`iris-relay --shadow`) is a crate of its own that links none of this. The map
//! of the modules is in the README.

pub mod clock;
pub mod config;
pub mod effects;
pub mod fault;
pub mod http;
pub mod speaker;
pub mod text;
pub mod work;
