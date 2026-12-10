//! `iris-google auth` through the compiled binary, against a fake token endpoint: paste mode
//! (the redirected URL on stdin) and the loopback listener (a browser request to
//! `127.0.0.1:PORT`), for the read token and the separate write token.

mod common;

use common::{account, assert_no_secrets, spawn, Run};
use iris_google_access::encode::{parse_query, query_get};
use iris_google_access::oauth::pkce_challenge;
use iris_google_access::scope::{
    CALENDAR_EVENTS, GMAIL_READONLY, READ_SCOPES, TASKS, WRITE_SCOPES,
};
use iris_google_access::testkit::{Reply, Server};
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::{Child, ChildStdout};
use std::sync::{Arc, Mutex};

/// A token endpoint that takes the code `the-code` for the seeded client and answers `scope`.
fn token_endpoint(scope: &str, redirect_uri: Option<&str>) -> (Server, Arc<Mutex<String>>) {
    let challenge = Arc::new(Mutex::new(String::new()));
    let (seen, scope, redirect_uri) = (
        Arc::clone(&challenge),
        scope.to_owned(),
        redirect_uri.map(str::to_owned),
    );
    let server = Server::start(move |request| {
        let form = request.form();
        let get = |k: &str| query_get(&form, k).unwrap_or_default().to_owned();
        let redirect_ok = redirect_uri.as_ref().is_none_or(|want| get("redirect_uri") == *want);
        let good = get("grant_type") == "authorization_code"
            && get("code") == "the-code"
            && get("client_secret") == "fake-client-secret-value"
            && redirect_ok
            && pkce_challenge(&get("code_verifier")) == *seen.lock().unwrap();
        if !good {
            return Reply::status_json(400, &json!({"error": "invalid_grant", "error_description": "Bad Request"}));
        }
        Reply::json(&json!({"access_token": "granted-access-token", "refresh_token": "granted-refresh-token",
            "expires_in": 3600, "scope": scope, "token_type": "Bearer"}))
    })
    .unwrap();
    (server, challenge)
}

/// Start `iris-google auth ...` and read its first stdout line: the `auth_url` record.
fn start(root: &Path, token_url: String, args: &[&str]) -> (Child, BufReader<ChildStdout>, Value) {
    let mut child = spawn(root, &[("IRIS_GOOGLE_TOKEN_URL", token_url)], args);
    let mut stdout = BufReader::new(child.stdout.take().expect("stdout"));
    let mut line = String::new();
    stdout.read_line(&mut line).expect("the url record");
    let record: Value = serde_json::from_str(&line).unwrap_or_else(|e| panic!("{line:?}: {e}"));
    (child, stdout, record)
}

/// `iris-google auth --account personal --paste` against the token endpoint of `server`.
fn start_paste(root: &Path, server: &Server) -> (Child, BufReader<ChildStdout>, Value) {
    let args = ["auth", "--account", "personal", "--paste"];
    start(root, server.url_for("/token"), &args)
}

fn query_of(url: &str) -> Vec<(String, String)> {
    parse_query(url.split_once('?').expect("a query").1)
}

fn finish(child: Child, mut stdout: BufReader<ChildStdout>, first: &Value) -> Run {
    let mut rest = String::new();
    stdout
        .read_to_string(&mut rest)
        .expect("the rest of stdout");
    let output = child.wait_with_output().expect("the binary finishes");
    Run {
        code: output.status.code().unwrap_or(-1),
        stdout: format!("{first}\n{rest}"),
        stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
    }
}

fn mode(path: &Path) -> u32 {
    std::fs::metadata(path).unwrap().permissions().mode() & 0o777
}

