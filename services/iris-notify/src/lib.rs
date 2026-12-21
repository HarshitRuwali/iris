//! iris-notify, the Rust program: the same command line, state file, routing and journal
//! lines as `iris_notify.py` and its modules. See services/iris-notify/README.md.

pub mod cli;
pub mod config;
pub mod core;
pub mod deps;
pub mod journal;
pub mod sources;
pub mod when;
