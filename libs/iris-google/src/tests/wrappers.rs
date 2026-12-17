//! The Gmail and Calendar wrappers against fake servers that check every argument against the
//! recorded schemas: pagination, RAW decoding, the duplicate check before a create, and
//! `notificationLevel` on every create.

use super::{client, fake_answering, fake_with};
use crate::calendar::{create_event_arguments, Calendar, NewEvent, DUPLICATE_PAGES};
use crate::encode::base64url_encode;
use crate::error::Error;
use crate::gmail::Gmail;
use crate::testkit::{Fixture, McpFake, StaticAuth, ToolReply};
use serde_json::{json, Value};

fn thread(id: &str, subject: &str) -> Value {
    json!({"id": id, "messageCount": 1, "viewUrl": "https://mail.example/t", "messages": [{
        "id": format!("m-{id}"), "threadId": id, "subject": subject, "snippet": "snip",
        "sender": "a@example.com", "date": "2026-12-01T10:00:00Z", "labelIds": ["INBOX"]}]})
}

fn gmail(fake: &McpFake) -> Gmail<StaticAuth> {
    Gmail::new(client(fake, StaticAuth::read("tok")))
}

/// The distinct tools the fake was called with, sorted.
fn tools_used(fake: &McpFake) -> Vec<String> {
    let mut used = names(fake);
    used.sort();
    used.dedup();
    used
}

pub(super) fn names(fake: &McpFake) -> Vec<String> {
    fake.calls().into_iter().map(|(name, _)| name).collect()
}

#[test]
fn a_search_follows_page_tokens_and_stops_at_max() {
    let mut page = 0;
    let fake = fake_answering(Fixture::Gmail, move |_, _| {
        page += 1;
        match page {
            1 => ToolReply::Structured(
                json!({"threads": [thread("t1", "a"), thread("t2", "b")], "nextPageToken": "p2"}),
            ),
            // the server returns more than asked for: the surplus is dropped
            _ => ToolReply::Structured(
                json!({"threads": [thread("t3", "c"), thread("t4", "d"), thread("t5", "e")], "nextPageToken": "p3"}),
            ),
        }
    });
    let found = gmail(&fake).search("from:a newer_than:7d", 3).unwrap();
    let ids: Vec<&str> = found.threads.iter().map(|t| t.id.as_str()).collect();
    assert_eq!(ids, ["t1", "t2", "t3"]);
    let calls = fake.calls();
    assert_eq!(calls.len(), 2, "no third page once max is reached");
    assert_eq!(
        calls[0].1,
        json!({"query": "from:a newer_than:7d", "pageSize": 3})
    );
    assert_eq!(
        calls[1].1,
        json!({"query": "from:a newer_than:7d", "pageSize": 1, "pageToken": "p2"})
    );
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
    let first = &found.threads[0];
    assert_eq!(first.messages[0].subject.as_deref(), Some("a"));
    assert_eq!(first.message_count, Some(1));
}

#[test]
fn a_big_search_asks_for_pages_of_fifty() {
    let fake = fake_answering(Fixture::Gmail, |_, args| {
        let want = args["pageSize"].as_u64().unwrap();
        let from = args
            .get("pageToken")
            .and_then(Value::as_str)
            .map_or(0, |t| t.parse::<u64>().unwrap());
        let threads: Vec<Value> = (from..from + want)
            .map(|n| thread(&format!("t{n}"), "s"))
            .collect();
        ToolReply::Structured(
            json!({"threads": threads, "nextPageToken": (from + want).to_string()}),
        )
    });
    let found = gmail(&fake).search("in:inbox", 120).unwrap();
    assert_eq!(found.threads.len(), 120);
    let sizes: Vec<u64> = fake
        .calls()
        .iter()
        .map(|(_, a)| a["pageSize"].as_u64().unwrap())
        .collect();
    assert_eq!(sizes, [50, 50, 20]);
    assert!(fake.violations().is_empty());
}

#[test]
fn a_search_ends_when_results_end_when_a_token_repeats_and_for_max_zero() {
    let fake = fake_answering(Fixture::Gmail, |_, _| {
        ToolReply::Structured(json!({"threads": [thread("only", "s")], "nextPageToken": "same"}))
    });
    let found = gmail(&fake).search("x", 100).unwrap();
    assert_eq!(fake.calls().len(), 2, "the repeated token ends it");
    assert_eq!(found.threads.len(), 2);

    let empty = fake_with(Fixture::Gmail, ToolReply::Structured(json!({})));
    assert!(gmail(&empty).search("x", 10).unwrap().threads.is_empty());
    assert_eq!(
        empty.calls().len(),
        1,
        "{{}} is an empty result, not an error"
    );

    let none = fake_with(Fixture::Gmail, ToolReply::Structured(json!({})));
    assert!(gmail(&none).search("x", 0).unwrap().threads.is_empty());
    assert_eq!(none.server.count(), 0);
}