/// Paste mode: give the binary the redirected URL (with the state from its own URL).
fn paste(root: &Path, scope: &str, extra: &[&str]) -> Run {
    let (server, challenge) = token_endpoint(scope, Some("http://127.0.0.1:8765"));
    let mut args = vec!["auth", "--account", "personal", "--paste"];
    args.extend_from_slice(extra);
    let (mut child, stdout, first) = start(root, server.url_for("/token"), &args);
    let pairs = query_of(first["url"].as_str().unwrap());
    *challenge.lock().unwrap() = query_get(&pairs, "code_challenge").unwrap().to_owned();
    let state = query_get(&pairs, "state").unwrap();
    let mut stdin = child.stdin.take().unwrap();
    writeln!(
        stdin,
        "http://127.0.0.1:8765/?code=the-code&state={state}&scope=x"
    )
    .unwrap();
    drop(stdin);
    finish(child, stdout, &first)
}

#[test]
fn paste_mode_signs_the_read_token_in() {
    let dir = account(&[]);
    let out = paste(dir.path(), &READ_SCOPES.join(" "), &[]);
    assert_eq!(out.code, 0, "{}", out.stderr);
    let url = &out.of("auth_url")[0];
    assert_eq!(url["kind"], "read");
    let pairs = query_of(url["url"].as_str().unwrap());
    assert_eq!(
        query_get(&pairs, "scope"),
        Some(READ_SCOPES.join(" ").as_str())
    );
    assert_eq!(query_get(&pairs, "access_type"), Some("offline"));
    assert_eq!(query_get(&pairs, "prompt"), Some("consent"));
    assert_eq!(query_get(&pairs, "code_challenge_method"), Some("S256"));
    let signed = &out.of("signed_in")[0];
    assert_eq!(signed["account"], "personal");
    assert_eq!(signed["kind"], "read");
    assert_eq!(
        signed["scopes"],
        json!([
            "gmail.readonly",
            "calendar.events.readonly",
            "calendar.calendarlist.readonly",
            "tasks.readonly"
        ])
    );
    let token = dir.join("google/personal/read.json");
    assert_eq!(mode(&token), 0o600);
    let text = std::fs::read_to_string(&token).unwrap();
    assert!(text.contains("granted-access-token") && text.contains("granted-refresh-token"));
    assert!(
        !out.stdout.contains("granted-") && !out.stderr.contains("granted-"),
        "no token is printed"
    );
    assert_no_secrets(&out);
}

#[test]
fn the_write_token_is_a_separate_sign_in_that_asks_only_for_the_write_scopes() {
    let dir = account(&[]);
    let out = paste(dir.path(), &WRITE_SCOPES.join(" "), &["--write"]);
    assert_eq!(out.code, 0, "{}", out.stderr);
    let pairs = query_of(out.of("auth_url")[0]["url"].as_str().unwrap());
    assert_eq!(
        query_get(&pairs, "scope"),
        Some(format!("{CALENDAR_EVENTS} {TASKS}").as_str())
    );
    assert_eq!(out.of("signed_in")[0]["kind"], "write");
    assert_eq!(
        out.of("signed_in")[0]["scopes"],
        json!(["calendar.events", "tasks"])
    );
    assert!(out.stderr.contains("WRITE token"), "{}", out.stderr);
    assert_eq!(mode(&dir.join("google/personal/write.json")), 0o600);
    assert!(!dir.join("google/personal/read.json").exists());
}

#[test]
fn a_token_with_a_scope_outside_the_allowlist_is_refused_and_not_written() {
    let dir = account(&[]);
    let wide = format!("{} {CALENDAR_EVENTS}", READ_SCOPES.join(" "));
    let out = paste(dir.path(), &wide, &[]);
    assert_eq!(out.code, 4, "{}", out.stderr);
    assert!(
        out.stderr.contains("refused the read token") && out.stderr.contains("calendar.events"),
        "{}",
        out.stderr
    );
    assert!(out.of("signed_in").is_empty());
    assert!(!dir.join("google/personal/read.json").exists());

    let out = paste(
        dir.path(),
        &format!("{CALENDAR_EVENTS} {TASKS} {GMAIL_READONLY}"),
        &["--write"],
    );
    assert_eq!(out.code, 4, "{}", out.stderr);
    assert!(!dir.join("google/personal/write.json").exists());
}

