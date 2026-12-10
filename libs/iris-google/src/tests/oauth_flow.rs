//! Sign-in and refresh against a fake token endpoint: the code exchange with PKCE, the state
//! check, the scope allowlist (a refused token is never written), paste mode, the loopback
//! listener end to end, and the refresh of a stored token.

use crate::config::Config;
use crate::credentials::Credentials;
use crate::encode::{parse_query, query_get};
use crate::error::{Error, SignInProblem};
use crate::mcp::Auth;
use crate::oauth::{parse_redirect, pkce_challenge, Loopback, Redirect, SignIn};
use crate::scope::{
    TokenKind, CALENDAR_EVENTS, GMAIL_READONLY, READ_SCOPES, TASKS, TASKS_READONLY, WRITE_SCOPES,
};
use crate::secret::Secret;
use crate::store::{Account, ClientSecret, Token};
use crate::testkit::{mode_of as mode, seed_account, Reply, Server};
use crate::time::now_unix;
use iris_core::scratch::Scratch;
use serde_json::json;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::{Arc, Mutex};
use std::time::Duration;

const REDIRECT: &str = "http://127.0.0.1:9000";

fn client() -> ClientSecret {
    ClientSecret {
        client_id: "fake-client.apps.googleusercontent.com".to_owned(),
        client_secret: Secret::new("fake-client-secret"),
    }
}

fn config_for(server: &Server) -> Config {
    Config {
        token_url: server.url_for("/token"),
        connect_timeout: Duration::from_secs(2),
        response_timeout: Duration::from_secs(5),
        ..Config::default()
    }
}

fn challenge_of(sign_in: &SignIn) -> String {
    let (_, query) = sign_in.url().split_once('?').unwrap();
    query_get(&parse_query(query), "code_challenge")
        .unwrap()
        .to_owned()
}

/// A token endpoint that accepts only the right code, client, redirect and PKCE verifier and
/// answers with `scope` (and a refresh token when `refresh` is set).
fn exchange_endpoint(scope: &str, refresh: bool) -> (Server, Arc<Mutex<String>>) {
    let challenge = Arc::new(Mutex::new(String::new()));
    let (seen, scope) = (Arc::clone(&challenge), scope.to_owned());
    let server = Server::start(move |request| {
        let form = request.form();
        let get = |k: &str| query_get(&form, k).unwrap_or_default().to_owned();
        let want = seen.lock().unwrap().clone();
        let good = get("grant_type") == "authorization_code"
            && get("code") == "the-code"
            && get("client_id") == "fake-client.apps.googleusercontent.com"
            && get("client_secret") == "fake-client-secret"
            && get("redirect_uri") == REDIRECT
            && pkce_challenge(&get("code_verifier")) == want
            && request.header("content-type") == Some("application/x-www-form-urlencoded");
        if !good {
            return Reply::status_json(
                400,
                &json!({"error": "invalid_grant", "error_description": "Bad Request"}),
            );
        }
        let mut body = json!({"access_token": "fake-access-token-1", "expires_in": 3599,
            "scope": scope, "token_type": "Bearer"});
        if refresh {
            body["refresh_token"] = json!("fake-refresh-token-1");
        }
        Reply::json(&body)
    })
    .unwrap();
    (server, challenge)
}

fn start(kind: TokenKind, challenge: &Mutex<String>) -> SignIn {
    let sign_in = SignIn::start(&client(), &Config::default(), kind, REDIRECT).unwrap();
    *challenge.lock().unwrap() = challenge_of(&sign_in);
    sign_in
}

fn redirect(sign_in: &SignIn) -> Redirect {
    Redirect {
        code: Secret::new("the-code"),
        state: sign_in.state().to_owned(),
    }
}

/// Finish `sign_in` with the right redirect, the fake client and the token endpoint of `server`.
fn finish_with(sign_in: &SignIn, server: &Server, account: &Account) -> Result<Token, Error> {
    sign_in.finish(&redirect(sign_in), &client(), &config_for(server), account)
}

#[test]
fn the_code_is_exchanged_with_the_verifier_and_the_token_is_stored_private() {
    let (server, challenge) = exchange_endpoint(&READ_SCOPES.join(" "), true);
    let scratch = Scratch::new("google-oauth").unwrap();
    let account = Account::open(scratch.path(), "personal").unwrap();
    let sign_in = start(TokenKind::Read, &challenge);
    let token = finish_with(&sign_in, &server, &account).unwrap();
    assert_eq!(token.access_token.expose(), "fake-access-token-1");
    assert_eq!(token.scope, READ_SCOPES.join(" "));
    assert!((token.expires_at as i64 - (now_unix() as i64 + 3599)).abs() < 5);
    assert_eq!(server.count(), 1);
    let path = account.token_path(TokenKind::Read);
    assert_eq!(mode(&path), 0o600);
    assert_eq!(mode(account.dir()), 0o700);
    let back = Token::load(&account, TokenKind::Read).unwrap();
    assert_eq!(back.refresh_token.expose(), "fake-refresh-token-1");
    assert!(!account.token_path(TokenKind::Write).exists());
}

