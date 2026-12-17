//! A client for the matrix-outbox socket: how Iris programs post to Matrix.
//!
//! Posting goes through the running Hermes gateway, never `hermes send`: a one-shot Hermes
//! process shares the gateway's Matrix encryption device and corrupts it. The gateway's
//! `matrix-outbox` plugin serves a Unix socket and takes one JSON line per request
//! ([`wire`]); [`Client`] speaks that protocol and nothing else.
//!
//! - [`Target`]: where a post goes, which cannot be built from an invalid string.
//! - [`Client::send`] and [`Client::ping`]: a post and a readiness check, each with a timeout
//!   that covers the whole exchange. A post gives a [`Delivery`]: sent, or queued by the gateway
//!   for a retry because the homeserver is unreachable, or (for a `push` target) a fallback to the
//!   Matrix home room with its reason. [`Client::ping_target`] is the readiness check for a target.
//! - [`Error`]: typed failures that map one to one onto the exit codes of the `iris-matrix-send`
//!   command: 1 refused or failed, 2 never sent, 3 nothing answers on the socket.
//! - [`work_target`]: the one rule that keeps work content out of the personal room.
//! - [`socket_path`]: where the socket is, from an [`iris_core::paths::Env`].

pub mod client;
pub mod error;
pub mod target;
pub mod wire;
pub mod work;

pub use client::{socket_path, Client};
pub use error::{Error, NoGateway, Transport, Usage};
pub use target::{Target, TargetError};
pub use wire::Delivery;
pub use work::work_target;
