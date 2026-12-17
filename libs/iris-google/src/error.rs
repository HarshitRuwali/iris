//! The errors of this crate.
//!
//! No error holds a token, a code, a client secret or an `Authorization` header. A message that
//! comes from a server (an OAuth error description, an HTTP error body, a tool error) is cut to
//! a short length, stripped of control characters and scrubbed of every secret the request
//! carried before it is stored here, so printing one with `{}` or `{:?}` is always safe.

use crate::scope::{short, TokenKind};
use std::fmt;
use std::io;
use std::path::PathBuf;

/// A scope set that a token of this kind may not carry.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScopeProblem {
    /// The token that was refused.
    pub kind: TokenKind,
    /// Scopes the token has that it may not.
    pub extra: Vec<String>,
    /// Scopes it must have and has not.
    pub missing: Vec<String>,
}

/// What is wrong with a file under the account directory.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FileProblem {
    /// There is no such file.
    Missing,
    /// It is not a regular file.
    NotAFile,
    /// Group or others can read or write it; carries the permission bits.
    TooOpen(u32),
    /// It is larger than any real credential file.
    TooLarge,
    /// It does not hold what it should; carries what is wrong.
    Malformed(&'static str),
    /// The file system said no.
    Io(io::ErrorKind),
}

/// Why a request never got an HTTP answer, or its answer could not be read whole.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Transport {
    /// A connect or read timeout.
    Timeout,
    /// The server refused the connection.
    Refused,
    /// The host name did not resolve.
    NotFound,
    /// The TLS handshake failed; carries the library's reason.
    Tls(String),
    /// Another network error.
    Io(io::ErrorKind),
    /// The answer is larger than the size cap (bytes).
    TooLarge(usize),
    /// A redirect, which is never followed because it could carry the token elsewhere.
    Redirect,
    /// Anything else.
    Other,
}

/// What went wrong in a sign-in.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SignInProblem {
    /// The redirect carried another `state` than the sign-in that is waiting.
    StateMismatch,
    /// The redirect carried no `state`.
    StateMissing,
    /// The redirect carried no `code`.
    NoCode,
    /// Google reported an error instead of a code; carries its code (`access_denied`).
    Denied(String),
    /// The token reply had no refresh token.
    NoRefreshToken,
    /// Nothing came back in time.
    Timeout,
    /// The loopback listener could not be set up or run.
    Listen(io::ErrorKind),
    /// The pasted text is not a redirect URL.
    BadRedirect(&'static str),
}

/// Everything that can go wrong.
#[derive(Debug)]
pub enum Error {
    /// A setting that is not allowed, such as a URL that is neither Google's nor loopback.
    Config(String),
    /// An argument that is not valid, such as a message id or a time.
    Input(String),
    /// A file under the account directory.
    File {
        /// The file.
        path: PathBuf,
        /// What is wrong with it.
        problem: FileProblem,
    },
    /// A token whose scopes are not allowed.
    Scope(ScopeProblem),
    /// The token lacks the scope a tool needs.
    ScopeMissing {
        /// The tool.
        tool: String,
        /// The kind of token that lacks it.
        kind: TokenKind,
        /// Any one of these would do.
        needs: Vec<String>,
    },
    /// A sign-in that did not complete.
    SignIn(SignInProblem),
    /// An HTTP error status, from the token endpoint or an MCP server.
    Http {
        /// The status.
        status: u16,
        /// The host that answered.
        host: String,
        /// The error class the body names (`PERMISSION_DENIED`, `invalid_grant`), or empty.
        class: String,
        /// The body's message, cleaned and scrubbed.
        message: String,
    },
    /// No usable HTTP answer.
    Transport {
        /// The host.
        host: String,
        /// Why.
        problem: Transport,
    },
    /// The server's answer is not what the protocol says.
    Protocol(String),
    /// A JSON-RPC error object.
    JsonRpc {
        /// Its code.
        code: i64,
        /// Its message, cleaned and scrubbed.
        message: String,
    },
    /// A tool ran and reported an error (`isError`).
    Tool {
        /// The error reason Google names (`UserDeniedAction`, `AdminPolicyBlock`), when it does.
        reason: Option<String>,
        /// The tool's text, cleaned and scrubbed.
        message: String,
    },
    /// The server asks for a human approval (form elicitation). Never granted here.
    NeedsApproval(String),
    /// The tool is not on the allowlist of this kind of token. Nothing was sent.
    Refused {
        /// The tool.
        tool: String,
        /// The token kind that may not call it.
        kind: TokenKind,
    },
    /// HTTP 401 again after one refresh.
    Unauthorized {
        /// The host.
        host: String,
    },
    /// The server forgot the session (HTTP 404 on a request that carried one).
    SessionExpired,
    /// `create_event` cannot check for a duplicate on this calendar.
    DuplicateCheckUnavailable {
        /// The calendar asked for.
        calendar: String,
    },
}

