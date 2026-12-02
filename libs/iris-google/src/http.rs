//! The one place that opens a socket.
//!
//! Every request in this crate, to the token endpoint or to an MCP server, goes through
//! [`Http::post`]. It checks the URL first ([`crate::config::check_url`]: `https` to Google, or
//! `http` to `127.0.0.1`), never follows a redirect (a redirect could carry a bearer token to
//! another host), applies connect, response and body timeouts, and caps how much of an answer
//! it reads. A failure is turned into one of this crate's errors; the `ureq` error is never
//! passed on, because its text is not under this crate's control.

use crate::config::{check_url, Config};
use crate::error::{Error, Transport};
use crate::secret::{clean, scrub};
use serde_json::Value;
use std::fmt;
use std::io::{self, Read};

/// How much of an error body is read: enough for a Google error object, no more.
const ERROR_BODY_BYTES: u64 = 64 * 1024;

/// The reply to a request, with its body still unread.
pub struct Response {
    /// The HTTP status.
    pub status: u16,
    /// The media type of the body, lower case, without parameters (`application/json`).
    pub content_type: String,
    /// The `Mcp-Session-Id` header, when the server sent one.
    pub session_id: Option<String>,
    /// The host (and port) that answered, for messages.
    pub host: String,
    /// The body, which errors when it grows past the size cap.
    pub body: Capped<ureq::BodyReader<'static>>,
}

/// The answer is larger than the cap. Carried inside an `io::Error`.
#[derive(Debug)]
struct TooLarge(usize);

impl fmt::Display for TooLarge {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "more than {} bytes", self.0)
    }
}

impl std::error::Error for TooLarge {}

/// A reader that fails with [`TooLarge`] when more than `cap` bytes come out of it.
pub struct Capped<R> {
    inner: R,
    seen: usize,
    cap: usize,
}

impl<R: Read> Capped<R> {
    /// Cap `inner` at `cap` bytes.
    pub fn new(inner: R, cap: usize) -> Capped<R> {
        Capped {
            inner,
            seen: 0,
            cap,
        }
    }
}

impl<R: Read> Read for Capped<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let room = self.cap.saturating_sub(self.seen);
        let want = buf.len().min(room.saturating_add(1));
        if want == 0 {
            return Ok(0);
        }
        let Some(window) = buf.get_mut(..want) else {
            return Ok(0);
        };
        let got = self.inner.read(window)?;
        self.seen += got;
        if self.seen > self.cap {
            return Err(io::Error::other(TooLarge(self.cap)));
        }
        Ok(got)
    }
}

/// The error for a failed read of a body: a size cap, a timeout, or another network error.
pub fn read_error(host: &str, error: &io::Error) -> Error {
    let problem = if let Some(TooLarge(cap)) = error.get_ref().and_then(|e| e.downcast_ref()) {
        Transport::TooLarge(*cap)
    } else if error.kind() == io::ErrorKind::TimedOut {
        Transport::Timeout
    } else if error.kind() == io::ErrorKind::ConnectionRefused {
        Transport::Refused
    } else {
        Transport::Io(error.kind())
    };
    Error::Transport {
        host: host.to_owned(),
        problem,
    }
}

/// Read a body to the end.
pub fn read_all<R: Read>(host: &str, body: &mut R) -> Result<Vec<u8>, Error> {
    let mut bytes = Vec::new();
    body.read_to_end(&mut bytes)
        .map_err(|e| read_error(host, &e))?;
    Ok(bytes)
}

fn classify(error: &ureq::Error) -> Transport {
    match error {
        ureq::Error::Timeout(_) => Transport::Timeout,
        ureq::Error::HostNotFound => Transport::NotFound,
        ureq::Error::Io(e) if e.kind() == io::ErrorKind::ConnectionRefused => Transport::Refused,
        ureq::Error::Io(e) if e.kind() == io::ErrorKind::TimedOut => Transport::Timeout,
        ureq::Error::Io(e) => Transport::Io(e.kind()),
        ureq::Error::ConnectionFailed => Transport::Refused,
        ureq::Error::Tls(_) | ureq::Error::Rustls(_) => {
            Transport::Tls(clean(&error.to_string(), 160))
        }
        _ => Transport::Other,
    }
}

/// The HTTP client of this crate.
#[derive(Debug)]
pub struct Http {
    agent: ureq::Agent,
    max_bytes: usize,
}

impl Http {
    /// A client with the timeouts and size cap of `config`. The URLs in `config` are checked
    /// here, so a bad one is an error before any request.
    pub fn new(config: &Config) -> Result<Http, Error> {
        config.validate()?;
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .timeout_connect(Some(config.connect_timeout))
            .timeout_send_request(Some(config.response_timeout))
            .timeout_send_body(Some(config.response_timeout))
            .timeout_recv_response(Some(config.response_timeout))
            .timeout_recv_body(Some(config.body_timeout))
            .http_status_as_error(false)
            .max_redirects(0)
            .max_redirects_will_error(false)
            .proxy(None)
            .https_only(false)
            .user_agent(format!("{}/{}", config.client_name, config.client_version))
            .build()
            .into();
        Ok(Http {
            agent,
            max_bytes: config.max_response_bytes,
        })
    }