#[test]
fn a_redirect_from_another_sign_in_is_refused_before_anything_is_sent() {
    let dir = account(&[]);
    let (server, challenge) = token_endpoint(&READ_SCOPES.join(" "), None);
    let (mut child, stdout, first) = start_paste(dir.path(), &server);
    *challenge.lock().unwrap() = "unused".to_owned();
    let mut stdin = child.stdin.take().unwrap();
    writeln!(
        stdin,
        "http://127.0.0.1:8765/?code=the-code&state=another-tab"
    )
    .unwrap();
    drop(stdin);
    let out = finish(child, stdout, &first);
    assert_eq!(out.code, 4, "{}", out.stderr);
    assert!(out.stderr.contains("state mismatch"), "{}", out.stderr);
    assert_eq!(server.count(), 0, "the code was never sent");
    assert!(!dir.join("google/personal/read.json").exists());
}

#[test]
fn text_that_is_not_a_redirect_is_refused() {
    let dir = account(&[]);
    let (server, _) = token_endpoint(&READ_SCOPES.join(" "), None);
    let (mut child, stdout, first) = start_paste(dir.path(), &server);
    let mut stdin = child.stdin.take().unwrap();
    writeln!(stdin, "4/0AbCdEf-just-a-code").unwrap();
    drop(stdin);
    let out = finish(child, stdout, &first);
    assert_ne!(out.code, 0);
    assert!(out.stderr.contains("not a redirect URL"), "{}", out.stderr);
    assert_eq!(server.count(), 0);
}

#[test]
fn listen_mode_takes_the_browser_redirect_on_loopback() {
    let dir = account(&[]);
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let redirect_uri = format!("http://127.0.0.1:{port}");
    let (server, challenge) = token_endpoint(&READ_SCOPES.join(" "), Some(&redirect_uri));
    let port_text = port.to_string();
    let (child, stdout, first) = start(
        dir.path(),
        server.url_for("/token"),
        &["auth", "--account", "personal", "--listen", &port_text],
    );
    assert_eq!(first["redirect_uri"], redirect_uri.as_str());
    let pairs = query_of(first["url"].as_str().unwrap());
    *challenge.lock().unwrap() = query_get(&pairs, "code_challenge").unwrap().to_owned();
    let state = query_get(&pairs, "state").unwrap().to_owned();

    // a stale tab first, then the real redirect
    let get = |target: &str| {
        let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
        let request =
            format!("GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
        stream.write_all(request.as_bytes()).unwrap();
        let mut page = String::new();
        let _ = stream.read_to_string(&mut page);
        page
    };
    assert!(get("/?code=stale&state=other-tab").starts_with("HTTP/1.1 400"));
    let page = get(&format!("/?code=the-code&state={state}"));
    assert!(
        page.starts_with("HTTP/1.1 200") && page.contains("close this tab"),
        "{page}"
    );

    let out = finish(child, stdout, &first);
    assert_eq!(out.code, 0, "{}", out.stderr);
    assert_eq!(out.of("signed_in")[0]["kind"], "read");
    assert!(
        out.stderr
            .contains(&format!("ssh -L {port}:127.0.0.1:{port}")),
        "{}",
        out.stderr
    );
    assert_eq!(mode(&dir.join("google/personal/read.json")), 0o600);
    assert_eq!(
        server.count(),
        1,
        "only the real redirect reached the token endpoint"
    );
}

#[test]
fn a_sign_in_needs_the_client_file_and_a_free_port() {
    let empty = iris_core::scratch::Scratch::new("iris-google-noclient").unwrap();
    let out = common::run(
        empty.path(),
        &[],
        &["auth", "--account", "personal", "--paste"],
        "",
    );
    assert_eq!(out.code, 3, "{}", out.stderr);
    assert!(out.stderr.contains("client_secret.json"), "{}", out.stderr);

    let dir = account(&[]);
    let held = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = held.local_addr().unwrap().port().to_string();
    let out = common::run(
        dir.path(),
        &[],
        &["auth", "--account", "personal", "--listen", &port],
        "",
    );
    assert_eq!(out.code, 1, "{}", out.stderr);
    assert!(out.stderr.contains("listener failed"), "{}", out.stderr);
    assert!(
        out.stdout.is_empty(),
        "no url is printed when the port is busy"
    );
}
