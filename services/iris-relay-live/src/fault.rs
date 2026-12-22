//! What went wrong, named the way the journal has always named it.
//!
//! The Python relay logs a failure by the name of its exception (`fast: off for 60 s: OSError:
//! HTTP 500`), and people and programs read those lines, so a failure here carries that name. The
//! name also decides what is said aloud: only a failure to reach the agent gateway may say so.

use std::io;

/// A failure: its kind (the exception name of the journal) and what it says. The text may hold
/// an address or a status, never his words.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Fault {
    pub kind: &'static str,
    pub text: String,
    /// The HTTP status of a refused request, 0 for any other failure.
    pub status: u16,
}

/// A result that fails with a [`Fault`].
pub type Outcome<T> = Result<T, Fault>;

/// The kinds that mean the agent gateway or the network failed.
const GATEWAY: &[&str] = &[
    "URLError",
    "HTTPError",
    "HTTPException",
    "IncompleteRead",
    "RemoteDisconnected",
    "ConnectionRefusedError",
    "ConnectionResetError",
    "BrokenPipeError",
    "TimeoutError",
];

impl Fault {
    pub fn new(kind: &'static str, text: impl Into<String>) -> Fault {
        Fault {
            kind,
            text: text.into(),
            status: 0,
        }
    }

    /// A reply with a status that is not a success.
    pub fn http(status: u16) -> Fault {
        Fault {
            kind: "HTTPError",
            text: format!("HTTP Error {status}"),
            status,
        }
    }

    /// A gateway or network failure, the kind she says went wrong reaching Hermes.
    pub fn is_gateway(&self) -> bool {
        GATEWAY.contains(&self.kind)
    }

    pub fn is_timeout(&self) -> bool {
        self.kind == "TimeoutError"
    }
}

impl std::fmt::Display for Fault {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.text.is_empty() {
            return f.write_str(self.kind);
        }
        write!(f, "{}: {}", self.kind, self.text)
    }
}

impl std::error::Error for Fault {}

/// The exception name Python gives an I/O error of this kind.
pub fn io_kind(e: &io::Error) -> &'static str {
    match e.kind() {
        io::ErrorKind::NotFound => "FileNotFoundError",
        io::ErrorKind::PermissionDenied => "PermissionError",
        io::ErrorKind::ConnectionRefused => "ConnectionRefusedError",
        io::ErrorKind::ConnectionReset => "ConnectionResetError",
        io::ErrorKind::BrokenPipe => "BrokenPipeError",
        io::ErrorKind::AlreadyExists => "FileExistsError",
        io::ErrorKind::IsADirectory => "IsADirectoryError",
        // a socket read past its timeout is WouldBlock on Linux
        io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => "TimeoutError",
        io::ErrorKind::UnexpectedEof => "IncompleteRead",
        io::ErrorKind::InvalidData => "UnicodeDecodeError",
        _ => "OSError",
    }
}

impl From<io::Error> for Fault {
    fn from(e: io::Error) -> Fault {
        let fault = Fault::new(io_kind(&e), e.to_string());
        if fault.is_timeout() {
            // the system's own text is "Resource temporarily unavailable"
            return Fault::new(fault.kind, "timed out");
        }
        fault
    }
}

impl From<serde_json::Error> for Fault {
    fn from(e: serde_json::Error) -> Fault {
        Fault::new("JSONDecodeError", e.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_network_failure_blames_hermes() {
        assert!(Fault::http(500).is_gateway());
        assert!(Fault::from(io::Error::from(io::ErrorKind::ConnectionRefused)).is_gateway());
        assert!(Fault::from(io::Error::from(io::ErrorKind::WouldBlock)).is_timeout());
        let silence = Fault::from(io::Error::from_raw_os_error(libc::EAGAIN));
        assert_eq!(silence.to_string(), "TimeoutError: timed out");
        assert!(!Fault::from(io::Error::from(io::ErrorKind::NotFound)).is_gateway());
        let bad = serde_json::from_str::<serde_json::Value>("{").unwrap_err();
        assert!(!Fault::from(bad).is_gateway());
    }
}
