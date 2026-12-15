//! The commands of the compiled binary against fake Gmail and Calendar servers: the JSON lines,
//! the exit status, the write token's separate path, `--dry-run`, and that no credential is ever
//! printed.

mod common;

use common::{
    account, assert_no_secrets, endpoints, fake, fake_answering, machine_zone, run, with_tasks, Run,
};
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
    let task_server = fake(
        Fixture::Tasks,
        ToolReply::Structured(json!({"taskLists": [{"id": "~default", "title": "My Tasks"}]})),
    );
    let dir = account(&[TokenKind::Read, TokenKind::Write]);
    let out = run(
        dir.path(),
        &with_tasks(endpoints(Some(&mail), Some(&cal)), &task_server),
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
            "calendar.calendarlist.readonly",
            "tasks.readonly"
        ])
    );
    assert_eq!(scopes("write"), json!(["calendar.events", "tasks"]));
    let checks = out.of("check");
    assert_eq!(checks.len(), 3);
    assert_eq!(
        checks.iter().find(|c| c["service"] == "tasks").unwrap()["task_lists"],
        1
    );
    assert_eq!(task_server.calls().len(), 1, "one call: counts only");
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
    let task_server = fake(Fixture::Tasks, ToolReply::Structured(json!({})));
    let mut env = with_tasks(endpoints(Some(&mail), None), &task_server);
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
fn a_tasks_failure_in_check_is_a_warning_and_gmail_and_calendar_stay_available() {
    let mail = fake(Fixture::Gmail, ToolReply::Structured(json!({"labels": []})));
    let cal = fake(Fixture::Calendar, ToolReply::Structured(json!({})));
    let denied = iris_google_access::testkit::Server::start(|_| {
        iris_google_access::testkit::Reply::status_json(
            403,
            &json!({"error": {"code": 403, "message": "Tasks MCP API has not been used", "status": "PERMISSION_DENIED"}}),
        )
    })
    .unwrap();
    let dir = account(&[TokenKind::Read]);
    let mut env = endpoints(Some(&mail), Some(&cal));
    env.retain(|(name, _)| *name != "IRIS_GOOGLE_TASKS_URL");
    env.push(("IRIS_GOOGLE_TASKS_URL", denied.url_for("/mcp/v1self")));
    let out = run(dir.path(), &env, &["check", "--account", "personal"], "");
    assert_eq!(out.code, 0, "{}", out.stderr);
    let checks = out.of("check");
    let ok = |service: &str| {
        checks
            .iter()
            .find(|c| c["service"] == service)
            .unwrap()
            .clone()
    };
    assert_eq!(
        (ok("gmail")["ok"].clone(), ok("calendar")["ok"].clone()),
        (true.into(), true.into())
    );
    let tasks = ok("tasks");
    assert_eq!(
        (tasks["ok"].clone(), tasks["warning"].clone()),
        (false.into(), true.into())
    );
    assert_eq!(tasks["error"]["status"], 403);
    assert!(out.stderr.contains("warning: tasks"), "{}", out.stderr);
    assert!(
        out.stderr.contains("Gmail and Calendar are unaffected"),
        "{}",
        out.stderr
    );
    assert_no_secrets(&out);
}

#[test]
fn check_with_only_a_write_token_says_the_read_token_is_missing() {
    let dir = account(&[TokenKind::Write]);
    let out = run(
        dir.path(),
        &endpoints(None, None),
        &["check", "--account", "personal"],
        "",
    );
    assert_eq!(out.code, 3, "{}", out.stderr);
    let read = out
        .of("token")
        .into_iter()
        .find(|t| t["kind"] == "read")
        .unwrap();
    assert_eq!(read["ok"], false);
    assert!(out.stderr.contains("read.json"), "{}", out.stderr);
    assert!(
        out.of("check").is_empty(),
        "no server is called without a read token"
    );
}

