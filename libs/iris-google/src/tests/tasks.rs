//! The Tasks wrapper against a fake server that checks every argument against the recorded
//! schemas: listing with filters and paging, the request of a create, the duplicate check before
//! it, and the scope and allowlist refusals that send nothing.

use super::wrappers::names;
use super::{client, fake_answering, fake_with};
use crate::error::Error;
use crate::mcp::is_allowed;
use crate::scope::{TokenKind, GMAIL_READONLY, TASKS_READONLY};
use crate::tasks::{create_task_arguments, NewTask, Tasks, DUPLICATE_PAGES, MAX_PAGES};
use crate::testkit::{Fixture, McpFake, StaticAuth, ToolReply};
use serde_json::{json, Value};

fn reader(fake: &McpFake) -> Tasks<StaticAuth> {
    Tasks::new(client(fake, StaticAuth::read("tok")))
}

fn writer(fake: &McpFake) -> Tasks<StaticAuth> {
    Tasks::new(client(fake, StaticAuth::write("tok")))
}

fn plumber() -> NewTask {
    NewTask {
        title: "Call the plumber".to_owned(),
        due: "2026-12-12T13:00:00+05:30".to_owned(),
        ..NewTask::default()
    }
}

fn task(id: &str, title: &str, date: &str, time: &str) -> Value {
    json!({"id": id, "title": title, "scheduledDate": date, "scheduledTime": time,
        "timeZone": "UTC", "taskListId": "~default"})
}

fn calls_of(fake: &McpFake, tool: &str) -> Vec<Value> {
    fake.calls()
        .into_iter()
        .filter(|(name, _)| name == tool)
        .map(|(_, args)| args)
        .collect()
}

#[test]
fn task_lists_are_read_and_a_truncated_answer_is_reported() {
    let fake = fake_with(
        Fixture::Tasks,
        ToolReply::Structured(json!({
            "taskLists": [{"id": "~default", "title": "My Tasks"}, {"id": "L2"}],
            "hasMoreItems": true,
        })),
    );
    let lists = reader(&fake).lists().unwrap();
    assert_eq!(lists.lists.len(), 2);
    assert_eq!(lists.lists[0].title.as_deref(), Some("My Tasks"));
    assert_eq!(lists.lists[1].title, None);
    assert!(lists.has_more);
    assert_eq!(
        fake.calls(),
        [("list_task_lists".to_owned(), json!({"pageSize": 100}))]
    );
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());

    let none = fake_with(Fixture::Tasks, ToolReply::Structured(json!({})));
    let empty = reader(&none).lists().unwrap();
    assert!(empty.lists.is_empty() && !empty.has_more);
}

#[test]
fn tasks_are_listed_with_the_filter_and_every_page() {
    let fake = fake_answering(Fixture::Tasks, |_, args| {
        if args.get("pageToken").is_none() {
            ToolReply::Structured(json!({
                "tasks": [task("t1", "One", "2026-12-12", "07:30:00")],
                "nextPageToken": "p2",
            }))
        } else {
            ToolReply::Structured(json!({"tasks": [
                task("t2", "Two", "2026-12-13", "08:00:00"),
                {"title": "no id, skipped"},
            ]}))
        }
    });
    let found = reader(&fake)
        .list(Some("L1"), Some("2026-12-13"), true)
        .unwrap();
    assert!(!found.has_more);
    assert_eq!(
        found
            .tasks
            .iter()
            .map(|t| t.id.as_str())
            .collect::<Vec<_>>(),
        ["t1", "t2"]
    );
    let sent = calls_of(&fake, "list_tasks");
    assert_eq!(sent.len(), 2);
    assert_eq!(
        sent[0],
        json!({"pageSize": 100, "filter": {
            "taskListId": "L1", "state": "ALL",
            "timeFilter": {"property": "SCHEDULED_TIME", "endDate": "2026-12-13"}}})
    );
    assert_eq!(sent[1]["pageToken"], "p2");
    assert_eq!(
        sent[1]["filter"], sent[0]["filter"],
        "the filter is repeated"
    );
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
}

