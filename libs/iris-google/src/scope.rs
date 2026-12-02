//! The OAuth scopes this crate will hold, and the rule that keeps a token to them.
//!
//! There are two kinds of token and they never mix. A **read** token may carry the three read
//! scopes and nothing else. A **write** token carries exactly `calendar.events` and is obtained
//! by a separate sign-in, so the code path that reads mail and events never holds a token that
//! could create one. [`check_scopes`] runs on every sign-in, every load and every refresh; a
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

/// The scopes of a read token: the only ones it may carry.
pub const READ_SCOPES: [&str; 3] = [
    GMAIL_READONLY,
    CALENDAR_EVENTS_READONLY,
    CALENDAR_CALENDARLIST_READONLY,
];

/// The scope of a write token: the only one it may carry.
pub const WRITE_SCOPES: [&str; 1] = [CALENDAR_EVENTS];

/// Which of the two tokens of an account.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TokenKind {
    /// `read.json`: Gmail and Calendar reads.
    Read,
    /// `write.json`: creating calendar events.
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
/// A read token must hold at least one scope, and every scope must be one of [`READ_SCOPES`]; a
/// token that was granted fewer than all three (the consent screen lets a user untick one) is
/// accepted, and the calls it cannot make fail locally with a clear message. A write token must
/// hold exactly [`CALENDAR_EVENTS`]: extra scopes and a missing one are both refused.
pub fn check_scopes(kind: TokenKind, granted: &str) -> Result<(), Error> {
    let scopes = split(granted);
    let allowed = kind.requested_scopes();
    let extra: Vec<String> = scopes
        .iter()
        .filter(|s| !allowed.contains(s))
        .map(|s| (*s).to_owned())
        .collect();
    let missing: Vec<String> = match kind {
        TokenKind::Read if scopes.is_empty() => allowed.iter().map(|s| (*s).to_owned()).collect(),
        TokenKind::Read => Vec::new(),
        TokenKind::Write => allowed
            .iter()
            .filter(|s| !scopes.contains(s))
            .map(|s| (*s).to_owned())
            .collect(),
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
        check_scopes, scopes_for_tool, short, TokenKind, CALENDAR_EVENTS, CALENDAR_EVENTS_READONLY,
        GMAIL_READONLY, READ_SCOPES,
    };

    fn joined(scopes: &[&str]) -> String {
        scopes.join(" ")
    }

    #[test]
    fn a_read_token_may_hold_any_non_empty_subset_of_the_read_scopes() {
        assert!(check_scopes(TokenKind::Read, &joined(&READ_SCOPES)).is_ok());
        assert!(check_scopes(TokenKind::Read, GMAIL_READONLY).is_ok());
        assert!(check_scopes(TokenKind::Read, "").is_err());
    }

    #[test]
    fn a_read_token_with_one_extra_scope_is_refused() {
        let mut scopes = READ_SCOPES.to_vec();
        scopes.push(CALENDAR_EVENTS);
        assert!(check_scopes(TokenKind::Read, &joined(&scopes)).is_err());
        let wider = format!("{GMAIL_READONLY} https://www.googleapis.com/auth/gmail.modify");
        assert!(check_scopes(TokenKind::Read, &wider).is_err());
        let identity = format!("{GMAIL_READONLY} openid email");
        assert!(check_scopes(TokenKind::Read, &identity).is_err());
    }

    #[test]
    fn a_write_token_must_hold_exactly_calendar_events() {
        assert!(check_scopes(TokenKind::Write, CALENDAR_EVENTS).is_ok());
        assert!(check_scopes(TokenKind::Write, "").is_err());
        assert!(check_scopes(TokenKind::Write, CALENDAR_EVENTS_READONLY).is_err());
        let both = format!("{CALENDAR_EVENTS} {GMAIL_READONLY}");
        assert!(check_scopes(TokenKind::Write, &both).is_err());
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
        ] {
            assert!(!scopes_for_tool(tool).is_empty(), "{tool}");
        }
        assert!(scopes_for_tool("trash_message").is_empty());
    }

    #[test]
    fn short_names_drop_the_google_prefix() {
        assert_eq!(short(GMAIL_READONLY), "gmail.readonly");
        assert_eq!(short("openid"), "openid");
    }
}
