//! OAuth 2.0 for an installed application, the way Google documents it
//! (<https://developers.google.com/identity/protocols/oauth2/native-app>).
//!
//! Google does not allow the device flow for Gmail or Calendar scopes, and the copy-and-paste
//! out-of-band flow is gone, so a sign-in is a **loopback redirect**: the browser is sent to
//! Google with `redirect_uri=http://127.0.0.1:PORT`, and Google sends it back there with a
//! `code`. Two ways to catch that redirect:
//!
//! - [`Loopback`] listens on `127.0.0.1:PORT` for exactly one request that carries the right
//!   `state`. The browser may be on another machine if `PORT` is forwarded with
//!   `ssh -L PORT:127.0.0.1:PORT`.
//! - [`parse_redirect`] reads the full redirected URL pasted from the browser's address bar
//!   (the page behind it says "unable to connect", and that is fine).
//!
//! Both end in [`SignIn::complete`], which checks the `state`, exchanges the code (with the PKCE
//! verifier), and checks the scopes Google granted against the allowlist for the kind of token
//! being obtained ([`crate::scope::check_scopes`]). A token that fails the check is returned as
//! an error and never reaches the store. The authorization request asks for `access_type=offline`
//! and `prompt=consent` so Google issues a refresh token.

use crate::config::{check_url, Config};
use crate::encode::{base64url_encode, parse_query, pct_encode, query_get};
use crate::error::{Error, SignInProblem};
use crate::http::{http_error, read_all, Http};
use crate::random;
use crate::scope::{check_scopes, TokenKind};
use crate::secret::{ct_eq, Secret};
use crate::store::{Account, ClientSecret, Token};
use crate::time::now_unix;
use serde_json::Value;
use std::fmt;
use std::io::{Read, Write};
use std::net::{Ipv4Addr, SocketAddrV4, TcpListener, TcpStream};
use std::time::{Duration, Instant};

/// The redirect URI of the paste flow: a loopback address nothing is expected to listen on.
pub const PASTE_REDIRECT_URI: &str = "http://127.0.0.1:8765";

/// The longest redirect text accepted.
const MAX_REDIRECT_TEXT: usize = 4096;

/// The `code_challenge` for a PKCE `verifier`: `BASE64URL(SHA256(verifier))`.
pub fn pkce_challenge(verifier: &str) -> String {
    let digest = ring::digest::digest(&ring::digest::SHA256, verifier.as_bytes());
    base64url_encode(digest.as_ref())
}

fn random_text(bytes: usize) -> Result<String, Error> {
    random::token(bytes)
        .map_err(|e| Error::Config(format!("cannot read random bytes: {}", e.kind())))
}

/// What Google sends back to the redirect URI.
pub struct Redirect {
    /// The authorization code.
    pub code: Secret,
    /// The `state` the redirect carried.
    pub state: String,
}

impl fmt::Debug for Redirect {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Redirect")
            .field("code", &self.code)
            .field("state", &"<redacted>")
            .finish()
    }
}

/// An error code from a redirect, fit to print: letters, digits and `_.-`, at most 64.
fn error_code(text: &str) -> String {
    text.chars()
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
        .take(64)
        .collect()
}

fn redirect_from_pairs(pairs: &[(String, String)]) -> Result<Redirect, Error> {
    if let Some(code) = query_get(pairs, "error") {
        return Err(Error::SignIn(SignInProblem::Denied(error_code(code))));
    }
    let state = query_get(pairs, "state")
        .filter(|s| !s.is_empty())
        .ok_or(Error::SignIn(SignInProblem::StateMissing))?;
    let code = query_get(pairs, "code")
        .filter(|c| !c.is_empty())
        .ok_or(Error::SignIn(SignInProblem::NoCode))?;
    Ok(Redirect {
        code: Secret::new(code),
        state: state.to_owned(),
    })
}

/// Read the redirect from pasted text: the full URL (`http://127.0.0.1:8765/?code=...&state=...`),
/// a path with a query, or the bare query. A bare code is not accepted, because the `state` is
/// what ties the redirect to this sign-in.
pub fn parse_redirect(text: &str) -> Result<Redirect, Error> {
    let bad = |why| Error::SignIn(SignInProblem::BadRedirect(why));
    let text = text.trim();
    if text.is_empty() {
        return Err(bad("empty"));
    }
    if text.len() > MAX_REDIRECT_TEXT {
        return Err(bad("too long"));
    }
    let query = match text.split_once('?') {
        Some((_, query)) => query,
        None if text.contains("code=") || text.contains("error=") => text,
        None => {
            return Err(bad(
                "no query string; paste the whole address from the browser",
            ))
        }
    };
    let query = query.split('#').next().unwrap_or_default();
    redirect_from_pairs(&parse_query(query))
}

