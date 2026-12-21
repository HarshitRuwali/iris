//! iris-judge in Rust: decides with a local model whether talk the wake rule ignored was meant
//! for Iris. It takes the same decisions from the same settings, prompts and files as
//! `iris_judge.py` beside it, writes the same log, journal and spool lines, and has the same
//! command line. The one difference is how it learns of a new utterance: inotify ([`watch`])
//! instead of listing the day directories every 100 ms.
//!
//! What it does, its modes, settings and files: docs/voice/wake-free.md.

pub mod bench;
pub mod cli;
pub mod config;
pub mod daemon;
pub mod files;
pub mod judge;
pub mod model;
pub mod prune;
pub mod pyfmt;
pub mod report;
pub mod rules;
mod socket;
pub mod spool;
pub mod time;
pub mod watch;