#[test]
fn a_listing_that_stops_at_the_page_cap_says_there_is_more() {
    // every page names a next page, with a token that is new each time
    let mut n = 0;
    let endless = fake_answering(Fixture::Tasks, move |_, _| {
        n += 1;
        ToolReply::Structured(json!({
            "tasks": [task(&format!("t{n}"), "One", "2026-12-12", "07:30:00")],
            "nextPageToken": format!("p{n}"),
        }))
    });
    let capped = reader(&endless).list(None, None, false).unwrap();
    assert_eq!(capped.tasks.len(), MAX_PAGES);
    assert!(capped.has_more, "stopped with a next page left");
    assert_eq!(calls_of(&endless, "list_tasks").len(), MAX_PAGES);

    // the last allowed page has no next token: nothing is left
    let mut n = 0;
    let exact = fake_answering(Fixture::Tasks, move |_, _| {
        n += 1;
        let mut page = json!({"tasks": [task(&format!("t{n}"), "One", "2026-12-12", "07:30:00")]});
        if n < MAX_PAGES {
            page["nextPageToken"] = json!(format!("p{n}"));
        }
        ToolReply::Structured(page)
    });
    let whole = reader(&exact).list(None, None, false).unwrap();
    assert_eq!(whole.tasks.len(), MAX_PAGES);
    assert!(!whole.has_more);
}

#[test]
fn an_unfiltered_listing_sends_only_the_page_size() {
    let fake = fake_with(Fixture::Tasks, ToolReply::Structured(json!({})));
    assert!(reader(&fake)
        .list(None, None, false)
        .unwrap()
        .tasks
        .is_empty());
    assert_eq!(calls_of(&fake, "list_tasks"), [json!({"pageSize": 100})]);
    assert!(fake.violations().is_empty());
}

#[test]
fn one_task_is_fetched_by_id_and_a_reply_without_an_id_is_a_protocol_error() {
    let fake = fake_with(
        Fixture::Tasks,
        ToolReply::Structured(json!({"id": "t1", "title": "One", "completed": true,
            "deadlineDate": "2026-12-20", "link": "https://tasks.example/t1"})),
    );
    let one = reader(&fake).task("t1").unwrap();
    assert!(one.completed);
    assert_eq!(one.deadline_date.as_deref(), Some("2026-12-20"));
    assert_eq!(calls_of(&fake, "get_task"), [json!({"taskId": "t1"})]);
    assert!(fake.violations().is_empty());

    let broken = fake_with(Fixture::Tasks, ToolReply::Structured(json!({"title": "x"})));
    assert_eq!(reader(&broken).task("t1").unwrap_err().class(), "protocol");
    assert_eq!(reader(&broken).task("a b").unwrap_err().class(), "input");
}

#[test]
fn a_task_is_searched_for_and_then_created_with_the_dry_run_request() {
    let fake = fake_answering(Fixture::Tasks, |tool, _| match tool {
        "list_tasks" => ToolReply::Structured(json!({})),
        _ => ToolReply::Structured(task("new1", "Call the plumber", "2026-12-12", "07:30:00")),
    });
    let created = writer(&fake).create(&plumber()).unwrap();
    assert!(!created.existed);
    assert_eq!(created.task.id, "new1");
    assert_eq!(
        names(&fake),
        ["list_tasks", "create_task"],
        "the search comes first"
    );
    assert_eq!(
        calls_of(&fake, "create_task"),
        [create_task_arguments(&plumber()).unwrap()],
        "the dry run prints what is sent"
    );
    assert_eq!(
        calls_of(&fake, "list_tasks"),
        [json!({"pageSize": 100, "filter": {
            "taskListId": "~default", "state": "UNCOMPLETED",
            "timeFilter": {"property": "SCHEDULED_TIME",
                "startDate": "2026-12-12", "endDate": "2026-12-12"}}})]
    );
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
}

#[test]
fn a_zone_and_a_list_go_out_and_the_search_reads_that_list() {
    let fake = fake_answering(Fixture::Tasks, |tool, _| match tool {
        "list_tasks" => ToolReply::Structured(json!({})),
        _ => ToolReply::Structured(json!({"id": "n"})),
    });
    let mut new = plumber();
    new.time_zone = Some("Asia/Kolkata".to_owned());
    new.list = Some("L1".to_owned());
    new.notes = Some("the kitchen tap".to_owned());
    writer(&fake).create(&new).unwrap();
    let sent = &calls_of(&fake, "create_task")[0];
    assert_eq!(sent["timeZone"], "Asia/Kolkata");
    assert_eq!(sent["scheduledTime"], "13:00:00");
    assert_eq!(sent["taskListId"], "L1");
    assert_eq!(sent["description"], "the kitchen tap");
    assert_eq!(
        calls_of(&fake, "list_tasks")[0]["filter"]["taskListId"],
        "L1"
    );
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
}