/// A sign-in in progress: the URL to open and what is needed to finish it.
pub struct SignIn {
    url: String,
    redirect_uri: String,
    state: String,
    verifier: Secret,
    kind: TokenKind,
}

impl fmt::Debug for SignIn {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SignIn")
            .field("kind", &self.kind)
            .field("redirect_uri", &self.redirect_uri)
            .finish_non_exhaustive()
    }
}

impl SignIn {
    /// Begin a sign-in for a token of `kind`: a fresh random `state` and PKCE verifier, and the
    /// authorization URL that asks for the scopes of that kind.
    pub fn start(
        client: &ClientSecret,
        config: &Config,
        kind: TokenKind,
        redirect_uri: &str,
    ) -> Result<SignIn, Error> {
        match check_url(redirect_uri) {
            Ok(endpoint) if !endpoint.secure => {}
            _ => {
                return Err(Error::Config(
                    "the redirect URI must be http://127.0.0.1:PORT".to_owned(),
                ))
            }
        }
        let state = random_text(24)?;
        let verifier = random_text(32)?;
        let scope = kind.requested_scopes().join(" ");
        let challenge = pkce_challenge(&verifier);
        let params = [
            ("client_id", client.client_id.as_str()),
            ("redirect_uri", redirect_uri),
            ("response_type", "code"),
            ("scope", scope.as_str()),
            ("state", state.as_str()),
            ("code_challenge", challenge.as_str()),
            ("code_challenge_method", "S256"),
            ("access_type", "offline"),
            ("prompt", "consent"),
            ("include_granted_scopes", "false"),
        ];
        let query: Vec<String> = params
            .iter()
            .map(|(k, v)| format!("{}={}", pct_encode(k), pct_encode(v)))
            .collect();
        Ok(SignIn {
            url: format!("{}?{}", config.auth_url, query.join("&")),
            redirect_uri: redirect_uri.to_owned(),
            state,
            verifier: Secret::new(verifier),
            kind,
        })
    }

    /// The URL to open in a browser.
    pub fn url(&self) -> &str {
        &self.url
    }

    /// The redirect URI the URL names.
    pub fn redirect_uri(&self) -> &str {
        &self.redirect_uri
    }

    /// Which token this sign-in obtains.
    pub fn kind(&self) -> TokenKind {
        self.kind
    }

    /// The `state` a redirect must carry.
    pub fn state(&self) -> &str {
        &self.state
    }

    /// Finish the sign-in: check the redirect's `state`, exchange the code, and check the granted
    /// scopes. Nothing is sent when the `state` is wrong, and the returned token has passed the
    /// scope rule for this sign-in's kind (it is not stored here).
    pub fn complete(
        &self,
        redirect: &Redirect,
        client: &ClientSecret,
        http: &Http,
        config: &Config,
    ) -> Result<Token, Error> {
        if !ct_eq(&redirect.state, &self.state) {
            return Err(Error::SignIn(SignInProblem::StateMismatch));
        }
        let fields = [
            ("grant_type", "authorization_code"),
            ("code", redirect.code.expose()),
            ("client_id", client.client_id.as_str()),
            ("client_secret", client.client_secret.expose()),
            ("redirect_uri", self.redirect_uri.as_str()),
            ("code_verifier", self.verifier.expose()),
        ];
        let reply = token_request(http, config, &fields)?;
        let scope = reply
            .scope
            .ok_or_else(|| Error::Protocol("the token reply names no scope".to_owned()))?;
        check_scopes(self.kind, &scope)?;
        let refresh_token = reply
            .refresh_token
            .ok_or(Error::SignIn(SignInProblem::NoRefreshToken))?;
        Ok(Token {
            access_token: reply.access_token,
            refresh_token,
            expires_at: now_unix().saturating_add(reply.expires_in),
            scope,
            client_id: client.client_id.clone(),
        })
    }
}

