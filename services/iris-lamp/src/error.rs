//! The one error of the program: a bad command, a missing setting or a lamp that did not
//! answer. The text is for the person; the code is the exit status.

use std::fmt;

/// What kind of failure it was; a program that did not finish in time is told apart because the
/// connect step words it differently.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Plain,
    Timeout,
}

/// A bad command (status 2), a missing setting (2) or a lamp that did not answer (1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LampError {
    pub text: String,
    pub code: u8,
    pub kind: Kind,
}

impl LampError {
    /// An error with exit status `code`.
    pub fn new(text: impl Into<String>, code: u8) -> LampError {
        LampError {
            text: text.into(),
            code,
            kind: Kind::Plain,
        }
    }

    /// A bad command or setting: status 2.
    pub fn usage(text: impl Into<String>) -> LampError {
        LampError::new(text, 2)
    }

    /// A lamp or Bluetooth failure: status 1.
    pub fn lamp(text: impl Into<String>) -> LampError {
        LampError::new(text, 1)
    }

    /// A program that did not finish in time (status 1).
    pub fn timeout(text: impl Into<String>) -> LampError {
        LampError {
            kind: Kind::Timeout,
            ..LampError::lamp(text)
        }
    }

    /// Whether a program did not finish in time.
    pub fn is_timeout(&self) -> bool {
        self.kind == Kind::Timeout
    }
}

impl fmt::Display for LampError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.text)
    }
}

impl std::error::Error for LampError {}

/// One line to stderr, which is the journal under systemd.
pub fn log(text: &str) {
    use std::io::Write;
    let mut err = std::io::stderr().lock();
    let _ = writeln!(err, "iris-lamp: {text}");
    let _ = err.flush();
}