#[test]
fn an_open_task_with_the_same_title_and_moment_is_returned_and_nothing_is_created() {
    let fake = fake_answering(Fixture::Tasks, |_, _| {
        let mut done = task("done", "Call the plumber", "2026-12-12", "07:30:00");
        done["completed"] = json!(true);
        ToolReply::Structured(json!({"tasks": [
            task("other-time", "Call the plumber", "2026-12-12", "07:31:00"),
            done,
            task("other-title", "Call the electrician", "2026-12-12", "07:30:00"),
            task("dup", "Call the plumber", "2026-12-12", "07:30:00"),
        ]}))
    });
    let created = writer(&fake).create(&plumber()).unwrap();
    assert!(created.existed);
    assert_eq!(created.task.id, "dup");
    assert_eq!(names(&fake), ["list_tasks"], "create_task was never called");
}

#[test]
fn a_near_miss_is_not_a_duplicate() {
    let fake = fake_answering(Fixture::Tasks, |tool, _| match tool {
        "list_tasks" => ToolReply::Structured(json!({"tasks": [
            task("a", "Call the plumber today", "2026-12-12", "07:30:00"),
            task("b", "call the plumber", "2026-12-12", "07:30:00"),
            {"id": "c", "title": "Call the plumber", "scheduledDate": "2026-12-12"},
            {"id": "d", "title": "Call the plumber", "scheduledDate": "2026-12-12",
                "scheduledTime": "14:00:00", "timeZone": "Asia/Kolkata"}]})),
        _ => ToolReply::Structured(json!({"id": "new"})),
    });
    let created = writer(&fake).create(&plumber()).unwrap();
    assert!(!created.existed);
    assert_eq!(names(&fake), ["list_tasks", "create_task"]);
}

#[test]
fn a_task_the_server_reports_in_another_zone_is_a_duplicate_when_the_instant_is_the_same() {
    let zones = iris_core::scratch::Scratch::new("iris-google-dup-zone").unwrap();
    std::fs::create_dir_all(zones.join("Asia")).unwrap();
    std::fs::write(
        zones.join("Asia/Kolkata"),
        crate::testkit::tzif(&[(0, 0)], &[19_800], "IST-5:30"),
    )
    .unwrap();
    // plumber() is 13:00+05:30 sent in UTC (07:30); the server holds it as 13:00 Kolkata
    let fake = fake_answering(Fixture::Tasks, |tool, _| match tool {
        "list_tasks" => ToolReply::Structured(json!({"tasks": [
            {"id": "d", "title": "Call the plumber", "scheduledDate": "2026-12-12",
                "scheduledTime": "13:00:00", "timeZone": "Asia/Kolkata"}]})),
        _ => ToolReply::Structured(json!({"id": "new"})),
    });
    let mut new = plumber();
    new.zoneinfo = Some(zones.path().to_path_buf());
    let found = writer(&fake).create(&new).unwrap();
    assert!(found.existed && found.task.id == "d");
    assert_eq!(names(&fake), ["list_tasks"]);
}

#[test]
fn the_duplicate_search_reads_a_bounded_number_of_pages() {
    let mut n = 0;
    let fake = fake_answering(Fixture::Tasks, move |tool, _| {
        if tool == "create_task" {
            return ToolReply::Structured(json!({"id": "new"}));
        }
        n += 1;
        ToolReply::Structured(json!({
            "tasks": [task("x", "Unrelated", "2026-12-12", "00:00:00")],
            "nextPageToken": format!("page-{n}"),
        }))
    });
    writer(&fake).create(&plumber()).unwrap();
    assert_eq!(calls_of(&fake, "list_tasks").len(), DUPLICATE_PAGES);
    assert_eq!(calls_of(&fake, "create_task").len(), 1);
    assert!(fake.violations().is_empty());
}