#[test]
fn what_the_server_filtered_out_is_reported_not_hidden() {
    let mut page = 0;
    let fake = fake_answering(Fixture::Gmail, move |_, _| {
        page += 1;
        let next = if page == 1 { json!("p2") } else { Value::Null };
        let mut body = json!({"threads": [thread(&format!("t{page}"), "s")],
            "omittedContent": {"omittedReasonCounts": [
                {"reason": "PROMPT_INJECTION_SUSPECTED", "omittedCount": 2}, {"reason": "SPAM", "omittedCount": "1"}]}});
        if !next.is_null() {
            body["nextPageToken"] = next;
        }
        ToolReply::Structured(body)
    });
    let found = gmail(&fake).search("x", 10).unwrap();
    let injection = found
        .omitted
        .iter()
        .find(|o| o.reason == "PROMPT_INJECTION_SUSPECTED")
        .unwrap();
    assert_eq!(injection.count, 4);
    assert_eq!(
        found
            .omitted
            .iter()
            .find(|o| o.reason == "SPAM")
            .unwrap()
            .count,
        2
    );
}

/// Standard base64 with padding, to prove the decoder takes it too.
fn standard_base64(bytes: &[u8]) -> String {
    let mut text = base64url_encode(bytes).replace('-', "+").replace('_', "/");
    while !text.len().is_multiple_of(4) {
        text.push('=');
    }
    text
}

#[test]
fn a_raw_message_is_decoded_whatever_encoding_the_field_uses() {
    let mime: Vec<u8> =
        b"From: a@example.com\r\nSubject: hi\r\n\r\nbody \xfb\xff\xfe\xfa\xfb\x00 end".to_vec();
    for encoded in [base64url_encode(&mime), standard_base64(&mime)] {
        let fake = fake_with(
            Fixture::Gmail,
            ToolReply::Structured(json!({"id": "m1", "raw": encoded})),
        );
        let got = gmail(&fake).message_raw("18f123456789abcd").unwrap();
        assert_eq!(got, mime);
        assert_eq!(
            fake.calls()[0].1,
            json!({"messageId": "18f123456789abcd", "messageFormat": "RAW"})
        );
        assert!(fake.violations().is_empty());
    }
    assert!(
        standard_base64(&mime).contains(['+', '/', '=']),
        "the test data exercises the standard alphabet"
    );
}

#[test]
fn a_raw_reply_without_the_field_or_with_junk_is_an_error_and_a_bad_id_sends_nothing() {
    let missing = fake_with(Fixture::Gmail, ToolReply::Structured(json!({"id": "m1"})));
    assert!(matches!(
        gmail(&missing).message_raw("m1"),
        Err(Error::Protocol(_))
    ));
    let junk = fake_with(
        Fixture::Gmail,
        ToolReply::Structured(json!({"raw": "not base64 !!"})),
    );
    assert!(matches!(
        gmail(&junk).message_raw("m1"),
        Err(Error::Protocol(_))
    ));
    let probe = fake_with(Fixture::Gmail, ToolReply::Structured(json!({})));
    for id in ["", "../x", "a b", "a/b"] {
        assert_eq!(
            gmail(&probe).message_raw(id).unwrap_err().class(),
            "input",
            "{id:?}"
        );
    }
    assert_eq!(probe.server.count(), 0);
}

#[test]
fn a_thread_and_the_labels_are_read() {
    let fake = fake_answering(Fixture::Gmail, |tool, _| match tool {
        "get_thread" => ToolReply::Structured(json!({"id": "t9", "messageCount": 2, "messages": [
            {"id": "m1", "subject": "one"}, {"id": "m2", "subject": "two"}]})),
        _ => ToolReply::Structured(json!({"labels": [
            {"labelId": "INBOX", "name": "INBOX", "labelType": "SYSTEM"},
            {"labelId": "Label_1", "name": "Receipts", "labelType": "USER"}, {"name": "no id"}]})),
    });
    let mut mail = gmail(&fake);
    let t = mail.thread_minimal("t9").unwrap();
    assert_eq!(
        (t.id.as_str(), t.message_count, t.messages.len()),
        ("t9", Some(2), 2)
    );
    let labels = mail.labels().unwrap();
    assert_eq!(labels.len(), 2);
    assert_eq!(labels[1].name, "Receipts");
    assert_eq!(labels[1].kind.as_deref(), Some("USER"));
    assert_eq!(
        fake.calls()[0].1,
        json!({"threadId": "t9", "messageFormat": "MINIMAL"})
    );
    assert!(fake.violations().is_empty());
}