#[test]
fn a_redirect_from_another_sign_in_sends_nothing() {
    let (server, challenge) = exchange_endpoint(&READ_SCOPES.join(" "), true);
    let scratch = Scratch::new("google-oauth-state").unwrap();
    let account = Account::open(scratch.path(), "personal").unwrap();
    let sign_in = start(TokenKind::Read, &challenge);
    let stale = Redirect {
        code: Secret::new("the-code"),
        state: "state-of-another-tab".to_owned(),
    };
    match sign_in
        .finish(&stale, &client(), &config_for(&server), &account)
        .unwrap_err()
    {
        Error::SignIn(SignInProblem::StateMismatch) => {}
        other => panic!("{other}"),
    }
    assert_eq!(server.count(), 0, "the code never left the machine");
    assert!(!account.dir().exists());
}

#[test]
fn a_read_token_with_one_extra_scope_is_refused_and_nothing_is_written() {
    let wide = format!("{} {TASKS}", READ_SCOPES.join(" "));
    let (server, challenge) = exchange_endpoint(&wide, true);
    let scratch = Scratch::new("google-oauth-wide").unwrap();
    let account = Account::open(scratch.path(), "personal").unwrap();
    let sign_in = start(TokenKind::Read, &challenge);
    let error = finish_with(&sign_in, &server, &account).unwrap_err();
    assert_eq!(error.class(), "scope", "{error}");
    assert!(error.to_string().contains("tasks"), "{error}");
    assert!(!account.dir().exists(), "no directory, no file");
}

#[test]
fn a_write_token_may_hold_only_the_write_scopes() {
    let scratch = Scratch::new("google-oauth-write").unwrap();
    let account = Account::open(scratch.path(), "personal").unwrap();

    let (server, challenge) =
        exchange_endpoint(&format!("{CALENDAR_EVENTS} {GMAIL_READONLY}"), true);
    let sign_in = start(TokenKind::Write, &challenge);
    let error = finish_with(&sign_in, &server, &account).unwrap_err();
    assert_eq!(error.class(), "scope");
    assert!(!account.token_path(TokenKind::Write).exists());

    let wider = format!("{} {TASKS_READONLY}", WRITE_SCOPES.join(" "));
    for refused in [GMAIL_READONLY, wider.as_str()] {
        let (server, challenge) = exchange_endpoint(refused, true);
        let sign_in = start(TokenKind::Write, &challenge);
        let error = finish_with(&sign_in, &server, &account).unwrap_err();
        assert_eq!(error.class(), "scope", "{refused}");
    }

    let (server, challenge) = exchange_endpoint(&WRITE_SCOPES.join(" "), true);
    let sign_in = start(TokenKind::Write, &challenge);
    finish_with(&sign_in, &server, &account).unwrap();
    assert_eq!(mode(&account.token_path(TokenKind::Write)), 0o600);
    assert!(
        !account.token_path(TokenKind::Read).exists(),
        "the read token is untouched"
    );
}

#[test]
fn a_reply_without_a_refresh_token_stores_nothing() {
    let (server, challenge) = exchange_endpoint(&READ_SCOPES.join(" "), false);
    let scratch = Scratch::new("google-oauth-norefresh").unwrap();
    let account = Account::open(scratch.path(), "personal").unwrap();
    let sign_in = start(TokenKind::Read, &challenge);
    match finish_with(&sign_in, &server, &account).unwrap_err() {
        Error::SignIn(SignInProblem::NoRefreshToken) => {}
        other => panic!("{other}"),
    }
    assert!(!account.dir().exists());
}

#[test]
fn a_rejected_code_is_reported_with_the_status_and_error_code() {
    let (server, challenge) = exchange_endpoint(&READ_SCOPES.join(" "), true);
    let scratch = Scratch::new("google-oauth-bad").unwrap();
    let account = Account::open(scratch.path(), "personal").unwrap();
    let sign_in = start(TokenKind::Read, &challenge);
    let wrong = Redirect {
        code: Secret::new("a-wrong-code"),
        state: sign_in.state().to_owned(),
    };
    match sign_in
        .finish(&wrong, &client(), &config_for(&server), &account)
        .unwrap_err()
    {
        Error::Http {
            status,
            class,
            host,
            ..
        } => {
            assert_eq!((status, class.as_str()), (400, "invalid_grant"));
            assert!(host.starts_with("127.0.0.1:"));
        }
        other => panic!("{other}"),
    }
    assert!(!account.dir().exists());
}

