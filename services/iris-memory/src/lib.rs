//! iris-memory, the Rust program: the same store, command line, files and replies as
//! `iris_memory_cli.py` and its `iris_memory` package. See services/iris-memory/README.md.

pub mod cli;
pub mod distill;
pub mod guard;
pub mod importer;
pub mod mcp;
pub mod memory;
pub mod models;
pub mod net;
pub mod scope;
pub mod semantic;
pub mod store;

use std::fmt;

/// A failure the command prints as `iris-memory: <message>` and exits 1.
#[derive(Debug)]
pub enum Error {
    Sensitive(&'static str),
    Invalid(String),
    Scope,
    Model(String),
    Distill(String),
    Database(String),
    Other(String),
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Sensitive(category) => {
                write!(f, "refused: the text looks sensitive ({category})")
            }
            Error::Scope => f.write_str("scope must be one of personal, work"),
            Error::Invalid(m)
            | Error::Model(m)
            | Error::Distill(m)
            | Error::Database(m)
            | Error::Other(m) => f.write_str(m),
        }
    }
}

impl From<rusqlite::Error> for Error {
    fn from(e: rusqlite::Error) -> Error {
        Error::Database(e.to_string())
    }
}

pub type Result<T> = std::result::Result<T, Error>;

/// An I/O failure in the words of Python's `OSError`.
pub fn os_error(e: &std::io::Error, path: &std::path::Path) -> Error {
    let text = e.to_string();
    let text = match (e.raw_os_error(), text.split_once(" (os error")) {
        (Some(n), Some((what, _))) => format!("[Errno {n}] {what}"),
        _ => text,
    };
    Error::Other(format!("{text}: '{}'", path.display()))
}

/// A warning on stderr, as the Python logger wrote it.
pub fn warn(message: &str) {
    iris_core::log::write_line(&mut std::io::stderr(), &format!("iris-memory: {message}")).ok();
}