#[test]
fn every_gmail_call_matches_the_recorded_schema_and_uses_only_read_tools() {
    let fake = fake_answering(Fixture::Gmail, |tool, _| match tool {
        "search_threads" => {
            ToolReply::Structured(json!({"threads": [thread("t1", "s")], "nextPageToken": "n"}))
        }
        "get_message" => ToolReply::Structured(json!({"raw": "QQ"})),
        "get_thread" => ToolReply::Structured(json!({"id": "t1"})),
        _ => ToolReply::Structured(json!({"labels": []})),
    });
    let mut mail = gmail(&fake);
    mail.search("q", 60).unwrap();
    mail.message_raw("m1").unwrap();
    mail.thread_minimal("t1").unwrap();
    mail.labels().unwrap();
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
    let used = tools_used(&fake);
    assert_eq!(
        used,
        ["get_message", "get_thread", "list_labels", "search_threads"]
    );
}

// ---- calendar -----------------------------------------------------------------------------

fn calendar(fake: &McpFake) -> Calendar<StaticAuth> {
    Calendar::new(client(fake, StaticAuth::read("tok")))
}

fn writer(fake: &McpFake) -> Calendar<StaticAuth> {
    Calendar::new(client(fake, StaticAuth::write("tok")))
}

fn dentist() -> NewEvent {
    NewEvent {
        title: "Dentist".to_owned(),
        start: "2026-12-05T10:00:00+05:30".to_owned(),
        end: "2026-12-05T11:00:00+05:30".to_owned(),
        ..NewEvent::default()
    }
}

fn event(id: &str, summary: &str, start: &str) -> Value {
    json!({"id": id, "summary": summary, "status": "confirmed",
        "start": {"dateTime": start}, "end": {"dateTime": "2030-01-01T00:00:00Z"}})
}

#[test]
fn calendars_events_and_one_event_are_read_with_paging() {
    let fake = fake_answering(Fixture::Calendar, move |tool, args| match tool {
        "list_calendars" => {
            if args.get("pageToken").is_none() {
                ToolReply::Structured(
                    json!({"calendars": [{"id": "me@example.com", "summary": "Me", "timeZone": "Europe/London"}], "nextPageToken": "c2"}),
                )
            } else {
                ToolReply::Structured(
                    json!({"calendars": [{"id": "work@group.calendar.google.com"}]}),
                )
            }
        }
        "list_events" if args.get("pageToken").is_none() => ToolReply::Structured(
            json!({"events": [event("e1", "One", "2026-12-05T10:00:00+05:30")], "nextPageToken": "e2"}),
        ),
        "list_events" => ToolReply::Structured(
            json!({"events": [event("e2", "Two", "2026-12-06T10:00:00+05:30")]}),
        ),
        _ => ToolReply::Structured(event("e1", "One", "2026-12-05T10:00:00+05:30")),
    });
    let mut cal = calendar(&fake);
    let calendars = cal.calendars().unwrap();
    assert_eq!(calendars.len(), 2);
    assert_eq!(calendars[0].time_zone.as_deref(), Some("Europe/London"));

    let from = "2026-12-05T00:00:00+05:30";
    let to = "2026-12-07T00:00:00+05:30";
    let events = cal.events(None, from, to).unwrap();
    assert_eq!(
        events.iter().map(|e| e.id.as_str()).collect::<Vec<_>>(),
        ["e1", "e2"]
    );
    let calls = fake.calls();
    let first_events = calls.iter().find(|(t, _)| t == "list_events").unwrap();
    assert_eq!(
        first_events.1,
        json!({"startTime": from, "endTime": to, "orderBy": "startTime", "pageSize": 250})
    );
    cal.events(Some("work@group.calendar.google.com"), from, to)
        .unwrap();
    let with_calendar = fake
        .calls()
        .into_iter()
        .filter(|(t, a)| t == "list_events" && a.get("calendarId").is_some())
        .count();
    assert_eq!(with_calendar, 2);

    let one = cal
        .event("abc_20261205T100000Z", Some("me@example.com"))
        .unwrap();
    assert_eq!(one.summary.as_deref(), Some("One"));
    assert_eq!(
        one.start.unwrap().date_time.as_deref(),
        Some("2026-12-05T10:00:00+05:30")
    );
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
    assert_eq!(
        names(&fake)
            .iter()
            .filter(|n| *n == "list_calendars")
            .count(),
        2,
        "both pages"
    );
}

