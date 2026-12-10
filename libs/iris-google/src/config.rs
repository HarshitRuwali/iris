//! The endpoints and limits every network-facing function takes, and the rule about which URLs
//! it will talk to.
//!
//! The defaults are Google's. Tests (and the `IRIS_GOOGLE_*` overrides of the command) point
//! them at a fake server on `127.0.0.1`. [`check_url`] is the one gate: a URL must be `https`
//! to a Google host (`googleapis.com`, `google.com` and their subdomains), or `http` to the
//! literal `127.0.0.1`. Anything else is refused before a socket is opened, so a bearer token or
//! the client secret can only go to Google or to the machine itself.

use crate::error::Error;
use std::time::Duration;

/// Google's authorization endpoint for installed applications.
pub const AUTH_URL: &str = "https://accounts.google.com/o/oauth2/v2/auth";
/// Google's token endpoint.
pub const TOKEN_URL: &str = "https://oauth2.googleapis.com/token";
/// The Gmail MCP server, in the variant for hosts without form elicitation (a headless job).
pub const GMAIL_MCP_URL: &str = "https://gmailmcp.googleapis.com/mcp/v1self";
/// The Calendar MCP server. Google documents only `/mcp/v1` for Calendar; the `/mcp/v1self`
/// variant exists for Gmail and is not confirmed for Calendar, so it is not the default. A
/// client that declares no elicitation capability gets the same refusal on both when a call
/// needs an approval, which this crate reports as [`Error::NeedsApproval`].
pub const CALENDAR_MCP_URL: &str = "https://calendarmcp.googleapis.com/mcp/v1";
/// The Tasks MCP server, in the variant without form elicitation (like Gmail's, for a headless
/// job). It also leaves out `delete_task`, which this crate never calls.
pub const TASKS_MCP_URL: &str = "https://tasksmcp.googleapis.com/mcp/v1self";

/// Endpoints, timeouts and limits.
#[derive(Debug, Clone)]
pub struct Config {
    /// Where the user is sent to sign in.
    pub auth_url: String,
    /// Where codes and refresh tokens are exchanged.
    pub token_url: String,
    /// The Gmail MCP endpoint.
    pub gmail_mcp_url: String,
    /// The Calendar MCP endpoint.
    pub calendar_mcp_url: String,
    /// The Tasks MCP endpoint.
    pub tasks_mcp_url: String,
    /// How long to wait for a connection.
    pub connect_timeout: Duration,
    /// How long to wait for the first byte of an answer.
    pub response_timeout: Duration,
    /// How long to wait while reading an answer.
    pub body_timeout: Duration,
    /// The most bytes of one answer that are read; a larger one is an error.
    pub max_response_bytes: usize,
    /// The client name sent in `initialize`. Generic on purpose: it names no person or project.
    pub client_name: String,
    /// The client version sent in `initialize`.
    pub client_version: String,
}

impl Default for Config {
    fn default() -> Config {
        Config {
            auth_url: AUTH_URL.to_owned(),
            token_url: TOKEN_URL.to_owned(),
            gmail_mcp_url: GMAIL_MCP_URL.to_owned(),
            calendar_mcp_url: CALENDAR_MCP_URL.to_owned(),
            tasks_mcp_url: TASKS_MCP_URL.to_owned(),
            connect_timeout: Duration::from_secs(10),
            response_timeout: Duration::from_secs(60),
            body_timeout: Duration::from_secs(120),
            max_response_bytes: 64 * 1024 * 1024,
            client_name: "headless-mcp-client".to_owned(),
            client_version: "0.1".to_owned(),
        }
    }
}

impl Config {
    /// Refuse a configuration with a URL [`check_url`] does not allow.
    pub fn validate(&self) -> Result<(), Error> {
        for (what, url) in [
            ("auth_url", &self.auth_url),
            ("token_url", &self.token_url),
            ("gmail_mcp_url", &self.gmail_mcp_url),
            ("calendar_mcp_url", &self.calendar_mcp_url),
            ("tasks_mcp_url", &self.tasks_mcp_url),
        ] {
            check_url(url).map_err(|why| Error::Config(format!("{what}: {why}")))?;
        }
        Ok(())
    }
}

/// The parts of an allowed URL.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Endpoint {
    /// `true` for `https`, `false` for `http` (loopback only).
    pub secure: bool,
    /// The lower-case host.
    pub host: String,
    /// The port, when the URL names one.
    pub port: Option<u16>,
}

impl Endpoint {
    /// `host` or `host:port`, for messages.
    pub fn authority(&self) -> String {
        match self.port {
            Some(port) => format!("{}:{port}", self.host),
            None => self.host.clone(),
        }
    }
}

