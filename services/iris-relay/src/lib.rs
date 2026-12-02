//! iris-relay: the voice relay's port to Rust, as far as it has got.
//!
//! So far it only watches. [`shadow`] reads the sessions the Python relay keeps in
//! `voice-notes/`, decides what the relay would do with each ([`decide`]) and prints one
//! [`line`] per session; [`compare`] pairs those lines with the Python relay's journal.
//!
//! Nothing here acts. There is no speech, player, Matrix, gateway, fast tier, timer or history
//! code, no network code and no process is started; the crate reads files and writes one state
//! file of its own ([`state`]). The `safety` test of the crate holds it to that.

pub mod cli;
pub mod compare;
pub mod decide;
pub mod line;
pub mod model;
pub mod observe;
pub mod phrases;
pub mod settings;
pub mod shadow;
pub mod state;
