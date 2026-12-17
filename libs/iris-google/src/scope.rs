//! The OAuth scopes this crate will hold, and the rule that keeps a token to them.
//!
//! There are two kinds of token and they never mix. A **read** token may carry the four read
//! scopes and nothing else. A **write** token may carry `calendar.events` and `tasks` and nothing
//! else; it is obtained by a separate sign-in, so the code path that reads mail, events and tasks
//! never holds a token that could create or change one. [`check_scopes`] runs on every sign-in, every load and every refresh; a
//! token that fails it is refused and never written.

use crate::error::{Error, ScopeProblem};

/// Read mail, labels and threads. Gmail's own `gmail.readonly`.
pub const GMAIL_READONLY: &str = "https://www.googleapis.com/auth/gmail.readonly";
/// Read events.
pub const CALENDAR_EVENTS_READONLY: &str =
    "https://www.googleapis.com/auth/calendar.events.readonly";
/// List the calendars of the account.
pub const CALENDAR_CALENDARLIST_READONLY: &str =
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly";
/// Create events (and read them). Held by the write token only.
pub const CALENDAR_EVENTS: &str = "https://www.googleapis.com/auth/calendar.events";

/// Read task lists and tasks.
pub const TASKS_READONLY: &str = "https://www.googleapis.com/auth/tasks.readonly";
/// Create, complete and reopen tasks (and read them). Held by the write token only.
pub const TASKS: &str = "https://www.googleapis.com/auth/tasks";

/// The scopes of a read token: the only ones it may carry.
pub const READ_SCOPES: [&str; 4] = [
    GMAIL_READONLY,
    CALENDAR_EVENTS_READONLY,
    CALENDAR_CALENDARLIST_READONLY,
    TASKS_READONLY,
];

/// The scopes of a write token: the only ones it may carry.
pub const WRITE_SCOPES: [&str; 2] = [CALENDAR_EVENTS, TASKS];

/// Which of the two tokens of an account.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TokenKind {
    /// `read.json`: Gmail, Calendar and Tasks reads.
    Read,
    /// `write.json`: creating calendar events and tasks, completing tasks.
    Write,
}

impl TokenKind {
    /// `read` or `write`, as printed.
    pub fn label(self) -> &'static str {
        match self {
            TokenKind::Read => "read",
            TokenKind::Write => "write",
        }
    }

    /// The file this token lives in, inside the account directory.
    pub fn file_name(self) -> &'static str {
        match self {
            TokenKind::Read => "read.json",
            TokenKind::Write => "write.json",
        }
    }

    /// The scopes a sign-in of this kind asks for.
    pub fn requested_scopes(self) -> &'static [&'static str] {
        match self {
            TokenKind::Read => &READ_SCOPES,
            TokenKind::Write => &WRITE_SCOPES,
        }
    }
}

/// The scopes in a space-separated `scope` string, as Google returns it.
pub fn split(granted: &str) -> Vec<&str> {
    granted.split_whitespace().collect()
}

/// Refuse a scope set that is not allowed for `kind`.
///
/// A token must hold at least one scope, and every scope must be one of the scopes of its kind
/// ([`READ_SCOPES`], [`WRITE_SCOPES`]). A token that was granted fewer than all of them is
/// accepted, and the calls it cannot make fail locally with a clear message. That covers the
/// consent screen (a user can untick one) and a token signed in before Tasks was added, which
/// keeps working for Gmail and Calendar. A scope outside the set is refused, and so is a token
/// with none.
pub fn check_scopes(kind: TokenKind, granted: &str) -> Result<(), Error> {
    let scopes = split(granted);
    let allowed = kind.requested_scopes();
    let extra: Vec<String> = scopes
        .iter()
        .filter(|s| !allowed.contains(s))
        .map(|s| (*s).to_owned())
        .collect();
    let missing: Vec<String> = if scopes.is_empty() {
        allowed.iter().map(|s| (*s).to_owned()).collect()
    } else {
        Vec::new()
    };
    if extra.is_empty() && missing.is_empty() {
        return Ok(());
    }
    Err(Error::Scope(ScopeProblem {
        kind,
        extra,
        missing,
    }))
}

/// The scopes that let a tool run: any one of them is enough.
pub fn scopes_for_tool(tool: &str) -> &'static [&'static str] {
    match tool {
        "search_threads" | "get_thread" | "get_message" | "list_labels" => &[GMAIL_READONLY],
        "list_calendars" => &[CALENDAR_CALENDARLIST_READONLY],
        "list_events" | "get_event" | "search_events" => {
            &[CALENDAR_EVENTS_READONLY, CALENDAR_EVENTS]
        }
        "create_event" => &[CALENDAR_EVENTS],
        "list_task_lists" | "list_tasks" | "get_task" => &[TASKS_READONLY, TASKS],
        "create_task" | "complete_task" | "uncomplete_task" => &[TASKS],
        _ => &[],
    }
}

