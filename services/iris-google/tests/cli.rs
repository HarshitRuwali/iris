//! The commands of the compiled binary against fake Gmail and Calendar servers: the JSON lines,
//! the exit status, the write token's separate path, `--dry-run`, and that no credential is ever
//! printed.

mod common;

use common::{account, assert_no_secrets, endpoints, fake, fake_answering, run, Run};
use iris_google_access::encode::base64url_encode;
use iris_google_access::scope::TokenKind;
use iris_google_access::testkit::{Fixture, McpFake, ToolReply};
use serde_json::{json, Value};
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

/// `calendar create` for the account `personal`: a one-hour event titled T that ends at `end`,
/// with `extra` arguments after it.
fn create_run(dir: &Path, cal: &McpFake, end: &str, extra: &[&str]) -> Run {
    let mut args = vec![
        "calendar",
        "create",
        "--account",
        "personal",
        "--title",
        "T",
        "--start",
        "2026-12-05T10:00:00Z",
        "--end",
        end,
    ];
    args.extend_from_slice(extra);
    run(dir, &endpoints(None, Some(cal)), &args, "")
}

fn thread(id: &str) -> Value {
    json!({"id": id, "messageCount": 2, "messages": [{
        "id": format!("m-{id}"), "subject": "Invoice", "snippet": "Your invoice", "sender": "billing@example.com",
        "date": "2026-12-01T10:00:00Z", "labelIds": ["INBOX", "UNREAD"]}]})
}

fn event(id: &str, title: &str, start: &str) -> Value {
    json!({"id": id, "summary": title, "status": "confirmed", "start": {"dateTime": start},
        "end": {"dateTime": "2030-01-01T00:00:00Z"}, "htmlLink": "https://calendar.example/e"})
}

#[test]
fn help_and_usage_errors() {
    let dir = account(&[]);
    let help = run(dir.path(), &[], &["--help"], "");
    assert_eq!(help.code, 0);
    assert!(help.stdout.contains("usage: iris-google auth") && help.stdout.contains("exit status"));
    assert_eq!(
        run(dir.path(), &[], &[], "").code,
        0,
        "no arguments shows the help"
    );

    let bad = run(
        dir.path(),
        &[],
        &["gmail", "search", "--account", "personal"],
        "",
    );
    assert_eq!(bad.code, 2);
    assert!(bad.stdout.is_empty());
    assert!(
        bad.stderr.contains("--query is required") && bad.stderr.contains("usage:"),
        "{}",
        bad.stderr
    );
    assert_eq!(run(dir.path(), &[], &["frobnicate"], "").code, 2);
    let name = run(dir.path(), &[], &["check", "--account", "../etc"], "");
    assert_eq!(name.code, 2, "{}", name.stderr);
}

#[test]
fn gmail_search_prints_one_record_per_thread_and_what_the_server_omitted() {
    let mail = fake(
        Fixture::Gmail,
        ToolReply::Structured(json!({"threads": [thread("t1"), thread("t2")],
            "omittedContent": {"omittedReasonCounts": [{"reason": "SPAM", "omittedCount": 3}]}})),
    );
    let dir = account(&[TokenKind::Read]);
    let out = run(
        dir.path(),
        &endpoints(Some(&mail), None),
        &[
            "gmail",
            "search",
            "--account",
            "personal",
            "--query",
            "-in:sent invoice",
            "--max",
            "5",
        ],
        "",
    );
    assert_eq!(out.code, 0, "{}", out.stderr);
    let records = out.records();
    assert!(records.iter().all(|r| r["account"] == "personal"));
    let threads = out.of("thread");
    assert_eq!(threads.len(), 2);
    assert_eq!(threads[0]["messages"][0]["subject"], "Invoice");
    assert_eq!(
        threads[0]["messages"][0]["labels"],
        json!(["INBOX", "UNREAD"])
    );
    let summary = &out.of("search")[0];
    assert_eq!(summary["count"], 2);
    assert_eq!(
        summary["omitted_by_server"][0],
        json!({"reason": "SPAM", "count": 3})
    );
    assert_eq!(mail.calls()[0].1["query"], "-in:sent invoice");
    assert!(mail.violations().is_empty(), "{:?}", mail.violations());
    assert_no_secrets(&out);
}

