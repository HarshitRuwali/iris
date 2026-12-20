//! `iris-presence`: is the owner home, away or unknown, and what Iris does when that changes.
//!
//! The 2-minute timer runs `iris-presence tick`. It reads the phone's answer to a `tailscale
//! ping` (through a LAN address is home; its Wi-Fi address in the neighbour table counts too),
//! and his kept voice, decides with hysteresis so a pocketed phone or a quiet evening never
//! flips the state, writes `presence.json`, and runs the actions of a change: the lamp, one
//! Matrix line, the arrival greeting, the speech collector's pause. It also lights the lamp at
//! sunset when he is home. See `docs/voice/presence.md` for the rules and the settings.
//!
//! - [`cli`] and [`commands`]: the command line, and the commands with the text they print;
//! - [`tick`]: one decision and its actions; [`decide`]: the pure rules; [`sun`]: sunset;
//! - [`system`]: the signals and actions as a trait, [`system::RealSystem`] runs the tools;
//! - [`net`], [`state`], [`config`], [`clock`], [`run`], [`pytext`], [`help`]: the pieces.

pub mod announce;
pub mod cli;
pub mod clock;
pub mod commands;
pub mod config;
pub mod decide;
pub mod help;
pub mod isodate;
pub mod net;
pub mod pytext;
pub mod run;
pub mod state;
pub mod sun;
pub mod system;
pub mod tick;
