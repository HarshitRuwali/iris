//! The recorded `tools/list` answers of the real servers (2026-12-02, see
//! `libs/iris-google/tests/fixtures/README.md`) against the allowlists: every tool we call is in
//! them with a schema, and every other tool they list, writes and reads alike, is refused.

use crate::mcp::{is_allowed, READ_TOOLS, WRITE_TOOLS};
use crate::scope::TokenKind;
use crate::testkit::{CALENDAR_TOOLS, GMAIL_TOOLS, TASKS_TOOLS};
use serde_json::{json, Value};

fn tools(source: &str) -> Vec<Value> {
    let recorded: Value = serde_json::from_str(source).unwrap();
    recorded["result"]["tools"].as_array().unwrap().clone()
}

fn all_tools() -> Vec<Value> {
    let mut all = tools(GMAIL_TOOLS);
    all.extend(tools(CALENDAR_TOOLS));
    all.extend(tools(TASKS_TOOLS));
    all
}

fn name(tool: &Value) -> &str {
    tool["name"].as_str().unwrap()
}

#[test]
fn the_recordings_are_what_the_real_servers_listed() {
    let gmail = tools(GMAIL_TOOLS);
    let calendar = tools(CALENDAR_TOOLS);
    assert_eq!(gmail.len(), 25, "Gmail /mcp/v1self lists 25 tools");
    assert_eq!(calendar.len(), 9, "Calendar /mcp/v1 lists 9 tools");
    let tasks = tools(TASKS_TOOLS);
    assert_eq!(tasks.len(), 8, "Tasks /mcp/v1self lists 8 tools");
    let task_names: Vec<&str> = tasks.iter().map(name).collect();
    for listed in ["update_task", "undelete_task"] {
        assert!(
            task_names.contains(&listed),
            "{listed} is listed, so the allowlist has something to refuse"
        );
    }
    assert!(
        !task_names.contains(&"delete_task"),
        "delete_task is only on /mcp/v1, not on /mcp/v1self"
    );
    let calendar_names: Vec<&str> = calendar.iter().map(name).collect();
    assert!(
        calendar_names.contains(&"delete_event"),
        "the brief did not mention delete_event, the server lists it"
    );
    let gmail_names: Vec<&str> = gmail.iter().map(name).collect();
    for sending in ["send_message", "reply", "forward"] {
        assert!(
            !gmail_names.contains(&sending),
            "{sending} is not on /mcp/v1self"
        );
    }
    for write in [
        "trash_message",
        "create_filter",
        "create_draft",
        "label_message",
    ] {
        assert!(
            gmail_names.contains(&write),
            "{write} is listed, so the allowlist has something to refuse"
        );
    }
}

#[test]
fn every_tool_we_may_call_is_recorded_with_its_input_and_output_schema() {
    let all = all_tools();
    for tool in READ_TOOLS.iter().chain(WRITE_TOOLS.iter()) {
        let found = all.iter().find(|t| name(t) == *tool);
        let Some(found) = found else {
            panic!("{tool} is not in the recorded lists");
        };
        assert!(
            found["inputSchema"]["properties"].is_object(),
            "{tool} has no input schema"
        );
        assert!(
            found["outputSchema"].is_object(),
            "{tool} has no output schema"
        );
    }
}

#[test]
fn the_read_tools_are_recorded_as_read_only_and_the_write_tools_are_not() {
    let all = all_tools();
    for tool in READ_TOOLS {
        let found = all.iter().find(|t| name(t) == tool).unwrap();
        assert_eq!(found["annotations"]["readOnlyHint"], true, "{tool}");
    }
    for tool in [
        "create_event",
        "create_task",
        "complete_task",
        "uncomplete_task",
    ] {
        let found = all.iter().find(|t| name(t) == tool).unwrap();
        assert_eq!(found["annotations"]["readOnlyHint"], false, "{tool}");
    }
}