#[test]
fn gmail_raw_goes_to_stdout_or_a_private_file() {
    let mime = b"From: a@example.com\r\nSubject: hi\r\n\r\nbody \xff\x00 end\r\n".to_vec();
    let mail = fake(
        Fixture::Gmail,
        ToolReply::Structured(json!({"id": "m1", "raw": base64url_encode(&mime)})),
    );
    let dir = account(&[TokenKind::Read]);
    let env = endpoints(Some(&mail), None);
    let args = [
        "gmail",
        "raw",
        "--account",
        "personal",
        "--id",
        "18f123456789abcd",
    ];

    let child = common::command(dir.path(), &env)
        .args(args)
        .output()
        .expect("the binary runs");
    assert!(child.status.success());
    assert_eq!(
        child.stdout, mime,
        "the bytes, and only the bytes, on stdout"
    );

    let target = dir.join("message.eml");
    let to_file = run(
        dir.path(),
        &env,
        &[
            "gmail",
            "raw",
            "--account",
            "personal",
            "--id",
            "18f123456789abcd",
            "--out",
            target.to_str().unwrap(),
        ],
        "",
    );
    assert_eq!(to_file.code, 0, "{}", to_file.stderr);
    assert_eq!(std::fs::read(&target).unwrap(), mime);
    assert_eq!(
        std::fs::metadata(&target).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let record = &to_file.of("raw")[0];
    assert_eq!(
        (record["account"].as_str(), record["bytes"].as_u64()),
        (Some("personal"), Some(mime.len() as u64))
    );

    let bad = run(
        dir.path(),
        &env,
        &["gmail", "raw", "--account", "personal", "--id", "../x"],
        "",
    );
    assert_eq!(bad.code, 2, "{}", bad.stderr);
}

#[test]
fn gmail_labels_and_calendar_events() {
    let mail = fake(
        Fixture::Gmail,
        ToolReply::Structured(json!({"labels": [
            {"labelId": "INBOX", "name": "INBOX", "labelType": "SYSTEM"},
            {"labelId": "Label_1", "name": "Receipts", "labelType": "USER"}]})),
    );
    let cal = fake(
        Fixture::Calendar,
        ToolReply::Structured(
            json!({"events": [event("e1", "Standup", "2026-12-05T09:00:00+05:30")]}),
        ),
    );
    let dir = account(&[TokenKind::Read]);
    let env = endpoints(Some(&mail), Some(&cal));

    let labels = run(
        dir.path(),
        &env,
        &["gmail", "labels", "--account", "personal"],
        "",
    );
    assert_eq!(labels.code, 0, "{}", labels.stderr);
    assert_eq!(labels.of("label").len(), 2);
    assert_eq!(labels.of("labels")[0]["count"], 2);

    let events = run(
        dir.path(),
        &env,
        &[
            "calendar",
            "events",
            "--account",
            "personal",
            "--from",
            "2026-12-05T00:00:00+05:30",
            "--to",
            "2026-12-06T00:00:00+05:30",
        ],
        "",
    );
    assert_eq!(events.code, 0, "{}", events.stderr);
    let found = &events.of("event")[0];
    assert_eq!(
        (
            found["account"].as_str(),
            found["summary"].as_str(),
            found["calendar"].as_str()
        ),
        (Some("personal"), Some("Standup"), Some("primary"))
    );
    assert_eq!(found["start"]["date_time"], "2026-12-05T09:00:00+05:30");
    assert!(cal.violations().is_empty(), "{:?}", cal.violations());

    let bad = run(
        dir.path(),
        &env,
        &[
            "calendar",
            "events",
            "--account",
            "personal",
            "--from",
            "tomorrow",
            "--to",
            "later",
        ],
        "",
    );
    assert_eq!(bad.code, 2, "{}", bad.stderr);
}

#[test]
fn check_shows_the_scopes_of_each_token_and_counts_only() {
    let mail = fake(
        Fixture::Gmail,
        ToolReply::Structured(json!({"labels": [{"labelId": "INBOX", "name": "INBOX"}]})),
    );
    let cal = fake(
        Fixture::Calendar,
        ToolReply::Structured(json!({"calendars": [{"id": "me@example.com"}, {"id": "w@x"}]})),
    );
    let dir = account(&[TokenKind::Read, TokenKind::Write]);
    let out = run(
        dir.path(),
        &endpoints(Some(&mail), Some(&cal)),
        &["check", "--account", "personal"],
        "",
    );
    assert_eq!(out.code, 0, "{}", out.stderr);
    let tokens = out.of("token");
    let scopes = |kind: &str| tokens.iter().find(|t| t["kind"] == kind).unwrap()["scopes"].clone();
    assert_eq!(
        scopes("read"),
        json!([
            "gmail.readonly",
            "calendar.events.readonly",
            "calendar.calendarlist.readonly"
        ])
    );
    assert_eq!(scopes("write"), json!(["calendar.events"]));
    let checks = out.of("check");
    assert_eq!(checks.len(), 2);
    assert_eq!(
        checks.iter().find(|c| c["service"] == "gmail").unwrap()["labels"],
        1
    );
    assert_eq!(
        checks.iter().find(|c| c["service"] == "calendar").unwrap()["calendars"],
        2
    );
    assert!(out.records().iter().all(|r| r["account"] == "personal"));
    assert_eq!(mail.calls().len(), 1, "one call each: counts only");
    assert_no_secrets(&out);
}

#[test]
fn a_server_that_refuses_the_account_is_reported_with_its_status_and_class() {
    let refusing = |_: &str, _: &Value| ToolReply::Structured(json!({}));
    let mail = fake_answering(Fixture::Gmail, refusing);
    // an HTTP 403 for every request, as a server that does not serve this account would send
    let denied = iris_google_access::testkit::Server::start(|_| {
        iris_google_access::testkit::Reply::status_json(
            403,
            &json!({"error": {"code": 403, "message": "This account is not supported.", "status": "PERMISSION_DENIED"}}),
        )
    })
    .unwrap();
    let dir = account(&[TokenKind::Read]);
    let mut env = endpoints(Some(&mail), None);
    env.push(("IRIS_GOOGLE_CALENDAR_URL", denied.url_for("/mcp/v1")));
    let out = run(dir.path(), &env, &["check", "--account", "personal"], "");
    assert_eq!(out.code, 6, "{}", out.stderr);
    let calendar = out
        .of("check")
        .into_iter()
        .find(|c| c["service"] == "calendar")
        .unwrap();
    assert_eq!(calendar["ok"], false);
    assert_eq!(calendar["error"]["status"], 403);
    assert_eq!(calendar["error"]["class"], "http");
    assert!(calendar["error"]["detail"]
        .as_str()
        .unwrap()
        .contains("PERMISSION_DENIED"));
    assert!(
        out.stderr.contains("HTTP 403 PERMISSION_DENIED"),
        "{}",
        out.stderr
    );
    assert!(
        out.stderr.contains("consumer"),
        "the hint says the docs are silent on consumer accounts"
    );
    let gmail = out
        .of("check")
        .into_iter()
        .find(|c| c["service"] == "gmail")
        .unwrap();
    assert_eq!(gmail["ok"], true, "the other service is still checked");
    assert_no_secrets(&out);
}

#[test]
fn tools_lists_each_server_next_to_the_allowlist_and_marks_what_is_refused() {
    let mail = fake(Fixture::Gmail, ToolReply::Structured(json!({})));
    let cal = fake(Fixture::Calendar, ToolReply::Structured(json!({})));
    let dir = account(&[TokenKind::Read]);
    let out = run(
        dir.path(),
        &endpoints(Some(&mail), Some(&cal)),
        &["tools", "--account", "personal"],
        "",
    );
    assert_eq!(out.code, 0, "{}", out.stderr);
    let tools = out.of("tool");
    let find = |service: &str, name: &str| {
        tools
            .iter()
            .find(|t| t["service"] == service && t["name"] == name)
            .unwrap()
            .clone()
    };
    assert_eq!(find("gmail", "trash_message")["refused"], true);
    assert_eq!(find("gmail", "get_message")["read_allowed"], true);
    assert_eq!(find("gmail", "get_message")["refused"], false);
    assert_eq!(find("calendar", "delete_event")["refused"], true);
    assert_eq!(find("calendar", "create_event")["write_allowed"], true);
    assert_eq!(find("calendar", "create_event")["read_allowed"], false);
    let summaries = out.of("tools");
    let refused = |service: &str| {
        summaries.iter().find(|s| s["service"] == service).unwrap()["refused"]
            .as_u64()
            .unwrap()
    };
    assert_eq!((refused("gmail"), refused("calendar")), (21, 4));
    // an allowlisted tool the server does not offer is shown as not offered
    assert_eq!(find("gmail", "search_threads")["offered"], true);
    assert!(tools.iter().all(|t| t["account"] == "personal"));
}

#[test]
fn a_dry_run_prints_the_request_and_calls_and_reads_nothing() {
    let cal = fake(Fixture::Calendar, ToolReply::Structured(json!({})));
    // no account directory at all: a dry run must not need one
    let empty = iris_core::scratch::Scratch::new("iris-google-dry").unwrap();
    let out = run(
        empty.path(),
        &endpoints(None, Some(&cal)),
        &[
            "calendar",
            "create",
            "--account",
            "personal",
            "--title",
            " Dentist ",
            "--start",
            "2026-12-05T10:00:00+05:30",
            "--end",
            "2026-12-05T11:00:00+05:30",
            "--description",
            "Bring the card",
            "--dry-run",
        ],
        "",
    );
    assert_eq!(out.code, 0, "{}", out.stderr);
    let dry = &out.of("dry_run")[0];
    assert_eq!(dry["account"], "personal");
    assert_eq!(dry["tool"], "create_event");
    assert_eq!(dry["arguments"]["notificationLevel"], "NONE");
    assert_eq!(dry["arguments"]["summary"], "Dentist");
    assert_eq!(dry["arguments"]["description"], "Bring the card");
    assert!(dry["arguments"].get("attendees").is_none());
    assert_eq!(cal.server.count(), 0, "nothing was called");
    assert!(
        !empty.join("google").exists(),
        "nothing was created on disk"
    );

    let bad = create_run(empty.path(), &cal, "2026-12-05T09:00:00Z", &["--dry-run"]);
    assert_eq!(
        bad.code, 2,
        "a dry run checks the event too: {}",
        bad.stderr
    );
    let other = create_run(
        empty.path(),
        &cal,
        "2026-12-05T11:00:00Z",
        &["--calendar", "w@group.calendar.google.com", "--dry-run"],
    );
    assert_eq!(other.code, 4, "{}", other.stderr);
}

#[test]
fn creating_an_event_uses_the_write_token_and_never_notifies() {
    let cal = fake_answering(Fixture::Calendar, |tool, _| match tool {
        "search_events" => ToolReply::Structured(json!({})),
        _ => ToolReply::Structured(event("new1", "Dentist", "2026-12-05T04:30:00Z")),
    });
    let dir = account(&[TokenKind::Write]);
    let args = [
        "calendar",
        "create",
        "--account",
        "personal",
        "--title",
        "Dentist",
        "--start",
        "2026-12-05T10:00:00+05:30",
        "--end",
        "2026-12-05T11:00:00+05:30",
    ];
    let out = run(dir.path(), &endpoints(None, Some(&cal)), &args, "");
    assert_eq!(out.code, 0, "{}", out.stderr);
    assert_eq!(out.of("event_created")[0]["event"]["id"], "new1");
    let tool_names: Vec<String> = cal.calls().into_iter().map(|(n, _)| n).collect();
    assert_eq!(tool_names, ["search_events", "create_event"]);
    let sent = &cal.calls()[1].1;
    assert_eq!(sent["notificationLevel"], "NONE");
    assert!(sent.get("attendees").is_none());
    // the bearer token on the wire was the write token, never the read one
    let tokens: Vec<String> = cal
        .server
        .requests()
        .iter()
        .map(|r| r.header("authorization").unwrap().to_owned())
        .collect();
    assert!(
        tokens.iter().all(|t| t == "Bearer fake-write-access"),
        "{tokens:?}"
    );
    assert_no_secrets(&out);

    // run again: the server now has the event, so nothing is created
    let again = fake_answering(Fixture::Calendar, |_, _| {
        ToolReply::Structured(json!({"events": [event("have", "Dentist", "2026-12-05T04:30:00Z")]}))
    });
    let out = run(dir.path(), &endpoints(None, Some(&again)), &args, "");
    assert_eq!(out.code, 0, "{}", out.stderr);
    assert_eq!(out.of("event_exists")[0]["event"]["id"], "have");
    assert!(out.of("event_created").is_empty());
    assert!(again.calls().iter().all(|(n, _)| n != "create_event"));
}

#[test]
fn creating_needs_the_write_token_and_says_how_to_get_it() {
    let cal = fake(Fixture::Calendar, ToolReply::Structured(json!({})));
    let dir = account(&[TokenKind::Read]);
    let out = create_run(dir.path(), &cal, "2026-12-05T11:00:00Z", &[]);
    assert_eq!(out.code, 3, "{}", out.stderr);
    assert!(
        out.stderr.contains("auth --account personal --write"),
        "{}",
        out.stderr
    );
    assert_eq!(cal.server.count(), 0);
    assert!(out.stdout.is_empty());
}

#[test]
fn reading_needs_the_read_token_even_when_a_write_token_exists() {
    let cal = fake(
        Fixture::Calendar,
        ToolReply::Structured(json!({"events": []})),
    );
    let dir = account(&[TokenKind::Write]);
    let out = run(
        dir.path(),
        &endpoints(None, Some(&cal)),
        &[
            "calendar",
            "events",
            "--account",
            "personal",
            "--from",
            "2026-12-05T00:00:00Z",
            "--to",
            "2026-12-06T00:00:00Z",
        ],
        "",
    );
    assert_eq!(out.code, 3, "{}", out.stderr);
    assert!(out.stderr.contains("read.json"), "{}", out.stderr);
    assert_eq!(
        cal.server.count(),
        0,
        "the write token was never presented for a read"
    );
}

#[test]
fn an_approval_request_is_reported_and_exits_5() {
    let cal = fake_answering(Fixture::Calendar, |tool, _| match tool {
        "search_events" => ToolReply::Structured(json!({})),
        _ => ToolReply::InputRequired,
    });
    let dir = account(&[TokenKind::Write]);
    let out = create_run(dir.path(), &cal, "2026-12-05T11:00:00Z", &[]);
    assert_eq!(out.code, 5, "{}", out.stderr);
    assert!(out.stderr.contains("approval"), "{}", out.stderr);
}

#[test]
fn a_loose_client_secret_and_a_bad_endpoint_are_refused_with_status_4() {
    let mail = fake(Fixture::Gmail, ToolReply::Structured(json!({"labels": []})));
    let dir = account(&[TokenKind::Read]);
    let client = dir.join("google/personal/client_secret.json");
    std::fs::set_permissions(&client, std::fs::Permissions::from_mode(0o644)).unwrap();
    // the client file is read only when a token needs refreshing, so ask for a sign-in
    let out = run(
        dir.path(),
        &endpoints(Some(&mail), None),
        &["auth", "--account", "personal", "--paste"],
        "",
    );
    assert_eq!(out.code, 4, "{}", out.stderr);
    assert!(out.stderr.contains("chmod 600"), "{}", out.stderr);
    assert_no_secrets(&out);

    let env = vec![(
        "IRIS_GOOGLE_GMAIL_URL",
        "https://example.com/mcp".to_owned(),
    )];
    let out = run(
        dir.path(),
        &env,
        &["gmail", "labels", "--account", "personal"],
        "",
    );
    assert_eq!(out.code, 4, "{}", out.stderr);
    assert!(out.stdout.is_empty());
    let plain = vec![(
        "IRIS_GOOGLE_GMAIL_URL",
        "http://gmailmcp.googleapis.com/mcp/v1self".to_owned(),
    )];
    assert_eq!(
        run(
            dir.path(),
            &plain,
            &["gmail", "labels", "--account", "personal"],
            ""
        )
        .code,
        4
    );
}

#[test]
fn a_missing_account_says_what_to_do() {
    let empty = iris_core::scratch::Scratch::new("iris-google-none").unwrap();
    let out = run(empty.path(), &[], &["check", "--account", "personal"], "");
    assert_eq!(out.code, 3, "{}", out.stderr);
    assert!(
        out.stderr.contains("read.json") && out.stderr.contains("iris-google auth"),
        "{}",
        out.stderr
    );
    assert!(out.stdout.is_empty());
}
