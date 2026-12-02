//! No token, code, client secret or verifier appears in any error or `Debug` string, even when
//! the server echoes them back in its error text.

use super::{client as mcp_client, config, fake_with};
use crate::config::Config;
use crate::credentials::Credentials;
use crate::error::Error;
use crate::mcp::{Auth, McpClient};
use crate::oauth::{Loopback, Redirect, SignIn};
use crate::scope::{TokenKind, READ_SCOPES};
use crate::secret::Secret;
use crate::store::{Account, ClientSecret, Token};
use crate::testkit::{seed_account, Fixture, Reply, Server, StaticAuth, ToolReply};
use crate::time::now_unix;
use iris_core::scratch::Scratch;
use serde_json::json;
use std::sync::{Arc, Mutex};
use std::time::Duration;

const ACCESS: &str = "fake-access-token-XYZ123";
const CLIENT_SECRET: &str = "fake-client-secret-XYZ123";
const CODE: &str = "fake-auth-code-XYZ123";

/// Every way of printing `error`, to be searched.
fn shown(error: &Error) -> String {
    format!("{error} | {error:?}")
}

fn assert_clean(text: &str, secrets: &[&str]) {
    for secret in secrets {
        assert!(!text.contains(secret), "{secret} appears in: {text}");
    }
}

#[test]
fn a_token_endpoint_that_echoes_the_request_leaks_nothing_into_the_error() {
    let verifier = Arc::new(Mutex::new(String::new()));
    let seen = Arc::clone(&verifier);
    let server = Server::start(move |request| {
        let form = request.form();
        let echoed: Vec<String> = form.iter().map(|(k, v)| format!("{k}={v}")).collect();
        if let Some((_, v)) = form.iter().find(|(k, _)| k == "code_verifier") {
            *seen.lock().unwrap() = v.clone();
        }
        Reply::status_json(
            400,
            &json!({"error": "invalid_grant", "error_description": format!("rejected: {}", echoed.join(" "))}),
        )
    })
    .unwrap();
    let cfg = Config {
        token_url: server.url_for("/token"),
        ..config()
    };
    let client = ClientSecret {
        client_id: "fake-client.apps.googleusercontent.com".to_owned(),
        client_secret: Secret::new(CLIENT_SECRET),
    };
    let sign_in = SignIn::start(&client, &cfg, TokenKind::Read, "http://127.0.0.1:9000").unwrap();
    let redirect = Redirect {
        code: Secret::new(CODE),
        state: sign_in.state().to_owned(),
    };
    let scratch = Scratch::new("google-redaction").unwrap();
    let account = Account::open(scratch.path(), "personal").unwrap();
    let error = sign_in
        .finish(&redirect, &client, &cfg, &account)
        .unwrap_err();
    let verifier = verifier.lock().unwrap().clone();
    assert!(verifier.len() >= 43, "the fake saw the verifier");
    let text = shown(&error);
    assert!(
        text.contains("invalid_grant") && text.contains("<redacted>"),
        "{text}"
    );
    assert_clean(&text, &[CODE, CLIENT_SECRET, &verifier]);
}

#[test]
fn a_refresh_that_echoes_the_refresh_token_and_client_secret_leaks_nothing() {
    let server = Server::start(|request| {
        let echoed: Vec<String> = request.form().iter().map(|(_, v)| v.clone()).collect();
        Reply::status_json(
            400,
            &json!({"error": "invalid_grant", "error_description": echoed.join(" ")}),
        )
    })
    .unwrap();
    let scratch = Scratch::new("google-redaction-refresh").unwrap();
    let account = seed_account(scratch.path(), "personal", &[]).unwrap();
    Token {
        access_token: Secret::new("stale-access-token-AAA111"),
        refresh_token: Secret::new("fake-refresh-token-AAA111"),
        expires_at: now_unix() + 5,
        scope: READ_SCOPES.join(" "),
        client_id: "fake-client.apps.googleusercontent.com".to_owned(),
    }
    .save(&account, TokenKind::Read)
    .unwrap();
    let cfg = Config {
        token_url: server.url_for("/token"),
        ..config()
    };
    let mut auth = Credentials::load(account, TokenKind::Read, cfg).unwrap();
    let error = auth.access_token().unwrap_err();
    let text = shown(&error);
    assert!(text.contains("invalid_grant"), "{text}");
    assert_clean(
        &text,
        &["fake-refresh-token-AAA111", "fake-client-secret-value"],
    );
    let debug = format!("{auth:?}");
    assert_clean(
        &debug,
        &[
            "fake-refresh-token-AAA111",
            "stale-access-token-AAA111",
            "fake-client-secret-value",
        ],
    );
}