impl SignIn {
    /// [`SignIn::complete`], then store the token for `account` (mode 0600). A token whose
    /// scopes are refused is never written, not even as an empty file.
    pub fn finish(
        &self,
        redirect: &Redirect,
        client: &ClientSecret,
        config: &Config,
        account: &Account,
    ) -> Result<Token, Error> {
        let http = Http::new(config)?;
        let token = self.complete(redirect, client, &http, config)?;
        token.save(account, self.kind)?;
        Ok(token)
    }
}

/// Use the refresh token of `token` to get a new access token. The scopes in the reply (or the
/// old ones, when it names none) are checked against the allowlist for `kind` before the new
/// token is returned; the caller stores it.
pub fn refresh(
    token: &Token,
    kind: TokenKind,
    client: &ClientSecret,
    http: &Http,
    config: &Config,
) -> Result<Token, Error> {
    let fields = [
        ("grant_type", "refresh_token"),
        ("refresh_token", token.refresh_token.expose()),
        ("client_id", client.client_id.as_str()),
        ("client_secret", client.client_secret.expose()),
    ];
    let reply = token_request(http, config, &fields)?;
    let scope = reply.scope.unwrap_or_else(|| token.scope.clone());
    check_scopes(kind, &scope)?;
    Ok(Token {
        access_token: reply.access_token,
        refresh_token: reply
            .refresh_token
            .unwrap_or_else(|| token.refresh_token.clone()),
        expires_at: now_unix().saturating_add(reply.expires_in),
        scope,
        client_id: client.client_id.clone(),
    })
}

/// A parsed token endpoint reply.
struct TokenReply {
    access_token: Secret,
    refresh_token: Option<Secret>,
    expires_in: u64,
    scope: Option<String>,
}

/// POST `fields` to the token endpoint and read the reply. Every field value is scrubbed from
/// the error of a failed request.
fn token_request(
    http: &Http,
    config: &Config,
    fields: &[(&str, &str)],
) -> Result<TokenReply, Error> {
    let body: Vec<String> = fields
        .iter()
        .map(|(k, v)| format!("{}={}", pct_encode(k), pct_encode(v)))
        .collect();
    let secrets: Vec<&str> = fields
        .iter()
        .filter(|(k, _)| *k != "grant_type")
        .map(|(_, v)| *v)
        .collect();
    let mut response = http.post(
        &config.token_url,
        &[
            ("Content-Type", "application/x-www-form-urlencoded"),
            ("Accept", "application/json"),
        ],
        body.join("&").as_bytes(),
    )?;
    if response.status != 200 {
        return Err(http_error(response, &secrets));
    }
    let bytes = read_all(&response.host, &mut response.body)?;
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| Error::Protocol("the token reply is not JSON".to_owned()))?;
    let text = |key: &str| {
        value
            .get(key)
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
    };
    let access_token = text("access_token")
        .ok_or_else(|| Error::Protocol("the token reply has no access_token".to_owned()))?;
    if let Some(kind) = text("token_type") {
        if !kind.eq_ignore_ascii_case("bearer") {
            return Err(Error::Protocol(
                "the token reply is not a bearer token".to_owned(),
            ));
        }
    }
    Ok(TokenReply {
        access_token: Secret::new(access_token),
        refresh_token: text("refresh_token").map(Secret::new),
        expires_in: value
            .get("expires_in")
            .and_then(Value::as_u64)
            .unwrap_or(3600),
        scope: text("scope").map(str::to_owned),
    })
}

/// A listener on `127.0.0.1` for the one redirect of a sign-in.
pub struct Loopback {
    listener: TcpListener,
    port: u16,
}

/// How long a connection may take to send its request line and headers.
const REQUEST_TIMEOUT: Duration = Duration::from_secs(3);
/// The most bytes of request head read.
const MAX_HEAD: usize = 8192;

impl Loopback {
    /// Bind `127.0.0.1:port`; port 0 picks a free one.
    pub fn bind(port: u16) -> Result<Loopback, Error> {
        let listener = TcpListener::bind(SocketAddrV4::new(Ipv4Addr::LOCALHOST, port))
            .map_err(|e| Error::SignIn(SignInProblem::Listen(e.kind())))?;
        let port = listener
            .local_addr()
            .map_err(|e| Error::SignIn(SignInProblem::Listen(e.kind())))?
            .port();
        Ok(Loopback { listener, port })
    }

    /// The port actually bound.
    pub fn port(&self) -> u16 {
        self.port
    }