impl Error {
    /// A short stable name for the kind of error, for the JSON output.
    pub fn class(&self) -> &'static str {
        self.local_class()
            .or_else(|| self.remote_class())
            .unwrap_or("other")
    }

    /// The class of an error that comes from this side: settings, input, files, safety rules.
    fn local_class(&self) -> Option<&'static str> {
        Some(match self {
            Error::Config(_) => "config",
            Error::Input(_) => "input",
            Error::File { .. } => "file",
            Error::Scope(_) => "scope",
            Error::ScopeMissing { .. } => "scope-missing",
            Error::Refused { .. } => "refused",
            Error::DuplicateCheckUnavailable { .. } => "duplicate-check",
            _ => return None,
        })
    }

    /// The class of an error that comes from the exchange with Google.
    fn remote_class(&self) -> Option<&'static str> {
        Some(match self {
            Error::SignIn(_) => "sign-in",
            Error::Http { .. } => "http",
            Error::Transport { .. } => "transport",
            Error::Protocol(_) => "protocol",
            Error::JsonRpc { .. } => "jsonrpc",
            Error::Tool { .. } => "tool",
            Error::NeedsApproval(_) => "needs-approval",
            Error::Unauthorized { .. } => "unauthorized",
            Error::SessionExpired => "session",
            _ => return None,
        })
    }

    /// The HTTP status behind this error, when it has one.
    pub fn http_status(&self) -> Option<u16> {
        match self {
            Error::Http { status, .. } => Some(*status),
            Error::Unauthorized { .. } => Some(401),
            _ => None,
        }
    }
}

impl fmt::Display for FileProblem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            FileProblem::Missing => f.write_str("not found"),
            FileProblem::NotAFile => f.write_str("is not a regular file"),
            FileProblem::TooOpen(mode) => write!(
                f,
                "can be read by group or others (mode {mode:03o}); run chmod 600 on it"
            ),
            FileProblem::TooLarge => f.write_str("is too large to be a credential file"),
            FileProblem::Malformed(what) => write!(f, "is not valid: {what}"),
            FileProblem::Io(kind) => write!(f, "cannot be accessed: {kind}"),
        }
    }
}

impl fmt::Display for Transport {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Transport::Timeout => f.write_str("timed out"),
            Transport::Refused => f.write_str("connection refused"),
            Transport::NotFound => f.write_str("host not found"),
            Transport::Tls(reason) => write!(f, "TLS error: {reason}"),
            Transport::Io(kind) => write!(f, "network error: {kind}"),
            Transport::TooLarge(cap) => write!(f, "the answer is larger than the {cap} byte cap"),
            Transport::Redirect => f.write_str("answered with a redirect, which is never followed"),
            Transport::Other => f.write_str("the request failed"),
        }
    }
}