#[test]
fn bad_times_and_ids_send_nothing() {
    let fake = fake_with(Fixture::Calendar, ToolReply::Structured(json!({})));
    let mut cal = calendar(&fake);
    for (from, to) in [
        ("2026-12-05", "2026-12-06"),
        ("2026-12-06T00:00:00Z", "2026-12-05T00:00:00Z"),
        ("x", "y"),
    ] {
        assert_eq!(
            cal.events(None, from, to).unwrap_err().class(),
            "input",
            "{from} {to}"
        );
    }
    assert_eq!(cal.event("a/b", None).unwrap_err().class(), "input");
    assert_eq!(
        cal.events(
            Some("bad id"),
            "2026-12-05T00:00:00Z",
            "2026-12-06T00:00:00Z"
        )
        .unwrap_err()
        .class(),
        "input"
    );
    assert_eq!(fake.server.count(), 0);
}

fn create_calls(fake: &McpFake) -> Vec<Value> {
    fake.calls()
        .into_iter()
        .filter(|(t, _)| t == "create_event")
        .map(|(_, a)| a)
        .collect()
}

#[test]
fn an_event_is_searched_for_and_then_created_with_notifications_off() {
    let fake = fake_answering(Fixture::Calendar, |tool, _| match tool {
        "search_events" => ToolReply::Structured(json!({})),
        _ => ToolReply::Structured(event("new1", "Dentist", "2026-12-05T04:30:00Z")),
    });
    let mut cal = writer(&fake);
    let created = cal.create_event(&dentist()).unwrap();
    assert!(!created.existed);
    assert_eq!(created.event.id, "new1");
    assert_eq!(
        names(&fake),
        ["search_events", "create_event"],
        "the search comes first"
    );
    let sent = create_calls(&fake);
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0]["notificationLevel"], "NONE");
    assert!(
        sent[0].get("attendees").is_none(),
        "nobody is invited unless asked"
    );
    assert_eq!(
        sent[0],
        create_event_arguments(&dentist()).unwrap(),
        "the dry run prints what is sent"
    );
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
}

#[test]
fn attendees_go_out_only_when_given_and_notifications_stay_off() {
    let fake = fake_answering(Fixture::Calendar, |tool, _| match tool {
        "search_events" => ToolReply::Structured(json!({})),
        _ => ToolReply::Structured(event("n", "Dentist", "2026-12-05T04:30:00Z")),
    });
    let mut cal = writer(&fake);
    let mut with = dentist();
    with.description = Some("<b>card</b>".to_owned());
    with.attendees = vec!["guest@example.com".to_owned()];
    cal.create_event(&with).unwrap();
    cal.create_event(&NewEvent {
        title: "Other".to_owned(),
        ..dentist()
    })
    .unwrap();
    let sent = create_calls(&fake);
    assert_eq!(sent.len(), 2);
    assert_eq!(sent[0]["attendees"][0]["email"], "guest@example.com");
    assert_eq!(sent[0]["description"], "<b>card</b>");
    assert!(
        sent.iter().all(|a| a["notificationLevel"] == "NONE"),
        "{sent:?}"
    );
    assert!(sent[1].get("attendees").is_none());
    assert!(fake.violations().is_empty());
}

#[test]
fn an_event_with_the_same_title_and_start_is_returned_and_nothing_is_created() {
    let fake = fake_answering(Fixture::Calendar, |_, _| {
        let mut cancelled = event("gone", "Dentist", "2026-12-05T10:00:00+05:30");
        cancelled["status"] = json!("cancelled");
        ToolReply::Structured(json!({"events": [
            // another start
            event("other", "Dentist", "2026-12-05T11:00:00+05:30"),
            // the right title and start, but cancelled: not a match
            cancelled,
            // the same instant written with another offset: the match
            event("dup", "Dentist", "2026-12-05T04:30:00Z"),
        ]}))
    });
    let created = writer(&fake).create_event(&dentist()).unwrap();
    assert!(created.existed);
    assert_eq!(created.event.id, "dup");
    assert_eq!(
        names(&fake),
        ["search_events"],
        "create_event was never called"
    );
}