#[test]
fn paste_mode_reads_the_redirected_url_and_signs_in() {
    let (server, challenge) = exchange_endpoint(&READ_SCOPES.join(" "), true);
    let scratch = Scratch::new("google-oauth-paste").unwrap();
    let account = Account::open(scratch.path(), "work").unwrap();
    let sign_in = start(TokenKind::Read, &challenge);
    let pasted = format!(
        "http://127.0.0.1:9000/?state={}&code=the-code&scope=ignored\n",
        sign_in.state()
    );
    let redirect = parse_redirect(&pasted).unwrap();
    sign_in
        .finish(&redirect, &client(), &config_for(&server), &account)
        .unwrap();
    assert!(account.token_path(TokenKind::Read).exists());
}

#[test]
fn the_loopback_listener_carries_a_browser_redirect_to_a_stored_token() {
    let challenge = Arc::new(Mutex::new(String::new()));
    let scratch = Scratch::new("google-oauth-loop").unwrap();
    let account = Account::open(scratch.path(), "personal").unwrap();
    let listener = Loopback::bind(0).unwrap();
    // the token endpoint checks the redirect URI, which carries this listener's port
    let redirect_uri = listener.redirect_uri();
    let seen = Arc::clone(&challenge);
    let expected_redirect = redirect_uri.clone();
    let token_server = Server::start(move |request| {
        let form = request.form();
        let get = |k: &str| query_get(&form, k).unwrap_or_default().to_owned();
        let good = get("code") == "the-code"
            && get("redirect_uri") == expected_redirect
            && pkce_challenge(&get("code_verifier")) == *seen.lock().unwrap();
        if !good {
            return Reply::status_json(400, &json!({"error": "invalid_grant"}));
        }
        Reply::json(
            &json!({"access_token": "fake-access-token-1", "refresh_token": "fake-refresh-token-1",
            "expires_in": 3600, "scope": READ_SCOPES.join(" "), "token_type": "Bearer"}),
        )
    })
    .unwrap();
    let sign_in = SignIn::start(
        &client(),
        &Config::default(),
        TokenKind::Read,
        &redirect_uri,
    )
    .unwrap();
    *challenge.lock().unwrap() = challenge_of(&sign_in);
    let (state, port) = (sign_in.state().to_owned(), listener.port());
    let browser = std::thread::spawn(move || {
        let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
        let request = format!(
            "GET /?state={state}&code=the-code HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
        );
        stream.write_all(request.as_bytes()).unwrap();
        let mut page = String::new();
        let _ = stream.read_to_string(&mut page);
        page
    });
    let got = listener
        .wait(sign_in.state(), Duration::from_secs(10))
        .unwrap();
    assert!(browser.join().unwrap().starts_with("HTTP/1.1 200"));
    sign_in
        .finish(&got, &client(), &config_for(&token_server), &account)
        .unwrap();
    assert_eq!(
        Token::load(&account, TokenKind::Read)
            .unwrap()
            .access_token
            .expose(),
        "fake-access-token-1"
    );
}

/// A token endpoint for refreshes: only the stored refresh token and the seeded client pass.
fn refresh_endpoint(scope: String, new_refresh: Option<&'static str>) -> Server {
    Server::start(move |request| {
        let form = request.form();
        let get = |k: &str| query_get(&form, k).unwrap_or_default().to_owned();
        let good = get("grant_type") == "refresh_token"
            && get("refresh_token") == "fake-read-refresh"
            && get("client_id") == "fake-client.apps.googleusercontent.com"
            && get("client_secret") == "fake-client-secret-value";
        if !good {
            return Reply::status_json(400, &json!({"error": "invalid_grant"}));
        }
        let mut body = json!({"access_token": "fresh-access", "expires_in": 3600, "scope": scope, "token_type": "Bearer"});
        if let Some(next) = new_refresh {
            body["refresh_token"] = json!(next);
        }
        Reply::json(&body)
    })
    .unwrap()
}

/// An account whose read token has 30 seconds left, which is inside the refresh margin.
fn account_with_a_stale_read_token(scratch: &Scratch) -> Account {
    let account = seed_account(scratch.path(), "personal", &[]).unwrap();
    Token {
        access_token: Secret::new("stale-access"),
        refresh_token: Secret::new("fake-read-refresh"),
        expires_at: now_unix() + 30,
        scope: READ_SCOPES.join(" "),
        client_id: "fake-client.apps.googleusercontent.com".to_owned(),
    }
    .save(&account, TokenKind::Read)
    .unwrap();
    account
}