/// The short name of a scope (`gmail.readonly`), for output.
pub fn short(scope: &str) -> &str {
    scope
        .strip_prefix("https://www.googleapis.com/auth/")
        .unwrap_or(scope)
}

#[cfg(test)]
mod tests {
    use super::{
        check_scopes, scopes_for_tool, short, TokenKind, CALENDAR_CALENDARLIST_READONLY,
        CALENDAR_EVENTS, CALENDAR_EVENTS_READONLY, GMAIL_READONLY, READ_SCOPES, TASKS,
        TASKS_READONLY, WRITE_SCOPES,
    };

    fn joined(scopes: &[&str]) -> String {
        scopes.join(" ")
    }

    #[test]
    fn a_read_token_may_hold_any_non_empty_subset_of_the_read_scopes() {
        assert!(check_scopes(TokenKind::Read, &joined(&READ_SCOPES)).is_ok());
        assert!(check_scopes(TokenKind::Read, GMAIL_READONLY).is_ok());
        assert!(check_scopes(TokenKind::Read, TASKS_READONLY).is_ok());
        assert!(check_scopes(TokenKind::Read, "").is_err());
    }

    #[test]
    fn a_read_token_signed_in_before_tasks_existed_is_still_accepted() {
        let old = joined(&[
            GMAIL_READONLY,
            CALENDAR_EVENTS_READONLY,
            CALENDAR_CALENDARLIST_READONLY,
        ]);
        assert!(check_scopes(TokenKind::Read, &old).is_ok());
        assert!(scopes_for_tool("list_tasks")
            .iter()
            .all(|needed| !old.contains(needed)));
    }

    #[test]
    fn a_read_token_with_one_extra_scope_is_refused() {
        for extra in [CALENDAR_EVENTS, TASKS] {
            let mut scopes = READ_SCOPES.to_vec();
            scopes.push(extra);
            assert!(check_scopes(TokenKind::Read, &joined(&scopes)).is_err());
        }
        let wider = format!("{GMAIL_READONLY} https://www.googleapis.com/auth/gmail.modify");
        assert!(check_scopes(TokenKind::Read, &wider).is_err());
        let identity = format!("{GMAIL_READONLY} openid email");
        assert!(check_scopes(TokenKind::Read, &identity).is_err());
    }

    #[test]
    fn a_write_token_may_hold_calendar_events_and_tasks_and_nothing_else() {
        assert!(check_scopes(TokenKind::Write, &joined(&WRITE_SCOPES)).is_ok());
        assert!(check_scopes(TokenKind::Write, CALENDAR_EVENTS).is_ok());
        assert!(check_scopes(TokenKind::Write, TASKS).is_ok());
        assert!(check_scopes(TokenKind::Write, "").is_err());
        assert!(check_scopes(TokenKind::Write, CALENDAR_EVENTS_READONLY).is_err());
        assert!(check_scopes(TokenKind::Write, TASKS_READONLY).is_err());
        for extra in [GMAIL_READONLY, TASKS_READONLY] {
            let wider = format!("{CALENDAR_EVENTS} {TASKS} {extra}");
            assert!(check_scopes(TokenKind::Write, &wider).is_err(), "{extra}");
        }
    }

    #[test]
    fn a_sign_in_asks_for_exactly_the_scopes_of_its_kind() {
        assert_eq!(TokenKind::Read.requested_scopes(), READ_SCOPES);
        assert_eq!(TokenKind::Write.requested_scopes(), WRITE_SCOPES);
    }

    #[test]
    fn every_tool_we_call_maps_to_a_scope_and_unknown_tools_to_none() {
        for tool in [
            "search_threads",
            "get_thread",
            "get_message",
            "list_labels",
            "list_calendars",
            "list_events",
            "get_event",
            "search_events",
            "create_event",
            "list_task_lists",
            "list_tasks",
            "get_task",
            "create_task",
            "complete_task",
            "uncomplete_task",
        ] {
            assert!(!scopes_for_tool(tool).is_empty(), "{tool}");
        }
        for tool in [
            "trash_message",
            "delete_task",
            "update_task",
            "undelete_task",
        ] {
            assert!(scopes_for_tool(tool).is_empty(), "{tool}");
        }
    }

    #[test]
    fn task_writes_need_the_write_scope_and_task_reads_take_either() {
        assert_eq!(scopes_for_tool("create_task"), [TASKS]);
        assert_eq!(scopes_for_tool("complete_task"), [TASKS]);
        assert_eq!(scopes_for_tool("uncomplete_task"), [TASKS]);
        assert!(scopes_for_tool("list_tasks").contains(&TASKS_READONLY));
        assert!(scopes_for_tool("list_tasks").contains(&TASKS));
    }

    #[test]
    fn short_names_drop_the_google_prefix() {
        assert_eq!(short(GMAIL_READONLY), "gmail.readonly");
        assert_eq!(short(TASKS), "tasks");
        assert_eq!(short("openid"), "openid");
    }
}