impl fmt::Display for SignInProblem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SignInProblem::StateMismatch => f.write_str(
                "the redirect belongs to another sign-in (state mismatch); nothing was stored",
            ),
            SignInProblem::StateMissing => {
                f.write_str("the redirect carried no state; refusing it")
            }
            SignInProblem::NoCode => f.write_str("the redirect carried no authorization code"),
            SignInProblem::Denied(code) => write!(f, "Google reported {code} instead of a code"),
            SignInProblem::NoRefreshToken => f.write_str(
                "Google returned no refresh token; remove the app at \
                 https://myaccount.google.com/permissions and sign in again",
            ),
            SignInProblem::Timeout => {
                f.write_str("no redirect arrived in time; nothing was stored")
            }
            SignInProblem::Listen(kind) => write!(f, "the loopback listener failed: {kind}"),
            SignInProblem::BadRedirect(why) => write!(f, "not a redirect URL: {why}"),
        }
    }
}

fn names(scopes: &[String]) -> String {
    scopes
        .iter()
        .map(|s| short(s).to_owned())
        .collect::<Vec<_>>()
        .join(", ")
}

fn fmt_scope(f: &mut fmt::Formatter<'_>, problem: &ScopeProblem) -> fmt::Result {
    write!(f, "refused the {} token", problem.kind.label())?;
    if !problem.extra.is_empty() {
        write!(
            f,
            ": it carries scopes it may not ({})",
            names(&problem.extra)
        )?;
    }
    if !problem.missing.is_empty() {
        write!(f, ": it lacks {}", names(&problem.missing))?;
    }
    f.write_str("; nothing was written")
}

fn fmt_http(
    f: &mut fmt::Formatter<'_>,
    status: u16,
    host: &str,
    class: &str,
    message: &str,
) -> fmt::Result {
    write!(f, "HTTP {status}")?;
    if !class.is_empty() {
        write!(f, " {class}")?;
    }
    write!(f, " from {host}")?;
    if !message.is_empty() {
        write!(f, ": {message}")?;
    }
    Ok(())
}

fn fmt_tool(f: &mut fmt::Formatter<'_>, reason: Option<&str>, message: &str) -> fmt::Result {
    f.write_str("tool error")?;
    if let Some(reason) = reason {
        write!(f, " ({reason})")?;
    }
    write!(f, ": {message}")
}

impl Error {
    /// The text of an error that comes from this side; `None` for the others.
    fn fmt_local(&self, f: &mut fmt::Formatter<'_>) -> Option<fmt::Result> {
        Some(match self {
            Error::Config(what) => write!(f, "configuration: {what}"),
            Error::Input(what) => f.write_str(what),
            Error::File { path, problem } => write!(f, "{}: {problem}", path.display()),
            Error::Scope(problem) => fmt_scope(f, problem),
            Error::ScopeMissing { tool, needs, .. } => write!(
                f,
                "the token has no scope for {tool} (needs {}); sign in again and grant it",
                names(needs)
            ),
            Error::Refused { tool, kind } => write!(
                f,
                "tool {tool} is refused: a {} token may not call it; nothing was sent",
                kind.label()
            ),
            Error::DuplicateCheckUnavailable { calendar } => write!(
                f,
                "cannot create an event on calendar {calendar}: the duplicate check \
                 (search_events) only covers the primary calendar, so nothing was created"
            ),
            _ => return None,
        })
    }

    /// The text of an error that comes from the exchange with Google; `None` for the others.
    fn fmt_remote(&self, f: &mut fmt::Formatter<'_>) -> Option<fmt::Result> {
        Some(match self {
            Error::SignIn(problem) => write!(f, "sign-in: {problem}"),
            Error::Http {
                status,
                host,
                class,
                message,
            } => fmt_http(f, *status, host, class, message),
            Error::Transport { host, problem } => write!(f, "{host}: {problem}"),
            Error::Protocol(what) => write!(f, "unexpected answer: {what}"),
            Error::JsonRpc { code, message } => write!(f, "JSON-RPC error {code}: {message}"),
            Error::Tool { reason, message } => fmt_tool(f, reason.as_deref(), message),
            Error::NeedsApproval(detail) => write!(
                f,
                "the server needs a human approval, which this client never gives: {detail}"
            ),
            Error::Unauthorized { host } => {
                write!(f, "HTTP 401 from {host} again after a token refresh")
            }
            Error::SessionExpired => f.write_str("the server no longer knows the session"),
            _ => return None,
        })
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.fmt_local(f)
            .or_else(|| self.fmt_remote(f))
            .unwrap_or_else(|| f.write_str("unknown error"))
    }
}

