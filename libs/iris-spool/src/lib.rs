//! The spool contract between the listener and the relay, as types.
//!
//! The listener places each finished session in the spool directory as `<ms>.json` (the json is
//! written last and whole); the relay takes the oldest one, moves it to `voice-notes/` and acts.
//! Beside the sessions the two programs leave each other control files. This crate reads both,
//! exactly as the Python relay does, so every Rust program that touches the spool agrees on
//! what a file means:
//!
//! - [`session`]: one json, [`parse`]d into a [`Kept`] (a [`Session`] or an [`Announce`]) or a
//!   [`ParseError`] for a file the relay cannot read;
//! - [`control`]: `.arm`, `.follow`, `.pending`, `.duck`, `.call`, `.call-wake` and
//!   `.mic-silent`, read with the Python relay's tolerance ([`Controls`]);
//! - [`names`]: which file names are sessions and in what order ([`names::list`]).
//!
//! Reading, with one writer: [`announce`] places an `{"announce": ...}` file, which is not a
//! session. Nothing else in this crate creates, renames or deletes a file, and the listener's
//! own publish step stays where it is (`iris_core::atomic`), because the listener is the only
//! Rust program that writes a session. Claiming a session and deleting one come with the
//! relay's own port.

pub mod announce;
pub mod control;
pub mod names;
pub mod session;

pub use control::{
    call_until, python_float, read_call, read_duck, read_mic_silent, Call, CallOff, Controls, Duck,
    DuckProblem, MicSilent,
};
pub use iris_pyjson::truthy;
pub use names::{list, parse_name, Entry, Kind};
pub use session::{
    parse, Announce, AnnounceProblem, Kept, NameAt, ParseError, Session, ANNOUNCE_MAX_CHARS,
};