#[test]
fn a_task_is_ticked_and_unticked_by_id() {
    let fake = fake_answering(Fixture::Tasks, |tool, _| {
        ToolReply::Structured(json!({"id": "t1", "completed": tool == "complete_task"}))
    });
    let mut tasks = writer(&fake);
    assert!(tasks.complete("t1").unwrap().completed);
    assert!(!tasks.uncomplete("t1").unwrap().completed);
    assert_eq!(names(&fake), ["complete_task", "uncomplete_task"]);
    assert_eq!(calls_of(&fake, "complete_task"), [json!({"taskId": "t1"})]);
    assert!(fake.violations().is_empty(), "{:?}", fake.violations());
    assert_eq!(tasks.complete("a b").unwrap_err().class(), "input");
    assert_eq!(
        fake.server.count(),
        2 + 2,
        "initialize, notify, two calls and no more"
    );
}

#[test]
fn refusals_send_nothing() {
    let fake = fake_with(Fixture::Tasks, ToolReply::Structured(json!({})));
    // a read token cannot write
    let mut read = reader(&fake);
    for result in [
        read.create(&plumber()).map(|_| ()),
        read.complete("t1").map(|_| ()),
        read.uncomplete("t1").map(|_| ()),
    ] {
        assert!(matches!(result, Err(Error::Refused { .. })), "{result:?}");
    }
    // a write token cannot read
    let mut write = writer(&fake);
    assert!(matches!(write.lists(), Err(Error::Refused { .. })));
    assert!(matches!(write.task("t1"), Err(Error::Refused { .. })));
    // a bad task is refused before the search
    let mut bad = plumber();
    bad.due = "Saturday at one".to_owned();
    assert_eq!(write.create(&bad).unwrap_err().class(), "input");
    assert_eq!(fake.server.count(), 0);
}

#[test]
fn the_tools_that_edit_or_delete_tasks_are_refused_for_both_tokens() {
    let fake = fake_with(Fixture::Tasks, ToolReply::Structured(json!({})));
    for (auth, kind) in [
        (StaticAuth::read("tok"), TokenKind::Read),
        (StaticAuth::write("tok"), TokenKind::Write),
    ] {
        let mut mcp = client(&fake, auth);
        for tool in ["update_task", "delete_task", "undelete_task"] {
            assert!(!is_allowed(kind, tool), "{tool}");
            let error = mcp.call_tool(tool, json!({"taskId": "t1"})).unwrap_err();
            assert!(matches!(error, Error::Refused { .. }), "{tool}: {error}");
        }
    }
    assert_eq!(fake.server.count(), 0);
}

#[test]
fn a_token_signed_in_without_the_tasks_scopes_names_the_missing_scope() {
    let fake = fake_with(Fixture::Tasks, ToolReply::Structured(json!({})));
    // a read token from before Tasks was added
    let old_read = StaticAuth::new(TokenKind::Read, GMAIL_READONLY, "tok");
    let error = Tasks::new(client(&fake, old_read)).lists().unwrap_err();
    match &error {
        Error::ScopeMissing { tool, needs, .. } => {
            assert_eq!(tool, "list_task_lists");
            assert!(
                needs.iter().any(|s| s.ends_with("/tasks.readonly")),
                "{needs:?}"
            );
        }
        other => panic!("{other}"),
    }
    assert!(error.to_string().contains("tasks.readonly"), "{error}");
    // a write token from before Tasks was added: refused before the search, naming `tasks`
    let old_write = StaticAuth::new(TokenKind::Write, crate::scope::CALENDAR_EVENTS, "tok");
    let error = Tasks::new(client(&fake, old_write))
        .create(&plumber())
        .unwrap_err();
    match &error {
        Error::ScopeMissing { tool, needs, .. } => {
            assert_eq!(tool, "create_task");
            assert_eq!(needs.len(), 1);
            assert!(needs[0].ends_with("/auth/tasks"), "{needs:?}");
        }
        other => panic!("{other}"),
    }
    // a read token with only the Tasks scope cannot read mail, and reads tasks
    let only_tasks = StaticAuth::new(TokenKind::Read, TASKS_READONLY, "tok");
    assert!(Tasks::new(client(&fake, only_tasks)).lists().is_ok());
    assert_eq!(
        fake.server.count(),
        3,
        "initialize, notify and the one list"
    );
}
