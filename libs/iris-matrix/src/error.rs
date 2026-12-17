//! What can go wrong with a post, and the exit status each failure has.
//!
//! The exit codes are the Python client's, one to one:
//!
//! | Code | Meaning | Variant |
//! |---|---|---|
//! | 0 | sent, or for a ping, ready; also a post the gateway queued for a retry (`Delivery::Queued`), or a push that fell back to Matrix (`Delivery::Fallback`) | no error |
//! | 1 | the gateway refused or failed, the exchange failed, or a ping says not ready | [`Error::Refused`], [`Error::Io`] |
//! | 2 | the request was never sent: empty message, bad target, too large | [`Error::Usage`] |
//! | 3 | nothing answers on the socket: it is missing or refuses connections | [`Error::NoGateway`] |
//!
//! `Display` is the text the command prints after `iris-matrix-send: `. None of it holds the
//! message: an error names the socket path, an operating-system error or the gateway's own
//! short reason, never what was being posted.

use crate::target::TargetError;
use std::fmt;
use std::io;
use std::path::PathBuf;

/// The gateway refused or failed, the exchange failed, or a ping says not ready.
pub const EXIT_FAILED: u8 = 1;
/// The request was never sent.
pub const EXIT_USAGE: u8 = 2;
/// Nothing answers on the socket.
pub const EXIT_NO_GATEWAY: u8 = 3;

/// Why a request was not sent.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Usage {
    /// The message is empty or only white space.
    EmptyMessage,
    /// The target is not one the client accepts.
    Target(TargetError),
    /// The request is over 256 KiB once JSON-encoded.
    TooLarge,
    /// The timeout is zero, or too large to count down from now.
    Timeout,
}

impl fmt::Display for Usage {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Usage::EmptyMessage => f.write_str("the message is empty"),
            Usage::Target(e) => e.fmt(f),
            Usage::TooLarge => f.write_str("the message is too large (256 KiB once JSON-encoded)"),
            Usage::Timeout => f.write_str(
                "the timeout must be above zero and small enough to count down from now",
            ),
        }
    }
}

/// Why nothing answers on the socket.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NoGateway {
    /// There is no such file.
    Missing,
    /// The file is there and refuses connections: nobody listens.
    Refusing,
}

impl NoGateway {
    /// The name of the Python exception for the same failure, which the message shows.
    fn python_name(self) -> &'static str {
        match self {
            NoGateway::Missing => "FileNotFoundError",
            NoGateway::Refusing => "ConnectionRefusedError",
        }
    }
}

/// An operating-system failure during the exchange, described the way the Python client does:
/// `<ErrorName>: <detail>`, for example `TimeoutError: timed out`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Transport {
    name: &'static str,
    detail: String,
}

impl Transport {
    /// The name of the Python exception that matches the failure.
    pub fn name(&self) -> &str {
        self.name
    }

    /// What went wrong, as `str(exception)` reads in Python.
    pub fn detail(&self) -> &str {
        &self.detail
    }
}

/// The name of the Python `OSError` subclass for `kind`.
fn python_name(kind: io::ErrorKind) -> &'static str {
    match kind {
        io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => "TimeoutError",
        io::ErrorKind::PermissionDenied => "PermissionError",
        io::ErrorKind::BrokenPipe => "BrokenPipeError",
        io::ErrorKind::ConnectionReset => "ConnectionResetError",
        io::ErrorKind::ConnectionAborted => "ConnectionAbortedError",
        io::ErrorKind::NotADirectory => "NotADirectoryError",
        io::ErrorKind::IsADirectory => "IsADirectoryError",
        io::ErrorKind::Interrupted => "InterruptedError",
        _ => "OSError",
    }
}

/// `str(exception)` for `err`: `timed out`, `[Errno 13] Permission denied`, or the message.
fn python_detail(err: &io::Error) -> String {
    if matches!(
        err.kind(),
        io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock
    ) {
        return "timed out".to_owned();
    }
    match err.raw_os_error() {
        Some(code) => {
            let text = err.to_string();
            let suffix = format!(" (os error {code})");
            format!(
                "[Errno {code}] {}",
                text.strip_suffix(&suffix).unwrap_or(&text)
            )
        }
        None => err.to_string(),
    }
}

impl From<&io::Error> for Transport {
    fn from(err: &io::Error) -> Transport {
        Transport {
            name: python_name(err.kind()),
            detail: python_detail(err),
        }
    }
}

/// A failed post or ping.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Error {
    /// Exit 2: the request was not sent.
    Usage(Usage),
    /// Exit 3: nothing answers on `socket`.
    NoGateway {
        /// The socket that was tried.
        socket: PathBuf,
        /// Missing, or there but refusing connections.
        cause: NoGateway,
    },
    /// Exit 1: the exchange with the gateway failed (a timeout, a reset connection).
    Io(Transport),
    /// Exit 1: the gateway answered that it did not send, or is not ready; this is its reason.
    Refused(String),
}