impl std::error::Error for Error {}

#[cfg(test)]
mod tests {
    use super::{Error, FileProblem, ScopeProblem, SignInProblem, Transport};
    use crate::scope::TokenKind;
    use std::path::PathBuf;

    /// One error of every kind.
    fn one_of_each() -> Vec<Error> {
        let text = |s: &str| s.to_owned();
        vec![
            Error::Config(text("c")),
            Error::Input(text("i")),
            Error::File {
                path: PathBuf::from("/p"),
                problem: FileProblem::Missing,
            },
            Error::Scope(ScopeProblem {
                kind: TokenKind::Read,
                extra: Vec::new(),
                missing: Vec::new(),
            }),
            Error::ScopeMissing {
                tool: text("t"),
                kind: TokenKind::Read,
                needs: Vec::new(),
            },
            Error::SignIn(SignInProblem::NoCode),
            Error::Http {
                status: 500,
                host: text("h"),
                class: String::new(),
                message: String::new(),
            },
            Error::Transport {
                host: text("h"),
                problem: Transport::Timeout,
            },
            Error::Protocol(text("p")),
            Error::JsonRpc {
                code: 1,
                message: text("m"),
            },
            Error::Tool {
                reason: None,
                message: text("m"),
            },
            Error::NeedsApproval(text("a")),
            Error::Refused {
                tool: text("t"),
                kind: TokenKind::Read,
            },
            Error::Unauthorized { host: text("h") },
            Error::SessionExpired,
            Error::DuplicateCheckUnavailable {
                calendar: text("c"),
            },
        ]
    }

    #[test]
    fn every_kind_of_error_has_its_own_class_and_a_message() {
        let all = one_of_each();
        assert_eq!(all.len(), 16);
        let mut classes: Vec<&str> = all.iter().map(Error::class).collect();
        assert!(!classes.contains(&"other"), "{classes:?}");
        classes.sort_unstable();
        classes.dedup();
        assert_eq!(classes.len(), 16, "each kind has a class of its own");
        for error in &all {
            let shown = error.to_string();
            assert!(!shown.is_empty() && shown != "unknown error", "{error:?}");
        }
    }

    #[test]
    fn messages_name_the_problem_and_the_class_is_stable() {
        let scope = Error::Scope(ScopeProblem {
            kind: TokenKind::Read,
            extra: vec!["https://www.googleapis.com/auth/gmail.modify".to_owned()],
            missing: Vec::new(),
        });
        assert_eq!(scope.class(), "scope");
        let text = scope.to_string();
        assert!(text.contains("gmail.modify") && text.contains("nothing was written"));

        let http = Error::Http {
            status: 403,
            host: "gmailmcp.googleapis.com".to_owned(),
            class: "PERMISSION_DENIED".to_owned(),
            message: "no".to_owned(),
        };
        assert_eq!(
            http.to_string(),
            "HTTP 403 PERMISSION_DENIED from gmailmcp.googleapis.com: no"
        );
        assert_eq!(http.http_status(), Some(403));

        let file = Error::File {
            path: PathBuf::from("/x/client_secret.json"),
            problem: FileProblem::TooOpen(0o644),
        };
        assert!(file.to_string().contains("mode 644"), "{file}");

        let transport = Error::Transport {
            host: "h".to_owned(),
            problem: Transport::TooLarge(10),
        };
        assert!(transport.to_string().contains("10 byte cap"));
    }
}