#[test]
fn a_token_about_to_expire_is_refreshed_stored_and_the_refresh_token_kept() {
    let server = refresh_endpoint(READ_SCOPES.join(" "), None);
    let scratch = Scratch::new("google-refresh").unwrap();
    let account = account_with_a_stale_read_token(&scratch);
    let mut auth =
        Credentials::load(account.clone(), TokenKind::Read, config_for(&server)).unwrap();
    assert_eq!(auth.access_token().unwrap().expose(), "fresh-access");
    assert_eq!(auth.access_token().unwrap().expose(), "fresh-access");
    assert_eq!(server.count(), 1, "the second call used the fresh token");
    let stored = Token::load(&account, TokenKind::Read).unwrap();
    assert_eq!(stored.access_token.expose(), "fresh-access");
    assert_eq!(stored.refresh_token.expose(), "fake-read-refresh");
    assert_eq!(mode(&account.token_path(TokenKind::Read)), 0o600);
    assert!(stored.expires_at > now_unix() + 3000);
}

#[test]
fn a_fresh_token_is_used_without_a_request() {
    let server = refresh_endpoint(READ_SCOPES.join(" "), None);
    let scratch = Scratch::new("google-fresh").unwrap();
    let account = seed_account(scratch.path(), "personal", &[TokenKind::Read]).unwrap();
    let mut auth = Credentials::load(account, TokenKind::Read, config_for(&server)).unwrap();
    assert_eq!(auth.access_token().unwrap().expose(), "fake-read-access");
    assert_eq!(server.count(), 0);
}

#[test]
fn a_new_refresh_token_replaces_the_old_one() {
    let server = refresh_endpoint(READ_SCOPES.join(" "), Some("rotated-refresh"));
    let scratch = Scratch::new("google-rotate").unwrap();
    let account = account_with_a_stale_read_token(&scratch);
    let mut auth =
        Credentials::load(account.clone(), TokenKind::Read, config_for(&server)).unwrap();
    auth.refresh().unwrap();
    let stored = Token::load(&account, TokenKind::Read).unwrap();
    assert_eq!(stored.refresh_token.expose(), "rotated-refresh");
}

#[test]
fn a_refresh_that_comes_back_with_a_wider_scope_is_refused_and_the_file_kept() {
    let wide = format!("{} {CALENDAR_EVENTS}", READ_SCOPES.join(" "));
    let server = refresh_endpoint(wide, None);
    let scratch = Scratch::new("google-refresh-wide").unwrap();
    let account = account_with_a_stale_read_token(&scratch);
    let before = std::fs::read(account.token_path(TokenKind::Read)).unwrap();
    let mut auth =
        Credentials::load(account.clone(), TokenKind::Read, config_for(&server)).unwrap();
    let error = auth.access_token().unwrap_err();
    assert_eq!(error.class(), "scope", "{error}");
    assert_eq!(
        std::fs::read(account.token_path(TokenKind::Read)).unwrap(),
        before
    );
}

#[test]
fn a_refresh_without_the_client_file_says_what_is_missing() {
    let server = refresh_endpoint(READ_SCOPES.join(" "), None);
    let scratch = Scratch::new("google-refresh-noclient").unwrap();
    let account = account_with_a_stale_read_token(&scratch);
    std::fs::remove_file(account.client_secret_path()).unwrap();
    let mut auth = Credentials::load(account, TokenKind::Read, config_for(&server)).unwrap();
    let error = auth.access_token().unwrap_err();
    assert!(error.to_string().contains("client_secret.json"), "{error}");
    assert_eq!(server.count(), 0);
}

#[test]
fn a_revoked_refresh_token_is_an_invalid_grant() {
    let server = Server::start(|_| {
        Reply::status_json(400, &json!({"error": "invalid_grant", "error_description": "Token has been expired or revoked."}))
    })
    .unwrap();
    let scratch = Scratch::new("google-refresh-revoked").unwrap();
    let account = account_with_a_stale_read_token(&scratch);
    let mut auth = Credentials::load(account, TokenKind::Read, config_for(&server)).unwrap();
    match auth.access_token().unwrap_err() {
        Error::Http {
            status: 400,
            class,
            message,
            ..
        } => {
            assert_eq!(class, "invalid_grant");
            assert!(message.contains("expired or revoked"));
        }
        other => panic!("{other}"),
    }
}