#[test]
fn an_mcp_server_that_echoes_the_bearer_token_leaks_nothing() {
    // an HTTP error body that repeats the Authorization header
    let server = Server::start(|request| {
        let header = request.header("authorization").unwrap_or_default().to_owned();
        Reply::status_json(
            403,
            &json!({"error": {"code": 403, "status": "PERMISSION_DENIED", "message": format!("denied: {header}")}}),
        )
    })
    .unwrap();
    let mut mcp =
        McpClient::new(&config(), &server.url_for("/mcp"), StaticAuth::read(ACCESS)).unwrap();
    let http = mcp.call_tool("list_labels", json!({})).unwrap_err();
    let text = shown(&http);
    assert!(
        text.contains("PERMISSION_DENIED") && text.contains("<redacted>"),
        "{text}"
    );
    assert_clean(&text, &[ACCESS]);

    // a tool error and a JSON-RPC error that repeat the token
    for reply in [
        ToolReply::Error(format!("denied for {ACCESS}")),
        ToolReply::RpcError(json!({"code": -32000, "message": format!("bad token {ACCESS}")})),
        ToolReply::Blocked {
            message: format!("blocked {ACCESS}"),
            reason: "AdminPolicyBlock".to_owned(),
        },
    ] {
        let fake = fake_with(Fixture::Gmail, reply);
        let mut mcp = mcp_client(&fake, StaticAuth::read(ACCESS));
        let error = mcp.call_tool("list_labels", json!({})).unwrap_err();
        let text = shown(&error);
        assert!(text.contains("<redacted>"), "{text}");
        assert_clean(&text, &[ACCESS]);
    }
}

#[test]
fn debug_output_of_every_type_that_holds_a_secret_hides_it() {
    let client = ClientSecret {
        client_id: "id-1".to_owned(),
        client_secret: Secret::new(CLIENT_SECRET),
    };
    let sign_in = SignIn::start(
        &client,
        &Config::default(),
        TokenKind::Read,
        "http://127.0.0.1:9",
    )
    .unwrap();
    let state = sign_in.state().to_owned();
    let redirect = Redirect {
        code: Secret::new(CODE),
        state: state.clone(),
    };
    let token = Token {
        access_token: Secret::new(ACCESS),
        refresh_token: Secret::new("fake-refresh-token-XYZ123"),
        expires_at: 1,
        scope: READ_SCOPES.join(" "),
        client_id: "id-1".to_owned(),
    };
    let auth = StaticAuth::read(ACCESS);
    let fake = fake_with(Fixture::Gmail, ToolReply::Structured(json!({})));
    let mcp = mcp_client(&fake, StaticAuth::read(ACCESS));
    let listener = Loopback::bind(0).unwrap();
    let everything = [
        format!("{client:?}"),
        format!("{sign_in:?}"),
        format!("{redirect:?}"),
        format!("{token:?}"),
        format!("{auth:?}"),
        format!("{mcp:?}"),
        format!("{:?}", Secret::new(ACCESS)),
        format!("{:?}", Config::default()),
    ];
    let text = everything.join(" | ");
    assert_clean(
        &text,
        &[
            ACCESS,
            CLIENT_SECRET,
            CODE,
            "fake-refresh-token-XYZ123",
            &state,
            sign_in.url(),
        ],
    );
    assert!(text.matches("<redacted>").count() >= 6, "{text}");
    drop(listener);
    // a sign-in URL holds the state; the Debug of the sign-in names no URL at all
    assert!(!format!("{sign_in:?}").contains("accounts.google.com"));
    // and a stalled request does not print the bearer token either
    let stalled = Server::start(|_| Reply::Stall(Duration::from_secs(2))).unwrap();
    let quick = Config {
        response_timeout: Duration::from_millis(200),
        ..config()
    };
    let mut mcp =
        McpClient::new(&quick, &stalled.url_for("/mcp"), StaticAuth::read(ACCESS)).unwrap();
    assert_clean(
        &shown(&mcp.call_tool("list_labels", json!({})).unwrap_err()),
        &[ACCESS],
    );
}