impl Error {
    /// The exit status of a command that ends with this error.
    pub fn exit_code(&self) -> u8 {
        match self {
            Error::Usage(_) => EXIT_USAGE,
            Error::NoGateway { .. } => EXIT_NO_GATEWAY,
            Error::Io(_) | Error::Refused(_) => EXIT_FAILED,
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Usage(usage) => usage.fmt(f),
            Error::NoGateway { socket, cause } => write!(
                f,
                "no gateway at {} ({}): the Hermes gateway is not running or the matrix-outbox plugin is not \
                 loaded. Not falling back to `hermes send`: a one-shot Hermes process corrupts the gateway's \
                 Matrix encryption device.",
                socket.display(),
                cause.python_name()
            ),
            Error::Io(t) => write!(f, "send failed ({}: {})", t.name, t.detail),
            Error::Refused(reason) => f.write_str(reason),
        }
    }
}

impl std::error::Error for Error {}

impl From<Usage> for Error {
    fn from(usage: Usage) -> Error {
        Error::Usage(usage)
    }
}

#[cfg(test)]
mod tests {
    use super::{
        python_detail, python_name, Error, NoGateway, Transport, Usage, EXIT_FAILED,
        EXIT_NO_GATEWAY, EXIT_USAGE,
    };
    use crate::target::TargetError;
    use std::io;
    use std::path::PathBuf;

    fn io_error(kind: io::ErrorKind) -> Transport {
        Transport::from(&io::Error::from(kind))
    }

    #[test]
    fn each_failure_has_the_python_clients_exit_status() {
        let socket = PathBuf::from("/run/user/1/hermes-matrix-outbox.sock");
        let cases = [
            (Error::Usage(Usage::EmptyMessage), 2),
            (Error::Usage(Usage::TooLarge), 2),
            (Error::Usage(Usage::Target(TargetError::NotMatrix)), 2),
            (Error::Usage(Usage::Timeout), 2),
            (
                Error::NoGateway {
                    socket: socket.clone(),
                    cause: NoGateway::Missing,
                },
                3,
            ),
            (
                Error::NoGateway {
                    socket,
                    cause: NoGateway::Refusing,
                },
                3,
            ),
            (Error::Io(io_error(io::ErrorKind::TimedOut)), 1),
            (Error::Refused("boom".to_owned()), 1),
        ];
        for (error, code) in cases {
            assert_eq!(error.exit_code(), code, "{error}");
        }
        assert_eq!((EXIT_FAILED, EXIT_USAGE, EXIT_NO_GATEWAY), (1, 2, 3));
    }

    #[test]
    fn the_messages_read_as_the_python_client_prints_them() {
        assert_eq!(
            Error::Usage(Usage::EmptyMessage).to_string(),
            "the message is empty"
        );
        assert_eq!(
            Error::Usage(Usage::TooLarge).to_string(),
            "the message is too large (256 KiB once JSON-encoded)"
        );
        assert_eq!(
            Error::Refused("no such room".to_owned()).to_string(),
            "no such room"
        );
        let gone = Error::NoGateway {
            socket: PathBuf::from("/x/s.sock"),
            cause: NoGateway::Missing,
        };
        assert_eq!(
            gone.to_string(),
            "no gateway at /x/s.sock (FileNotFoundError): the Hermes gateway is not running or the matrix-outbox \
             plugin is not loaded. Not falling back to `hermes send`: a one-shot Hermes process corrupts the \
             gateway's Matrix encryption device."
        );
        let refusing = Error::NoGateway {
            socket: PathBuf::from("/x/s.sock"),
            cause: NoGateway::Refusing,
        };
        assert!(refusing.to_string().contains("(ConnectionRefusedError)"));
        let timed_out = Error::Io(io_error(io::ErrorKind::TimedOut));
        assert_eq!(
            timed_out.to_string(),
            "send failed (TimeoutError: timed out)"
        );
    }

    #[test]
    fn an_os_error_is_named_and_worded_like_python() {
        let denied = io::Error::from_raw_os_error(13);
        assert_eq!(python_name(denied.kind()), "PermissionError");
        assert_eq!(python_detail(&denied), "[Errno 13] Permission denied");
        let pipe = io::Error::from_raw_os_error(32);
        assert_eq!(
            (python_name(pipe.kind()), python_detail(&pipe)),
            ("BrokenPipeError", "[Errno 32] Broken pipe".to_owned())
        );
        let reset = io::Error::from_raw_os_error(104);
        assert_eq!(python_name(reset.kind()), "ConnectionResetError");
        // a read timeout on Linux is EAGAIN, which Rust reports as WouldBlock
        let again = io::Error::from_raw_os_error(11);
        assert_eq!(
            (python_name(again.kind()), python_detail(&again)),
            ("TimeoutError", "timed out".to_owned())
        );
        let custom = io::Error::other("something else");
        assert_eq!(
            (python_name(custom.kind()), python_detail(&custom)),
            ("OSError", "something else".to_owned())
        );
        let transport = Transport::from(&denied);
        assert_eq!(
            (transport.name(), transport.detail()),
            ("PermissionError", "[Errno 13] Permission denied")
        );
    }
}