#[test]
fn every_other_listed_tool_is_refused_for_both_kinds_of_token() {
    let mut refused = 0;
    for tool in all_tools() {
        let tool = name(&tool);
        if READ_TOOLS.contains(&tool) || WRITE_TOOLS.contains(&tool) {
            continue;
        }
        assert!(
            !is_allowed(TokenKind::Read, tool),
            "{tool} must be refused for a read token"
        );
        assert!(
            !is_allowed(TokenKind::Write, tool),
            "{tool} must be refused for a write token"
        );
        refused += 1;
    }
    // 25 + 9 + 8 listed; of those the allowlists take 9 Gmail and Calendar tools (search_events
    // is in both lists) and the 6 Tasks tools the wrappers call
    assert_eq!(refused, 42 - 9 - 6, "{refused}");
}

#[test]
fn no_tool_that_writes_is_on_the_read_list_and_only_four_are_on_the_write_list() {
    let all = all_tools();
    let writes_we_do = [
        "create_event",
        "create_task",
        "complete_task",
        "uncomplete_task",
    ];
    for tool in &all {
        let writes = tool["annotations"]["readOnlyHint"] != true;
        if writes && !writes_we_do.contains(&name(tool)) {
            assert!(!READ_TOOLS.contains(&name(tool)), "{}", name(tool));
            assert!(!WRITE_TOOLS.contains(&name(tool)), "{}", name(tool));
        }
    }
    // the read tools that a write token may also call, to check for a duplicate
    let searches = ["search_events", "list_tasks"];
    let writes_listed: Vec<&str> = WRITE_TOOLS
        .iter()
        .copied()
        .filter(|t| !searches.contains(t))
        .collect();
    assert_eq!(writes_listed, writes_we_do);
    for search in searches {
        assert!(READ_TOOLS.contains(&search), "{search}");
    }
}

#[test]
fn create_task_has_the_arguments_the_wrapper_sends_and_nothing_is_required() {
    let all = all_tools();
    let create = all.iter().find(|t| name(t) == "create_task").unwrap();
    let properties = create["inputSchema"]["properties"].as_object().unwrap();
    for sent in [
        "title",
        "description",
        "scheduledDate",
        "scheduledTime",
        "timeZone",
        "taskListId",
    ] {
        assert!(properties.contains_key(sent), "{sent}");
    }
    assert!(create["inputSchema"].get("required").is_none());
    let list = all.iter().find(|t| name(t) == "list_tasks").unwrap();
    let filter = &list["inputSchema"]["$defs"]["TaskFilter"]["properties"];
    for sent in ["taskListId", "state", "timeFilter"] {
        assert!(filter.get(sent).is_some(), "{sent}");
    }
    let window = &list["inputSchema"]["$defs"]["TimeFilter"]["properties"];
    for sent in ["property", "startDate", "endDate"] {
        assert!(window.get(sent).is_some(), "{sent}");
    }
    for tool in ["get_task", "complete_task", "uncomplete_task"] {
        let found = all.iter().find(|t| name(t) == tool).unwrap();
        assert_eq!(
            found["inputSchema"]["required"],
            json!(["taskId"]),
            "{tool}"
        );
    }
}

#[test]
fn create_event_has_the_arguments_the_wrapper_sends_and_a_none_notification_level() {
    let all = all_tools();
    let create = all.iter().find(|t| name(t) == "create_event").unwrap();
    let properties = create["inputSchema"]["properties"].as_object().unwrap();
    for sent in [
        "summary",
        "startTime",
        "endTime",
        "description",
        "attendees",
        "notificationLevel",
    ] {
        assert!(properties.contains_key(sent), "{sent}");
    }
    let levels: Vec<&str> = properties["notificationLevel"]["enum"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(
        levels.contains(&"NONE") && levels.contains(&"ALL"),
        "{levels:?}"
    );
    let required: Vec<&str> = create["inputSchema"]["required"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert_eq!(required, ["summary", "startTime", "endTime"]);
}
