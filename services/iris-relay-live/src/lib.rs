//! iris-relay-live: the voice relay in Rust, the one that acts.
//!
//! It takes the listener's sessions from the spool, answers the plain commands itself, asks the
//! fast tier and the agent gateway for the rest, speaks, and posts. It is a port of
//! `services/iris-voice-relay` and is held to it by the scenarios of `libs/iris-scenarios`; the
//! watching half (`iris-relay --shadow`) is a crate of its own that links none of this. The map
//! of the modules is in the README.

// A request's token is a key by its id alone, which never changes.
#![allow(clippy::mutable_key_type)]

pub mod background;
pub mod chat;
pub mod clock;
pub mod config;
pub mod effects;
pub mod fast;
pub mod fault;
pub mod files;
pub mod flights;
pub mod focus;
pub mod gate;
pub mod header;
pub mod hermes;
pub mod http;
pub mod local;
pub mod memory;
pub mod phone;
pub mod players;
pub mod playlist;
pub mod prompt;
pub mod questions;
pub mod records;
pub mod relay;
pub mod repair;
pub mod request;
pub mod room;
pub mod serve;
pub mod sessions;
pub mod shared;
pub mod speaker;
pub mod stream;
pub mod text;
pub mod timers;
pub mod voice;
pub mod weather;
pub mod work;