    /// The redirect URI for this listener.
    pub fn redirect_uri(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    /// Wait for the redirect. Requests that are not it (a favicon, another path, a stale tab with
    /// another `state`, a wrong `Host`) get an error page and do not end the wait. The first
    /// request with the right `state` ends it: it is answered with a short page and the
    /// listener is closed (this method takes `self`), so a second request is refused. Gives up
    /// after `timeout`.
    pub fn wait(self, expected_state: &str, timeout: Duration) -> Result<Redirect, Error> {
        let listen = |e: std::io::Error| Error::SignIn(SignInProblem::Listen(e.kind()));
        self.listener.set_nonblocking(true).map_err(listen)?;
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            match self.listener.accept() {
                Ok((stream, _)) => {
                    if let Some(outcome) = serve_one(stream, self.port, expected_state) {
                        return outcome;
                    }
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    std::thread::sleep(Duration::from_millis(20));
                }
                Err(e) => return Err(listen(e)),
            }
        }
        Err(Error::SignIn(SignInProblem::Timeout))
    }
}

/// Read the request head (up to the blank line), or `None` when the client is too slow or too
/// big or closes early.
fn read_head(stream: &mut TcpStream) -> Option<String> {
    let mut head = Vec::new();
    let mut chunk = [0u8; 1024];
    while !head.windows(4).any(|w| w == b"\r\n\r\n") {
        if head.len() > MAX_HEAD {
            return None;
        }
        let got = stream.read(&mut chunk).ok()?;
        if got == 0 {
            return None;
        }
        head.extend_from_slice(chunk.get(..got)?);
    }
    Some(String::from_utf8_lossy(&head).into_owned())
}

fn respond(stream: &mut TcpStream, status: u16, message: &str) {
    let reason = match status {
        200 => "OK",
        404 => "Not Found",
        405 => "Method Not Allowed",
        _ => "Bad Request",
    };
    let body =
        format!("<!doctype html><meta charset=utf-8><title>iris-google</title><p>{message}</p>");
    let reply = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: text/html; charset=utf-8\r\n\
         Content-Length: {}\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n\
         Connection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(reply.as_bytes());
    let _ = stream.flush();
}

