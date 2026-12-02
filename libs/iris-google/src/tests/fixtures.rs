//! The recorded `tools/list` answers of the real servers (2026-12-02, see
//! `libs/iris-google/tests/fixtures/README.md`) against the allowlists: every tool we call is in
//! them with a schema, and every other tool they list, writes and reads alike, is refused.

use crate::mcp::{is_allowed, READ_TOOLS, WRITE_TOOLS};
use crate::scope::TokenKind;
use crate::testkit::{CALENDAR_TOOLS, GMAIL_TOOLS};
use serde_json::Value;

fn tools(source: &str) -> Vec<Value> {
    let recorded: Value = serde_json::from_str(source).unwrap();
    recorded["result"]["tools"].as_array().unwrap().clone()
}

fn all_tools() -> Vec<Value> {
    let mut all = tools(GMAIL_TOOLS);
    all.extend(tools(CALENDAR_TOOLS));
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
fn the_read_tools_are_recorded_as_read_only_and_the_write_tool_is_not() {
    let all = all_tools();
    for tool in READ_TOOLS {
        let found = all.iter().find(|t| name(t) == tool).unwrap();
        assert_eq!(found["annotations"]["readOnlyHint"], true, "{tool}");
    }
    let create = all.iter().find(|t| name(t) == "create_event").unwrap();
    assert_eq!(create["annotations"]["readOnlyHint"], false);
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
    // 25 + 9 listed, 4 + 4 + create_event allowed (search_events is in both lists)
    assert_eq!(refused, 34 - 9, "{refused}");
}

#[test]
fn no_tool_that_writes_is_on_the_read_list_and_only_create_event_is_on_the_write_list() {
    let all = all_tools();
    for tool in &all {
        let writes = tool["annotations"]["readOnlyHint"] != true;
        if writes && name(tool) != "create_event" {
            assert!(!READ_TOOLS.contains(&name(tool)), "{}", name(tool));
            assert!(!WRITE_TOOLS.contains(&name(tool)), "{}", name(tool));
        }
    }
    assert_eq!(
        WRITE_TOOLS
            .iter()
            .filter(|t| **t != "search_events")
            .count(),
        1
    );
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