#[test]
fn a_near_miss_is_not_a_duplicate() {
    let fake = fake_answering(Fixture::Calendar, |tool, _| match tool {
        "search_events" => ToolReply::Structured(json!({"events": [
            event("a", "Dentist appointment", "2026-12-05T10:00:00+05:30"),
            event("b", "Dentist", "2026-12-05T10:00:01+05:30"),
            event("c", "dentist", "2026-12-05T10:00:00+05:30"),
            {"id": "d", "summary": "Dentist", "start": {"date": "2026-12-05"}}]})),
        _ => ToolReply::Structured(event("new", "Dentist", "2026-12-05T04:30:00Z")),
    });
    let created = writer(&fake).create_event(&dentist()).unwrap();
    assert!(!created.existed);
    assert_eq!(names(&fake), ["search_events", "create_event"]);
}

#[test]
fn the_duplicate_search_reads_a_bounded_number_of_pages() {
    let mut n = 0;
    let fake = fake_answering(Fixture::Calendar, move |tool, _| {
        if tool == "create_event" {
            return ToolReply::Structured(event("new", "Dentist", "2026-12-05T04:30:00Z"));
        }
        n += 1;
        ToolReply::Structured(
            json!({"events": [event("x", "Unrelated", "2026-01-01T00:00:00Z")], "nextPageToken": format!("page-{n}")}),
        )
    });
    writer(&fake).create_event(&dentist()).unwrap();
    let searches = fake
        .calls()
        .iter()
        .filter(|(t, _)| t == "search_events")
        .count();
    assert_eq!(searches, DUPLICATE_PAGES);
    assert_eq!(create_calls(&fake).len(), 1);
    assert!(fake.violations().is_empty());
}

#[test]
fn another_calendar_is_refused_because_it_cannot_be_checked_for_a_duplicate() {
    let fake = fake_with(Fixture::Calendar, ToolReply::Structured(json!({})));
    let mut on_other = dentist();
    on_other.calendar = Some("work@group.calendar.google.com".to_owned());
    match writer(&fake).create_event(&on_other).unwrap_err() {
        Error::DuplicateCheckUnavailable { calendar } => {
            assert_eq!(calendar, "work@group.calendar.google.com")
        }
        other => panic!("{other}"),
    }
    assert_eq!(fake.server.count(), 0);
}

#[test]
fn a_read_token_cannot_create_and_a_bad_event_sends_nothing() {
    let fake = fake_with(Fixture::Calendar, ToolReply::Structured(json!({})));
    match calendar(&fake).create_event(&dentist()).unwrap_err() {
        Error::Refused { tool, kind } => {
            assert_eq!(
                (tool.as_str(), kind),
                ("create_event", crate::scope::TokenKind::Read)
            );
        }
        other => panic!("{other}"),
    }
    let mut bad = dentist();
    bad.end = bad.start.clone();
    assert_eq!(
        writer(&fake).create_event(&bad).unwrap_err().class(),
        "input"
    );
    assert_eq!(fake.server.count(), 0, "nothing reached the socket");
}

#[test]
fn a_create_reply_without_an_id_and_an_approval_request_are_errors_and_not_retried() {
    let no_id = fake_answering(Fixture::Calendar, |tool, _| match tool {
        "search_events" => ToolReply::Structured(json!({})),
        _ => ToolReply::Structured(json!({"summary": "Dentist"})),
    });
    assert!(matches!(
        writer(&no_id).create_event(&dentist()),
        Err(Error::Protocol(_))
    ));

    let approval = fake_answering(Fixture::Calendar, |tool, _| match tool {
        "search_events" => ToolReply::Structured(json!({})),
        _ => ToolReply::InputRequired,
    });
    assert!(matches!(
        writer(&approval).create_event(&dentist()),
        Err(Error::NeedsApproval(_))
    ));
    assert_eq!(
        create_calls(&approval).len(),
        1,
        "a create that needs approval is not replayed"
    );
}

#[test]
fn every_calendar_call_matches_the_recorded_schema() {
    let fake = fake_answering(Fixture::Calendar, |tool, _| match tool {
        "list_calendars" => ToolReply::Structured(json!({"calendars": []})),
        "list_events" => ToolReply::Structured(json!({"events": []})),
        "search_events" => ToolReply::Structured(json!({"events": [], "nextPageToken": "n"})),
        _ => ToolReply::Structured(event("id1", "Dentist", "2026-12-05T04:30:00Z")),
    });
    let mut read = calendar(&fake);
    read.calendars().unwrap();
    read.events(
        Some("me@example.com"),
        "2026-12-05T00:00:00Z",
        "2026-12-06T00:00:00Z",
    )
    .unwrap();
    read.event("id1", None).unwrap();
    let mut write = writer(&fake);
    write.create_event(&dentist()).unwrap();
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
    let used = tools_used(&fake);
    assert_eq!(
        used,
        [
            "create_event",
            "get_event",
            "list_calendars",
            "list_events",
            "search_events"
        ]
    );
}