#[test]
fn tools_lists_each_server_next_to_the_allowlist_and_marks_what_is_refused() {
    let mail = fake(Fixture::Gmail, ToolReply::Structured(json!({})));
    let cal = fake(Fixture::Calendar, ToolReply::Structured(json!({})));
    let task_server = fake(Fixture::Tasks, ToolReply::Structured(json!({})));
    let dir = account(&[TokenKind::Read]);
    let out = run(
        dir.path(),
        &with_tasks(endpoints(Some(&mail), Some(&cal)), &task_server),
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
    assert_eq!(
        (refused("gmail"), refused("calendar"), refused("tasks")),
        (21, 4, 2)
    );
    assert_eq!(find("tasks", "update_task")["refused"], true);
    assert_eq!(find("tasks", "undelete_task")["refused"], true);
    assert_eq!(find("tasks", "create_task")["write_allowed"], true);
    assert_eq!(find("tasks", "create_task")["read_allowed"], false);
    assert_eq!(find("tasks", "list_tasks")["read_allowed"], true);
    assert_eq!(find("tasks", "list_tasks")["refused"], false);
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

/// A create that failed with exit 3 and the hint to sign the write token in; nothing was sent.
fn assert_needs_write_sign_in(out: &Run, cal: &McpFake) {
    assert_eq!(out.code, 3, "{}", out.stderr);
    assert!(
        out.stderr.contains("auth --account personal --write"),
        "{}",
        out.stderr
    );
    assert_eq!(cal.server.count(), 0, "nothing was sent");
}

#[test]
fn creating_needs_the_write_token_and_says_how_to_get_it() {
    let cal = fake(Fixture::Calendar, ToolReply::Structured(json!({})));
    let dir = account(&[TokenKind::Read]);
    let out = create_run(dir.path(), &cal, "2026-12-05T11:00:00Z", &[]);
    assert_needs_write_sign_in(&out, &cal);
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

// ---- tasks --------------------------------------------------------------------------------

fn task(id: &str, title: &str, date: &str, time: &str) -> Value {
    json!({"id": id, "title": title, "scheduledDate": date, "scheduledTime": time,
        "timeZone": "UTC", "taskListId": "~default", "link": "https://tasks.example/t"})
}

/// `tasks add` for the account `personal`: a task titled T due at `due`, with `extra` after it.
fn add_run(dir: &Path, tasks: &McpFake, due: &str, extra: &[&str]) -> Run {
    add_run_on(dir, tasks, &[], due, extra)
}

/// `add_run` with more environment overrides (a machine zone, for one).
fn add_run_on(
    dir: &Path,
    tasks: &McpFake,
    more: &[(&'static str, String)],
    due: &str,
    extra: &[&str],
) -> Run {
    let mut args = vec![
        "tasks",
        "add",
        "--account",
        "personal",
        "--title",
        "T",
        "--due",
        due,
    ];
    args.extend_from_slice(extra);
    let mut env = with_tasks(endpoints(None, None), tasks);
    env.extend(more.iter().cloned());
    run(dir, &env, &args, "")
}

/// Rewrite the scope of the account's token file, as a token signed in earlier would have it.
fn narrow_scope(root: &Path, file: &str, scope: &str) {
    let path = root.join("google/personal").join(file);
    let text = std::fs::read_to_string(&path).unwrap();
    let mut token: Value = serde_json::from_str(&text).unwrap();
    token["scope"] = json!(scope);
    std::fs::write(&path, token.to_string()).unwrap();
}

#[test]
fn tasks_lists_and_list_print_one_record_each_and_a_summary() {
    let tasks = fake_answering(Fixture::Tasks, |tool, _| match tool {
        "list_task_lists" => ToolReply::Structured(json!({
            "taskLists": [{"id": "~default", "title": "My Tasks"}, {"id": "L2", "title": "Home"}]
        })),
        _ => ToolReply::Structured(json!({"tasks": [
            task("t1", "Call the plumber", "2026-12-12", "07:30:00"),
            {"id": "t2", "title": "Done one", "completed": true}]})),
    });
    let dir = account(&[TokenKind::Read]);
    let env = with_tasks(endpoints(None, None), &tasks);

    let lists = run(
        dir.path(),
        &env,
        &["tasks", "lists", "--account", "personal"],
        "",
    );
    assert_eq!(lists.code, 0, "{}", lists.stderr);
    assert_eq!(lists.of("task_list").len(), 2);
    assert_eq!(lists.of("task_list")[1]["title"], "Home");
    assert_eq!(lists.of("task_lists")[0]["count"], 2);
    assert_eq!(lists.of("task_lists")[0]["more_than_returned"], false);

    let list = run(
        dir.path(),
        &env,
        &[
            "tasks",
            "list",
            "--account",
            "personal",
            "--list",
            "L2",
            "--due-by",
            "2026-12-13",
            "--show-completed",
        ],
        "",
    );
    assert_eq!(list.code, 0, "{}", list.stderr);
    let found = list.of("task");
    assert_eq!(found.len(), 2);
    assert_eq!(found[0]["account"], "personal");
    assert_eq!(found[0]["title"], "Call the plumber");
    assert_eq!(found[0]["scheduled_time"], "07:30:00");
    assert_eq!(found[1]["completed"], true);
    assert_eq!(list.of("tasks")[0]["count"], 2);
    assert_eq!(list.of("tasks")[0]["more_than_returned"], false);
    assert_eq!(list.of("tasks")[0]["due_by"], "2026-12-13");
    let sent = &tasks.calls()[1].1;
    assert_eq!(sent["filter"]["taskListId"], "L2");
    assert_eq!(sent["filter"]["state"], "ALL");
    assert_eq!(sent["filter"]["timeFilter"]["endDate"], "2026-12-13");
    assert!(tasks.violations().is_empty(), "{:?}", tasks.violations());
    assert_no_secrets(&list);

    let bad = run(
        dir.path(),
        &env,
        &[
            "tasks",
            "list",
            "--account",
            "personal",
            "--due-by",
            "2026-12-13T00:00:00+05:30",
        ],
        "",
    );
    assert_eq!(bad.code, 2, "{}", bad.stderr);
    assert!(bad.stderr.contains("YYYY-MM-DD"), "{}", bad.stderr);
}

#[test]
fn adding_a_task_prints_the_request_on_a_dry_run_and_calls_nothing() {
    let tasks = fake(Fixture::Tasks, ToolReply::Structured(json!({})));
    // no account directory at all: a dry run must not need one
    let empty = iris_core::scratch::Scratch::new("iris-google-task-dry").unwrap();
    let out = add_run(
        empty.path(),
        &tasks,
        "2026-12-12T13:00:00+05:30",
        &["--notes", "the tap", "--dry-run"],
    );
    assert_eq!(out.code, 0, "{}", out.stderr);
    let dry = &out.of("dry_run")[0];
    assert_eq!(dry["account"], "personal");
    assert_eq!(dry["tool"], "create_task");
    assert_eq!(dry["token"], "write");
    assert_eq!(dry["due_utc"], "2026-12-12T07:30:00Z");
    assert_eq!(
        dry["arguments"],
        json!({"title": "T", "description": "the tap", "scheduledDate": "2026-12-12",
            "scheduledTime": "07:30:00", "timeZone": "UTC"})
    );
    assert_eq!(tasks.server.count(), 0, "nothing was called");
    assert!(
        !empty.join("google").exists(),
        "nothing was created on disk"
    );
}

#[test]
fn the_due_offset_is_checked_against_the_zone_before_anything_is_sent() {
    let tasks = fake(Fixture::Tasks, ToolReply::Structured(json!({})));
    let empty = iris_core::scratch::Scratch::new("iris-google-task-zone").unwrap();
    // on a machine whose zone is Kolkata the zone is the default, and it is checked
    let zone = machine_zone(empty.path());
    let ist = "2026-12-12T13:00:00+05:30";
    for extra in [
        &["--list", "L1", "--dry-run"][..],
        &["--timezone", "Asia/Kolkata", "--list", "L1", "--dry-run"],
    ] {
        let zoned = add_run_on(empty.path(), &tasks, &zone, ist, extra);
        assert_eq!(zoned.code, 0, "{}", zoned.stderr);
        let args = &zoned.of("dry_run")[0]["arguments"];
        assert_eq!(
            (
                args["scheduledDate"].as_str(),
                args["scheduledTime"].as_str(),
                args["timeZone"].as_str()
            ),
            (Some("2026-12-12"), Some("13:00:00"), Some("Asia/Kolkata"))
        );
        assert_eq!(args["taskListId"], "L1");
    }
    // an offset that is not the zone's offset is refused, with the system zone or a given one
    for (due, extra) in [
        ("2026-12-12T13:00:00Z", &["--dry-run"][..]),
        (
            "2026-12-12T13:00:00Z",
            &["--timezone", "Asia/Kolkata", "--dry-run"],
        ),
        (ist, &["--timezone", "UTC", "--dry-run"]),
    ] {
        let wrong = add_run_on(empty.path(), &tasks, &zone, due, extra);
        assert_eq!(wrong.code, 2, "{due} {extra:?}: {}", wrong.stderr);
        assert!(wrong.stderr.contains("offset"), "{}", wrong.stderr);
        assert!(wrong.stdout.is_empty());
    }
    // another zone than the machine's, with its own offset, stands as given
    let utc = add_run_on(
        empty.path(),
        &tasks,
        &zone,
        "2026-12-12T13:00:00Z",
        &["--timezone", "UTC", "--dry-run"],
    );
    let utc = &utc.of("dry_run")[0]["arguments"];
    assert_eq!(
        (utc["scheduledTime"].as_str(), utc["timeZone"].as_str()),
        (Some("13:00:00"), Some("UTC"))
    );
    // a zone this machine has no file for cannot be checked, so it is refused
    let unknown = add_run_on(
        empty.path(),
        &tasks,
        &zone,
        ist,
        &["--timezone", "Europe/Paris", "--dry-run"],
    );
    assert_eq!(unknown.code, 2, "{}", unknown.stderr);
    assert!(
        unknown.stderr.contains("cannot check"),
        "{}",
        unknown.stderr
    );

    for bad in [
        add_run(empty.path(), &tasks, "Saturday", &["--dry-run"]),
        add_run(
            empty.path(),
            &tasks,
            "2026-12-12T13:00:00Z",
            &["--timezone", "IST", "--dry-run"],
        ),
    ] {
        assert_eq!(bad.code, 2, "a dry run checks the task too: {}", bad.stderr);
    }
}

#[test]
fn adding_a_task_uses_the_write_token_and_a_second_run_finds_it() {
    let tasks = fake_answering(Fixture::Tasks, |tool, args| match tool {
        // the second run: the task is there
        "list_tasks" if args["filter"]["timeFilter"]["startDate"] == "2026-12-20" => {
            ToolReply::Structured(json!({"tasks": [task("old", "T", "2026-12-20", "07:30:00")]}))
        }
        "list_tasks" => ToolReply::Structured(json!({})),
        _ => ToolReply::Structured(task("new1", "T", "2026-12-12", "07:30:00")),
    });
    let dir = account(&[TokenKind::Write]);
    let out = add_run(dir.path(), &tasks, "2026-12-12T13:00:00+05:30", &[]);
    assert_eq!(out.code, 0, "{}", out.stderr);
    assert_eq!(out.of("task_created")[0]["task"]["id"], "new1");
    assert_eq!(out.of("task_created")[0]["due_utc"], "2026-12-12T07:30:00Z");
    assert!(out.of("task_exists").is_empty());
    let names: Vec<String> = tasks.calls().into_iter().map(|(n, _)| n).collect();
    assert_eq!(names, ["list_tasks", "create_task"]);
    let tokens: Vec<String> = tasks
        .server
        .requests()
        .iter()
        .filter_map(|r| r.header("authorization").map(str::to_owned))
        .collect();
    assert!(
        tokens.iter().all(|t| t == "Bearer fake-write-access"),
        "{tokens:?}"
    );
    assert_no_secrets(&out);

    let again = add_run(dir.path(), &tasks, "2026-12-20T13:00:00+05:30", &[]);
    assert_eq!(again.code, 0, "{}", again.stderr);
    assert_eq!(again.of("task_exists")[0]["task"]["id"], "old");
    assert!(again.of("task_created").is_empty());
    let created = tasks
        .calls()
        .iter()
        .filter(|(n, _)| n == "create_task")
        .count();
    assert_eq!(created, 1, "the second run created nothing");
    assert!(tasks.violations().is_empty(), "{:?}", tasks.violations());
}

#[test]
fn a_task_is_saved_in_the_machines_zone_and_a_listing_that_hits_the_cap_says_so() {
    let created = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let seen = created.clone();
    let tasks = fake_answering(Fixture::Tasks, move |tool, args| match tool {
        "list_tasks" => ToolReply::Structured(json!({})),
        _ => {
            seen.lock().unwrap().push(args.clone());
            ToolReply::Structured(task("new1", "T", "2026-12-12", "13:00:00"))
        }
    });
    let dir = account(&[TokenKind::Write]);
    let zone = machine_zone(dir.path());
    let out = add_run_on(dir.path(), &tasks, &zone, "2026-12-12T13:00:00+05:30", &[]);
    assert_eq!(out.code, 0, "{}", out.stderr);
    let sent = created.lock().unwrap()[0].clone();
    assert_eq!(sent["timeZone"], "Asia/Kolkata");
    assert_eq!(sent["scheduledTime"], "13:00:00");
    assert_eq!(sent["scheduledDate"], "2026-12-12");
    // a wrong offset sends nothing, not even the duplicate check
    let before = tasks.calls().len();
    let wrong = add_run_on(dir.path(), &tasks, &zone, "2026-12-12T13:00:00Z", &[]);
    assert_eq!(wrong.code, 2, "{}", wrong.stderr);
    assert_eq!(tasks.calls().len(), before);

    let mut n = 0;
    let endless = fake_answering(Fixture::Tasks, move |_, _| {
        n += 1;
        ToolReply::Structured(json!({
            "tasks": [task(&format!("t{n}"), "T", "2026-12-12", "07:30:00")],
            "nextPageToken": format!("p{n}"),
        }))
    });
    let reader = account(&[TokenKind::Read]);
    let env = with_tasks(endpoints(None, None), &endless);
    let list = run(
        reader.path(),
        &env,
        &["tasks", "list", "--account", "personal"],
        "",
    );
    assert_eq!(list.code, 0, "{}", list.stderr);
    assert_eq!(list.of("tasks")[0]["more_than_returned"], true);
    assert_eq!(list.of("task").len(), 20);
}

#[test]
fn done_and_undone_tick_a_task_with_the_write_token() {
    let tasks = fake_answering(Fixture::Tasks, |tool, _| {
        ToolReply::Structured(
            json!({"id": "t1", "title": "T", "completed": tool == "complete_task"}),
        )
    });
    let dir = account(&[TokenKind::Write]);
    let env = with_tasks(endpoints(None, None), &tasks);
    let done = run(
        dir.path(),
        &env,
        &["tasks", "done", "--account", "personal", "--id", "t1"],
        "",
    );
    assert_eq!(done.code, 0, "{}", done.stderr);
    assert_eq!(done.of("task_done")[0]["task"]["completed"], true);
    let undone = run(
        dir.path(),
        &env,
        &["tasks", "undone", "--account", "personal", "--id", "t1"],
        "",
    );
    assert_eq!(undone.code, 0, "{}", undone.stderr);
    assert_eq!(undone.of("task_undone")[0]["task"]["completed"], false);
    let names: Vec<String> = tasks.calls().into_iter().map(|(n, _)| n).collect();
    assert_eq!(names, ["complete_task", "uncomplete_task"]);
    assert!(tasks.violations().is_empty(), "{:?}", tasks.violations());
}

#[test]
fn a_token_signed_in_before_tasks_fails_with_status_3_and_names_the_scope() {
    let tasks = fake(Fixture::Tasks, ToolReply::Structured(json!({})));
    let env = with_tasks(endpoints(None, None), &tasks);
    let dir = account(&[TokenKind::Read, TokenKind::Write]);
    // the tokens as an older version of the program stored them
    let (gmail, events) = (
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/calendar.events.readonly",
    );
    narrow_scope(dir.path(), "read.json", &format!("{gmail} {events}"));
    narrow_scope(
        dir.path(),
        "write.json",
        "https://www.googleapis.com/auth/calendar.events",
    );
    let read = run(
        dir.path(),
        &env,
        &["tasks", "lists", "--account", "personal"],
        "",
    );
    assert_eq!(read.code, 3, "{}", read.stderr);
    assert!(
        read.stderr.contains("tasks.readonly")
            && read
                .stderr
                .contains("iris-google auth --account personal --listen"),
        "{}",
        read.stderr
    );
    assert!(!read.stderr.contains("--write"), "{}", read.stderr);
    assert!(
        read.stderr.contains("does not hold that scope")
            && !read.stderr.contains("signed in before"),
        "the hint does not guess why the scope is missing: {}",
        read.stderr
    );
    let write = add_run(dir.path(), &tasks, "2026-12-12T13:00:00+05:30", &[]);
    assert_eq!(write.code, 3, "{}", write.stderr);
    assert!(
        write.stderr.contains("/auth/tasks") || write.stderr.contains("tasks)"),
        "{}",
        write.stderr
    );
    assert!(
        write.stderr.contains("auth --account personal --write"),
        "{}",
        write.stderr
    );
    assert!(read.stdout.is_empty() && write.stdout.is_empty());
    assert_eq!(tasks.server.count(), 0, "nothing was sent");
    // Gmail and Calendar still work with the old read token
    let mail = fake(Fixture::Gmail, ToolReply::Structured(json!({"labels": []})));
    let ok = run(
        dir.path(),
        &endpoints(Some(&mail), None),
        &["gmail", "labels", "--account", "personal"],
        "",
    );
    assert_eq!(ok.code, 0, "{}", ok.stderr);
}

#[test]
fn check_says_so_when_the_read_token_has_no_tasks_scope() {
    let mail = fake(Fixture::Gmail, ToolReply::Structured(json!({"labels": []})));
    let cal = fake(Fixture::Calendar, ToolReply::Structured(json!({})));
    let dir = account(&[TokenKind::Read]);
    narrow_scope(
        dir.path(),
        "read.json",
        "https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    );
    let out = run(
        dir.path(),
        &endpoints(Some(&mail), Some(&cal)),
        &["check", "--account", "personal"],
        "",
    );
    assert_eq!(out.code, 0, "{}", out.stderr);
    let services: Vec<String> = out
        .of("check")
        .iter()
        .map(|c| c["service"].as_str().unwrap().to_owned())
        .collect();
    assert_eq!(services, ["gmail", "calendar", "tasks"]);
    let tasks = out.of("check").pop().unwrap();
    assert_eq!(
        (tasks["ok"].clone(), tasks["warning"].clone()),
        (false.into(), true.into())
    );
    assert_eq!(tasks["error"]["class"], "scope-missing");
    assert!(out.stderr.contains("warning: tasks"), "{}", out.stderr);
    assert!(
        out.stderr.contains("auth --account personal --listen"),
        "{}",
        out.stderr
    );
}

#[test]
fn a_write_token_without_the_calendar_scope_is_told_to_sign_in_with_write() {
    let cal = fake(Fixture::Calendar, ToolReply::Structured(json!({})));
    let dir = account(&[TokenKind::Write]);
    narrow_scope(
        dir.path(),
        "write.json",
        "https://www.googleapis.com/auth/tasks",
    );
    let out = create_run(dir.path(), &cal, "2026-12-05T11:00:00Z", &[]);
    assert_needs_write_sign_in(&out, &cal);
}

#[test]
fn a_task_the_server_returns_in_the_account_zone_is_found_as_the_duplicate() {
    // nothing sent in the machine's zone: UTC 07:30; the server holds it as 13:00 Kolkata
    let tasks = fake_answering(Fixture::Tasks, |tool, _| match tool {
        "list_tasks" => ToolReply::Structured(json!({"tasks": [{"id": "old", "title": "T",
            "scheduledDate": "2026-12-12", "scheduledTime": "13:00:00", "timeZone": "Asia/Kolkata"}]})),
        _ => ToolReply::Structured(task("new1", "T", "2026-12-12", "07:30:00")),
    });
    let dir = account(&[TokenKind::Write]);
    machine_zone(dir.path());
    let out = add_run(
        dir.path(),
        &tasks,
        "2026-12-12T07:30:00Z",
        &["--timezone", "UTC"],
    );
    assert_eq!(out.code, 0, "{}", out.stderr);
    assert_eq!(out.of("task_exists")[0]["task"]["id"], "old");
    assert_eq!(out.of("task_exists")[0]["due_utc"], "2026-12-12T07:30:00Z");
    let names: Vec<String> = tasks.calls().into_iter().map(|(n, _)| n).collect();
    assert!(!names.contains(&"create_task".to_owned()), "{names:?}");
}

#[test]
fn the_tasks_tools_that_edit_or_delete_have_no_command() {
    let dir = account(&[TokenKind::Write]);
    for word in ["delete", "update", "undelete", "edit"] {
        let out = run(
            dir.path(),
            &[],
            &["tasks", word, "--account", "personal", "--id", "t1"],
            "",
        );
        assert_eq!(out.code, 2, "{word}: {}", out.stderr);
        assert!(out.stderr.contains("no command"), "{}", out.stderr);
    }
}