    /// POST `body` to `url` with `headers`. A redirect is an error. `url` must pass
    /// [`check_url`]; nothing is sent otherwise.
    pub fn post(
        &self,
        url: &str,
        headers: &[(&str, &str)],
        body: &[u8],
    ) -> Result<Response, Error> {
        let endpoint = check_url(url).map_err(Error::Config)?;
        let host = endpoint.authority();
        let mut request = self.agent.post(url);
        for (name, value) in headers {
            request = request.header(*name, *value);
        }
        let response = request.send(body).map_err(|e| Error::Transport {
            host: host.clone(),
            problem: classify(&e),
        })?;
        let status = response.status().as_u16();
        if (300..400).contains(&status) {
            return Err(Error::Transport {
                host,
                problem: Transport::Redirect,
            });
        }
        let header = |name: &str| {
            response
                .headers()
                .get(name)
                .and_then(|v| v.to_str().ok())
                .map(str::to_owned)
        };
        let content_type = header("content-type")
            .unwrap_or_default()
            .split(';')
            .next()
            .unwrap_or_default()
            .trim()
            .to_ascii_lowercase();
        let session_id = header("mcp-session-id");
        let reader = response.into_body().into_reader();
        Ok(Response {
            status,
            content_type,
            session_id,
            host,
            body: Capped::new(reader, self.max_bytes),
        })
    }
}

/// The error for an HTTP error status: the status, the host, and the error class and message
/// the body names, with every secret the request carried scrubbed out.
///
/// Google's error bodies come in two shapes: `{"error": {"code", "message", "status",
/// "details": [{"reason"}]}}` (the APIs and the MCP servers) and `{"error": "invalid_grant",
/// "error_description": "..."}` (the token endpoint). Anything else (HTML, plain text) is
/// reported by its status alone, so arbitrary text from the network never reaches a message.
pub fn http_error(response: Response, secrets: &[&str]) -> Error {
    let Response {
        status, host, body, ..
    } = response;
    let mut bytes = Vec::new();
    let _ = body.take(ERROR_BODY_BYTES).read_to_end(&mut bytes);
    let (class, message) = describe_error_body(&bytes);
    Error::Http {
        status,
        host,
        class: scrub(&clean(&class, 80), secrets),
        message: scrub(&clean(&message, 300), secrets),
    }
}

/// The class and message an error body names; both empty when it names none.
pub fn describe_error_body(bytes: &[u8]) -> (String, String) {
    let Ok(value) = serde_json::from_slice::<Value>(bytes) else {
        return (String::new(), String::new());
    };
    let text = |v: Option<&Value>| v.and_then(Value::as_str).unwrap_or_default().to_owned();
    match value.get("error") {
        Some(Value::String(code)) => (code.clone(), text(value.get("error_description"))),
        Some(error @ Value::Object(_)) => {
            let status = text(error.get("status"));
            let reason = error
                .get("details")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .find_map(|d| d.get("reason").and_then(Value::as_str))
                .unwrap_or_default();
            let class = match (status.is_empty(), reason.is_empty()) {
                (false, false) => format!("{status}/{reason}"),
                (false, true) => status,
                (true, _) => reason.to_owned(),
            };
            (class, text(error.get("message")))
        }
        _ => (String::new(), String::new()),
    }
}

#[cfg(test)]
mod tests {
    use super::{describe_error_body, read_all, read_error, Capped, TooLarge};
    use crate::error::{Error, Transport};
    use std::io::{Cursor, Read};

    #[test]
    fn a_body_within_the_cap_is_read_whole() {
        let mut body = Capped::new(Cursor::new(vec![7u8; 100]), 100);
        assert_eq!(read_all("h", &mut body).unwrap().len(), 100);
    }

    #[test]
    fn a_body_past_the_cap_is_an_error_naming_the_cap() {
        let mut body = Capped::new(Cursor::new(vec![7u8; 101]), 100);
        match read_all("h", &mut body).unwrap_err() {
            Error::Transport {
                problem: Transport::TooLarge(100),
                ..
            } => {}
            other => panic!("{other}"),
        }
        let mut one = [0u8; 1];
        let mut empty = Capped::new(Cursor::new(Vec::<u8>::new()), 0);
        assert_eq!(empty.read(&mut one).unwrap(), 0);
        let mut over = Capped::new(Cursor::new(vec![1u8]), 0);
        let error = over.read(&mut one).unwrap_err();
        assert!(error.get_ref().is_some_and(|e| e.is::<TooLarge>()));
        assert!(matches!(
            read_error("h", &error),
            Error::Transport {
                problem: Transport::TooLarge(0),
                ..
            }
        ));
    }

    #[test]
    fn google_api_errors_give_status_reason_and_message() {
        let body = br#"{"error":{"code":403,"message":"Gmail MCP API has not been used","status":"PERMISSION_DENIED","details":[{"@type":"x","reason":"SERVICE_DISABLED"}]}}"#;
        assert_eq!(
            describe_error_body(body),
            (
                "PERMISSION_DENIED/SERVICE_DISABLED".to_owned(),
                "Gmail MCP API has not been used".to_owned()
            )
        );
    }

    #[test]
    fn token_endpoint_errors_give_the_code_and_description() {
        let body = br#"{"error":"invalid_grant","error_description":"Bad Request"}"#;
        assert_eq!(
            describe_error_body(body),
            ("invalid_grant".to_owned(), "Bad Request".to_owned())
        );
    }

    #[test]
    fn anything_else_names_nothing() {
        for body in [
            &b"<html>Not Found</html>"[..],
            b"",
            b"{}",
            b"[]",
            b"{\"error\":7}",
        ] {
            assert_eq!(describe_error_body(body), (String::new(), String::new()));
        }
    }
}