/// Handle one connection. `Some` ends the wait; `None` keeps waiting.
fn serve_one(
    mut stream: TcpStream,
    port: u16,
    expected_state: &str,
) -> Option<Result<Redirect, Error>> {
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_read_timeout(Some(REQUEST_TIMEOUT));
    let _ = stream.set_write_timeout(Some(REQUEST_TIMEOUT));
    let head = read_head(&mut stream)?;
    let mut lines = head.split("\r\n");
    let mut request_line = lines.next().unwrap_or_default().split(' ');
    let (method, target) = (
        request_line.next().unwrap_or_default(),
        request_line.next().unwrap_or_default(),
    );
    let host = lines
        .filter_map(|line| line.split_once(':'))
        .find(|(name, _)| name.trim().eq_ignore_ascii_case("host"))
        .map(|(_, value)| value.trim().to_ascii_lowercase())
        .unwrap_or_default();
    let host_ok = host == format!("127.0.0.1:{port}") || host == format!("localhost:{port}");
    if method != "GET" {
        respond(&mut stream, 405, "Only GET is accepted here.");
        return None;
    }
    if !host_ok {
        respond(&mut stream, 400, "Wrong host. Nothing was stored.");
        return None;
    }
    let (path, query) = target.split_once('?').unwrap_or((target, ""));
    if path != "/" {
        respond(&mut stream, 404, "Not found.");
        return None;
    }
    let pairs = parse_query(query);
    let state_ok = query_get(&pairs, "state").is_some_and(|s| ct_eq(s, expected_state));
    if !state_ok {
        respond(
            &mut stream,
            400,
            "This tab does not belong to the sign-in in progress. Nothing was stored.",
        );
        return None;
    }
    match redirect_from_pairs(&pairs) {
        Ok(redirect) => {
            respond(
                &mut stream,
                200,
                "Authorization received. You can close this tab; the terminal shows the result.",
            );
            Some(Ok(redirect))
        }
        Err(error @ Error::SignIn(SignInProblem::Denied(_))) => {
            respond(
                &mut stream,
                400,
                "Google refused the sign-in. Nothing was stored.",
            );
            Some(Err(error))
        }
        Err(_) => {
            respond(&mut stream, 400, "No authorization code in the request.");
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{parse_redirect, pkce_challenge, Loopback, SignIn};
    use crate::config::Config;
    use crate::encode::{parse_query, query_get};
    use crate::error::{Error, SignInProblem};
    use crate::scope::TokenKind;
    use crate::secret::Secret;
    use crate::store::ClientSecret;
    use std::io::{Read, Write};
    use std::net::TcpStream;
    use std::time::Duration;

    fn client() -> ClientSecret {
        ClientSecret {
            client_id: "client-1.apps.googleusercontent.com".to_owned(),
            client_secret: Secret::new("fake-client-secret"),
        }
    }

    #[test]
    fn the_pkce_challenge_matches_rfc_7636_appendix_b() {
        assert_eq!(
            pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        );
    }

    #[test]
    fn the_authorization_url_carries_pkce_state_and_offline_consent() {
        let sign_in = SignIn::start(
            &client(),
            &Config::default(),
            TokenKind::Read,
            "http://127.0.0.1:9000",
        )
        .unwrap();
        let (base, query) = sign_in.url().split_once('?').unwrap();
        assert_eq!(base, "https://accounts.google.com/o/oauth2/v2/auth");
        let pairs = parse_query(query);
        let get = |k: &str| query_get(&pairs, k).unwrap_or_default().to_owned();
        assert_eq!(get("response_type"), "code");
        assert_eq!(get("code_challenge_method"), "S256");
        assert_eq!(get("access_type"), "offline");
        assert_eq!(get("prompt"), "consent");
        assert_eq!(get("redirect_uri"), "http://127.0.0.1:9000");
        assert_eq!(get("state"), sign_in.state());
        assert_eq!(get("code_challenge").len(), 43);
        assert_eq!(
            get("scope"),
            TokenKind::Read.requested_scopes().join(" "),
            "a read sign-in asks for the four read scopes"
        );
        let write = SignIn::start(
            &client(),
            &Config::default(),
            TokenKind::Write,
            "http://127.0.0.1:9000",
        )
        .unwrap();
        let (_, query) = write.url().split_once('?').unwrap();
        assert_eq!(
            query_get(&parse_query(query), "scope"),
            Some(
                "https://www.googleapis.com/auth/calendar.events \
                 https://www.googleapis.com/auth/tasks"
            )
        );
    }

    #[test]
    fn each_sign_in_has_its_own_state() {
        let start = || {
            SignIn::start(
                &client(),
                &Config::default(),
                TokenKind::Read,
                "http://127.0.0.1:1",
            )
            .unwrap()
        };
        assert_ne!(start().state(), start().state());
    }

    #[test]
    fn the_redirect_uri_must_be_loopback_http() {
        for uri in [
            "https://example.com/cb",
            "http://localhost:8765",
            "http://10.0.0.1:1",
            "",
        ] {
            assert!(
                SignIn::start(&client(), &Config::default(), TokenKind::Read, uri).is_err(),
                "{uri}"
            );
        }
    }

    #[test]
    fn a_pasted_redirect_is_read_as_a_url_a_path_or_a_query() {
        for text in [
            "http://127.0.0.1:8765/?code=4%2F0abc&state=st-1&scope=x",
            "  http://127.0.0.1:8765/?state=st-1&code=4%2F0abc#frag\n",
            "/?code=4%2F0abc&state=st-1",
            "code=4%2F0abc&state=st-1",
        ] {
            let redirect = parse_redirect(text).unwrap();
            assert_eq!(redirect.code.expose(), "4/0abc", "{text}");
            assert_eq!(redirect.state, "st-1");
        }
        assert!(!format!("{:?}", parse_redirect("code=c1&state=s1").unwrap()).contains("c1"));
    }

    #[test]
    fn a_pasted_redirect_without_state_code_or_a_query_is_refused() {
        let class = |text: &str| match parse_redirect(text).unwrap_err() {
            Error::SignIn(problem) => problem,
            other => panic!("{other}"),
        };
        assert_eq!(
            class("http://127.0.0.1:8765/?code=c"),
            SignInProblem::StateMissing
        );
        assert_eq!(
            class("http://127.0.0.1:8765/?state=s"),
            SignInProblem::NoCode
        );
        assert_eq!(
            class("http://127.0.0.1:8765/?error=access_denied&state=s"),
            SignInProblem::Denied("access_denied".to_owned())
        );
        assert!(matches!(class("4/0abc"), SignInProblem::BadRedirect(_)));
        assert!(matches!(class("   "), SignInProblem::BadRedirect(_)));
        assert!(matches!(
            class(&"a".repeat(5000)),
            SignInProblem::BadRedirect(_)
        ));
    }

    #[test]
    fn a_denial_code_is_cleaned_before_it_is_kept() {
        match parse_redirect("/?error=a%0Ab%20c<script>&state=s").unwrap_err() {
            Error::SignIn(SignInProblem::Denied(code)) => assert_eq!(code, "abcscript"),
            other => panic!("{other}"),
        }
    }

    /// Send a raw request to the loopback listener and return the reply text.
    fn request(port: u16, head: &str) -> String {
        let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        stream.write_all(head.as_bytes()).unwrap();
        let mut reply = String::new();
        let _ = stream.read_to_string(&mut reply);
        reply
    }

    fn get(port: u16, target: &str) -> String {
        request(
            port,
            &format!(
                "GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
            ),
        )
    }

    #[test]
    fn the_listener_takes_the_first_request_with_the_right_state_and_closes() {
        let listener = Loopback::bind(0).unwrap();
        let port = listener.port();
        assert_eq!(listener.redirect_uri(), format!("http://127.0.0.1:{port}"));
        let waiting =
            std::thread::spawn(move || listener.wait("good-state", Duration::from_secs(10)));

        // none of these ends the wait
        assert!(get(port, "/favicon.ico").starts_with("HTTP/1.1 404"));
        let stale = get(port, "/?code=stale&state=other-tab");
        assert!(
            stale.starts_with("HTTP/1.1 400") && stale.contains("does not belong"),
            "{stale}"
        );
        assert!(get(port, "/?code=stale").starts_with("HTTP/1.1 400"));
        assert!(get(port, "/?state=good-state").starts_with("HTTP/1.1 400"));
        let wrong_host = request(
            port,
            "GET /?code=c&state=good-state HTTP/1.1\r\nHost: evil.example:80\r\n\r\n",
        );
        assert!(wrong_host.starts_with("HTTP/1.1 400"), "{wrong_host}");
        let post = request(
            port,
            &format!("POST /?code=c&state=good-state HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n"),
        );
        assert!(post.starts_with("HTTP/1.1 405"), "{post}");
        assert!(!waiting.is_finished(), "the wait is still going");

        // the right one ends it, and is answered with a small page
        let good = get(port, "/?code=the-code&state=good-state&scope=s");
        assert!(
            good.starts_with("HTTP/1.1 200") && good.contains("close this tab"),
            "{good}"
        );
        assert!(
            good.contains("Cache-Control: no-store") && good.len() < 600,
            "{good}"
        );
        let redirect = waiting.join().unwrap().unwrap();
        assert_eq!(redirect.code.expose(), "the-code");
        assert_eq!(redirect.state, "good-state");

        // a second request finds nobody listening
        assert!(TcpStream::connect(("127.0.0.1", port)).is_err());
    }

    #[test]
    fn a_denial_with_the_right_state_ends_the_wait_with_the_reason() {
        let listener = Loopback::bind(0).unwrap();
        let port = listener.port();
        let waiting = std::thread::spawn(move || listener.wait("s1", Duration::from_secs(10)));
        let reply = get(port, "/?error=access_denied&state=s1");
        assert!(reply.starts_with("HTTP/1.1 400") && reply.contains("Nothing was stored"));
        match waiting.join().unwrap().unwrap_err() {
            Error::SignIn(SignInProblem::Denied(code)) => assert_eq!(code, "access_denied"),
            other => panic!("{other}"),
        }
    }

    #[test]
    fn the_wait_gives_up_after_the_timeout() {
        let listener = Loopback::bind(0).unwrap();
        match listener.wait("s", Duration::from_millis(150)).unwrap_err() {
            Error::SignIn(SignInProblem::Timeout) => {}
            other => panic!("{other}"),
        }
    }

    #[test]
    fn a_busy_port_is_a_clear_error() {
        let first = Loopback::bind(0).unwrap();
        match Loopback::bind(first.port()) {
            Err(Error::SignIn(SignInProblem::Listen(std::io::ErrorKind::AddrInUse))) => {}
            Err(other) => panic!("{other}"),
            Ok(_) => panic!("bound twice"),
        }
    }
}