fn is_google_host(host: &str) -> bool {
    ["googleapis.com", "google.com"]
        .iter()
        .any(|domain| host == *domain || host.ends_with(&format!(".{domain}")))
}

/// The scheme of `url` (`true` for `https`) and what follows it.
fn split_scheme(url: &str) -> Result<(bool, &str), String> {
    if let Some(rest) = url.strip_prefix("https://") {
        Ok((true, rest))
    } else if let Some(rest) = url.strip_prefix("http://") {
        Ok((false, rest))
    } else {
        Err("the URL must start with https:// (or http:// for 127.0.0.1)".to_owned())
    }
}

/// The authority of `rest` (up to the first `/`, `?` or `#`), refused when it could hide another
/// host: user information, brackets, a backslash, white space or control characters.
fn authority_of(rest: &str) -> Result<&str, String> {
    let authority = rest.split(['/', '?', '#']).next().unwrap_or_default();
    let odd = authority.is_empty()
        || authority.contains(['@', '\\', '['])
        || authority
            .chars()
            .any(|c| c.is_whitespace() || c.is_control());
    if odd {
        Err("the URL has no usable host".to_owned())
    } else {
        Ok(authority)
    }
}

/// The lower-case host and the port of an authority.
fn host_and_port(authority: &str) -> Result<(String, Option<u16>), String> {
    let (host, port) = match authority.rsplit_once(':') {
        Some((host, port)) => match port.parse::<u16>() {
            Ok(port) if port > 0 => (host, Some(port)),
            _ => return Err("the URL has a bad port".to_owned()),
        },
        None => (authority, None),
    };
    let host = host.to_ascii_lowercase();
    let host_ok = !host.is_empty()
        && host
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-');
    if host_ok {
        Ok((host, port))
    } else {
        Err("the URL has a bad host".to_owned())
    }
}

/// Allow `https` to a Google host and `http` to `127.0.0.1`; refuse everything else, with the
/// reason.
pub fn check_url(url: &str) -> Result<Endpoint, String> {
    let (secure, rest) = split_scheme(url)?;
    let (host, port) = host_and_port(authority_of(rest)?)?;
    match (secure, host.as_str()) {
        (false, "127.0.0.1") => Ok(Endpoint { secure, host, port }),
        (false, _) => Err("plain http is only allowed for 127.0.0.1".to_owned()),
        (true, h) if is_google_host(h) => Ok(Endpoint { secure, host, port }),
        (true, _) => Err("https is only allowed to Google hosts".to_owned()),
    }
}

#[cfg(test)]
mod tests {
    use super::{check_url, Config};

    #[test]
    fn google_https_and_loopback_http_pass() {
        for url in [
            "https://gmailmcp.googleapis.com/mcp/v1self",
            "https://calendarmcp.googleapis.com/mcp/v1",
            "https://tasksmcp.googleapis.com/mcp/v1self",
            "https://accounts.google.com/o/oauth2/v2/auth",
            "https://oauth2.googleapis.com/token",
            "https://GOOGLEAPIS.com/x",
            "http://127.0.0.1:8080/mcp",
            "http://127.0.0.1/x",
        ] {
            assert!(check_url(url).is_ok(), "{url}");
        }
        assert_eq!(
            check_url("http://127.0.0.1:8080/x").map(|e| e.authority()),
            Ok("127.0.0.1:8080".to_owned())
        );
    }

    #[test]
    fn everything_else_is_refused() {
        for url in [
            "http://gmailmcp.googleapis.com/mcp/v1",
            "http://localhost:8080/x",
            "http://127.0.0.2/x",
            "http://10.0.0.1/x",
            "https://example.com/x",
            "https://googleapis.com.example.com/x",
            "https://evilgoogleapis.com/x",
            "https://accounts.google.com@example.com/x",
            "https://example.com/.googleapis.com",
            "https://127.0.0.1:8443/x",
            "ftp://accounts.google.com/x",
            "accounts.google.com/x",
            "https:///x",
            "https://accounts.google.com:0/x",
            "https://accounts.google.com:abc/x",
            "https://[::1]/x",
            "https://acc ounts.google.com/x",
            "",
        ] {
            assert!(check_url(url).is_err(), "{url}");
        }
    }

    #[test]
    fn the_default_configuration_is_valid_and_a_bad_url_is_named() {
        assert!(Config::default().validate().is_ok());
        let bad = Config {
            token_url: "http://example.com/token".to_owned(),
            ..Config::default()
        };
        let error = bad.validate().unwrap_err().to_string();
        assert!(error.contains("token_url"), "{error}");
    }
}
