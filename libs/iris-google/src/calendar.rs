//! Google Calendar through the hosted MCP server: list calendars, list and fetch events, and
//! create an event.
//!
//! Reads call `list_calendars`, `list_events` and `get_event` with the read token. Creating
//! calls `search_events` and then `create_event` with the write token, and nothing else.
//!
//! # Creating an event
//!
//! [`create_event_arguments`] builds the one request that is ever sent, and `--dry-run` prints
//! exactly that:
//!
//! - `notificationLevel` is always `NONE`. The server's default is `ALL`, which would email
//!   every attendee.
//! - `attendees` is sent only when the caller passes some. Nobody is invited otherwise.
//! - The title, start and end are required and checked here; the times must be RFC 3339 with an
//!   offset, and the end after the start.
//!
//! # The duplicate check, and what it cannot do
//!
//! The REST API let a client choose the event id, which made an insert idempotent. The hosted
//! `create_event` has no such argument, so a retry (or a second run of the same job) would create
//! the event twice. [`Calendar::create_event`] therefore first runs `search_events` for the
//! title and returns the existing event, without creating one, when it finds one with the same
//! title and the same start instant. The limits are real and the caller must know them:
//!
//! - `search_events` is a *semantic* search over the **primary calendar only**, with no time
//!   range. It may not return an exact match when many events resemble the title, and only the
//!   first [`DUPLICATE_PAGES`] pages are read. A missed match creates a duplicate.
//! - Because it only sees the primary calendar, creating on any other calendar is refused with
//!   [`Error::DuplicateCheckUnavailable`] instead of being created unchecked.
//! - Two runs at the same moment can both see no event and both create one, and a search index
//!   that has not caught up with an event created a moment ago has the same effect.
//! - An event whose title was edited, or that was deleted, is not a match.

use crate::error::Error;
use crate::fields::{each_page, items, text};
use crate::mcp::{is_allowed, Auth, McpClient};
use crate::time::parse_rfc3339;
use serde_json::{json, Value};

/// The calendar that is meant when none is named.
pub const PRIMARY: &str = "primary";
/// Events asked for per page: the server's maximum.
pub const EVENT_PAGE_SIZE: usize = 250;
/// The most pages of events or calendars read.
pub const MAX_PAGES: usize = 20;
/// Pages of `search_events` read for the duplicate check.
pub const DUPLICATE_PAGES: usize = 5;

/// A calendar in the account's list.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CalendarInfo {
    /// The calendar id (an email-like address).
    pub id: String,
    /// Its title.
    pub summary: Option<String>,
    /// Its time zone.
    pub time_zone: Option<String>,
}

/// A start or end: a date-time, or a date for an all-day event.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct EventTime {
    /// RFC 3339 date-time.
    pub date_time: Option<String>,
    /// `yyyy-mm-dd`, for an all-day event.
    pub date: Option<String>,
    /// The IANA zone the event was made in.
    pub time_zone: Option<String>,
}

/// An event.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Event {
    /// The event id.
    pub id: String,
    /// The title.
    pub summary: Option<String>,
    /// `confirmed`, `tentative` or `cancelled`.
    pub status: Option<String>,
    /// Where.
    pub location: Option<String>,
    /// When it starts.
    pub start: Option<EventTime>,
    /// When it ends.
    pub end: Option<EventTime>,
    /// The link to the event in Google Calendar.
    pub html_link: Option<String>,
}

/// An event to create.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct NewEvent {
    /// The title. Required.
    pub title: String,
    /// The start, RFC 3339 with an offset. Required.
    pub start: String,
    /// The end, RFC 3339 with an offset, after the start. Required.
    pub end: String,
    /// A description (the server accepts HTML).
    pub description: Option<String>,
    /// The calendar; `None` or `primary` is the primary calendar, the only one supported.
    pub calendar: Option<String>,
    /// Attendees' email addresses. Sent only when given; nobody is notified either way.
    pub attendees: Vec<String>,
}

/// What [`Calendar::create_event`] did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Created {
    /// The event that was created, or the one that was already there.
    pub event: Event,
    /// `true` when an event with this title and start was found and nothing was created.
    pub existed: bool,
}

fn event_time(value: Option<&Value>) -> Option<EventTime> {
    let value = value?;
    Some(EventTime {
        date_time: text(value, "dateTime"),
        date: text(value, "date"),
        time_zone: text(value, "timeZone"),
    })
}

fn event_from(value: &Value) -> Option<Event> {
    Some(Event {
        id: text(value, "id")?,
        summary: text(value, "summary"),
        status: text(value, "status"),
        location: text(value, "location"),
        start: event_time(value.get("start")),
        end: event_time(value.get("end")),
        html_link: text(value, "htmlLink"),
    })
}

fn valid_calendar_id(id: &str) -> bool {
    (1..=256).contains(&id.len())
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '@' | '#' | '+' | '-'))
}

fn valid_event_id(id: &str) -> bool {
    (1..=1024).contains(&id.len())
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
}

fn valid_email(email: &str) -> bool {
    email.len() <= 254
        && email.matches('@').count() == 1
        && !email.starts_with('@')
        && !email.ends_with('@')
        && !email.chars().any(|c| c.is_whitespace() || c.is_control())
}

fn checked_calendar(calendar: Option<&str>) -> Result<Option<&str>, Error> {
    match calendar {
        Some(id) if !valid_calendar_id(id) => Err(Error::Input(
            "a calendar id is letters, digits and _ . @ # + - (at most 256)".to_owned(),
        )),
        other => Ok(other),
    }
}

/// The start of `new` as Unix seconds, after checking everything about it.
fn validate(new: &NewEvent) -> Result<i64, Error> {
    let bad = |what: &str| Err(Error::Input(what.to_owned()));
    let title = new.title.trim();
    if title.is_empty() || title.chars().count() > 1024 || title.chars().any(char::is_control) {
        return bad("the title must be 1 to 1024 characters without control characters");
    }
    let (Some(start), Some(end)) = (
        parse_rfc3339(new.start.trim()),
        parse_rfc3339(new.end.trim()),
    ) else {
        return bad(
            "start and end must be RFC 3339 with an offset, like 2026-12-05T10:00:00+05:30",
        );
    };
    if end <= start {
        return bad("the end must be after the start");
    }
    if new
        .description
        .as_ref()
        .is_some_and(|d| d.chars().count() > 8192)
    {
        return bad("the description is limited to 8192 characters");
    }
    if new.attendees.len() > 50 || new.attendees.iter().any(|a| !valid_email(a)) {
        return bad("attendees must be at most 50 email addresses");
    }
    checked_calendar(new.calendar.as_deref())?;
    if let Some(calendar) = new.calendar.as_deref().filter(|c| *c != PRIMARY) {
        return Err(Error::DuplicateCheckUnavailable {
            calendar: calendar.to_owned(),
        });
    }
    Ok(start)
}

/// The arguments of the one `create_event` request for `new`, after validating it. This is what
/// `--dry-run` prints; nothing is sent. `notificationLevel` is always `NONE`, and `attendees`
/// appears only when the caller gave some.
pub fn create_event_arguments(new: &NewEvent) -> Result<Value, Error> {
    validate(new)?;
    let mut args = json!({
        "summary": new.title.trim(),
        "startTime": new.start.trim(),
        "endTime": new.end.trim(),
        "notificationLevel": "NONE",
    });
    if let Some(description) = &new.description {
        args["description"] = json!(description);
    }
    if !new.attendees.is_empty() {
        args["attendees"] = Value::Array(
            new.attendees
                .iter()
                .map(|e| json!({ "email": e }))
                .collect(),
        );
    }
    Ok(args)
}

/// Calendar over one MCP connection.
#[derive(Debug)]
pub struct Calendar<A> {
    mcp: McpClient<A>,
}

impl<A: Auth> Calendar<A> {
    /// Wrap a client for the Calendar endpoint.
    pub fn new(mcp: McpClient<A>) -> Calendar<A> {
        Calendar { mcp }
    }

    /// The underlying client, for `tools/list`.
    pub fn mcp_mut(&mut self) -> &mut McpClient<A> {
        &mut self.mcp
    }

    /// The calendars the account owns or has subscribed to.
    pub fn calendars(&mut self) -> Result<Vec<CalendarInfo>, Error> {
        let mut found = Vec::new();
        each_page(&mut self.mcp, "list_calendars", MAX_PAGES, |page| {
            let entries = page.map_or(&[][..], |p| items(p, "calendars"));
            found.extend(entries.iter().filter_map(|c| {
                Some(CalendarInfo {
                    id: text(c, "id")?,
                    summary: text(c, "summary"),
                    time_zone: text(c, "timeZone"),
                })
            }));
            Some(json!({}))
        })?;
        Ok(found)
    }

    /// Events of `calendar` (the primary calendar when `None`) that start between `from` and
    /// `to`, both RFC 3339, ordered by start time.
    pub fn events(
        &mut self,
        calendar: Option<&str>,
        from: &str,
        to: &str,
    ) -> Result<Vec<Event>, Error> {
        let calendar = checked_calendar(calendar)?;
        let (Some(start), Some(end)) = (parse_rfc3339(from.trim()), parse_rfc3339(to.trim()))
        else {
            return Err(Error::Input(
                "from and to must be RFC 3339 with an offset, like 2026-12-05T00:00:00+05:30"
                    .to_owned(),
            ));
        };
        if end <= start {
            return Err(Error::Input("to must be after from".to_owned()));
        }
        let mut found = Vec::new();
        each_page(&mut self.mcp, "list_events", MAX_PAGES, |page| {
            let events = page.map_or(&[][..], |p| items(p, "events"));
            found.extend(events.iter().filter_map(event_from));
            let mut args = json!({
                "startTime": from.trim(),
                "endTime": to.trim(),
                "orderBy": "startTime",
                "pageSize": EVENT_PAGE_SIZE,
            });
            if let Some(calendar) = calendar {
                args["calendarId"] = json!(calendar);
            }
            Some(args)
        })?;
        Ok(found)
    }

    /// One event by id, on `calendar` (the primary calendar when `None`).
    pub fn event(&mut self, id: &str, calendar: Option<&str>) -> Result<Event, Error> {
        if !valid_event_id(id) {
            return Err(Error::Input(
                "an event id is letters, digits, _ and - (at most 1024)".to_owned(),
            ));
        }
        let mut args = json!({ "eventId": id });
        if let Some(calendar) = checked_calendar(calendar)? {
            args["calendarId"] = json!(calendar);
        }
        let reply = self.mcp.call_tool("get_event", args)?;
        event_from(&reply).ok_or_else(|| Error::Protocol("the event reply has no id".to_owned()))
    }

    /// Create `new` on the primary calendar, unless an event with the same title and start is
    /// already there (see the module notes for what that check can and cannot catch). Needs the
    /// write token: with the read token the call is refused before anything is sent.
    pub fn create_event(&mut self, new: &NewEvent) -> Result<Created, Error> {
        let kind = self.mcp.auth().kind();
        if !is_allowed(kind, "create_event") {
            return Err(Error::Refused {
                tool: "create_event".to_owned(),
                kind,
            });
        }
        let start = validate(new)?;
        let args = create_event_arguments(new)?;
        if let Some(event) = self.find_existing(new.title.trim(), start)? {
            return Ok(Created {
                event,
                existed: true,
            });
        }
        let reply = self.mcp.call_tool("create_event", args)?;
        let event = event_from(&reply)
            .ok_or_else(|| Error::Protocol("the create_event reply has no event id".to_owned()))?;
        Ok(Created {
            event,
            existed: false,
        })
    }

    /// An event with exactly this title that starts at this instant, from the first
    /// [`DUPLICATE_PAGES`] pages of `search_events`.
    fn find_existing(&mut self, title: &str, start: i64) -> Result<Option<Event>, Error> {
        let mut same: Option<Event> = None;
        each_page(&mut self.mcp, "search_events", DUPLICATE_PAGES, |page| {
            if let Some(page) = page {
                same = items(page, "events")
                    .iter()
                    .filter_map(event_from)
                    .find(|event| is_same(event, title, start));
                if same.is_some() {
                    return None;
                }
            }
            Some(json!({ "query": title, "pageSize": 50 }))
        })?;
        Ok(same)
    }
}

/// Whether `event` has exactly this title, is not cancelled, and starts at this instant.
fn is_same(event: &Event, title: &str, start: i64) -> bool {
    let starts = event
        .start
        .as_ref()
        .and_then(|s| s.date_time.as_deref())
        .and_then(parse_rfc3339);
    event.summary.as_deref() == Some(title)
        && event.status.as_deref() != Some("cancelled")
        && starts == Some(start)
}

#[cfg(test)]
mod tests {
    use super::{create_event_arguments, valid_calendar_id, valid_email, valid_event_id, NewEvent};
    use crate::error::Error;

    fn event() -> NewEvent {
        NewEvent {
            title: "  Dentist  ".to_owned(),
            start: "2026-12-05T10:00:00+05:30".to_owned(),
            end: "2026-12-05T11:00:00+05:30".to_owned(),
            ..NewEvent::default()
        }
    }

    #[test]
    fn the_request_has_no_notifications_and_no_attendees_unless_given() {
        let args = create_event_arguments(&event()).unwrap();
        assert_eq!(args["notificationLevel"], "NONE");
        assert_eq!(args["summary"], "Dentist");
        assert_eq!(args["startTime"], "2026-12-05T10:00:00+05:30");
        assert!(args.get("attendees").is_none());
        assert!(args.get("description").is_none());
        assert!(args.get("calendarId").is_none());

        let mut with = event();
        with.description = Some("<b>Bring the card</b>".to_owned());
        with.attendees = vec!["a@example.com".to_owned()];
        let args = create_event_arguments(&with).unwrap();
        assert_eq!(args["notificationLevel"], "NONE");
        assert_eq!(args["attendees"][0]["email"], "a@example.com");
        assert_eq!(args["description"], "<b>Bring the card</b>");
    }

    #[test]
    fn a_bad_event_is_refused_before_anything_is_built() {
        let case = |edit: &dyn Fn(&mut NewEvent)| {
            let mut new = event();
            edit(&mut new);
            create_event_arguments(&new).unwrap_err()
        };
        assert_eq!(case(&|e| e.title = "  ".to_owned()).class(), "input");
        assert_eq!(case(&|e| e.title = "a\nb".to_owned()).class(), "input");
        assert_eq!(
            case(&|e| e.start = "2026-12-05T10:00:00".to_owned()).class(),
            "input"
        );
        assert_eq!(
            case(&|e| e.end = "2026-12-05T10:00:00+05:30".to_owned()).class(),
            "input"
        );
        assert_eq!(
            case(&|e| e.end = "2026-12-05T09:00:00+05:30".to_owned()).class(),
            "input"
        );
        assert_eq!(
            case(&|e| e.attendees = vec!["nobody".to_owned()]).class(),
            "input"
        );
        assert_eq!(
            case(&|e| e.calendar = Some("bad id".to_owned())).class(),
            "input"
        );
        assert_eq!(
            case(&|e| e.description = Some("x".repeat(9000))).class(),
            "input"
        );
    }

    #[test]
    fn only_the_primary_calendar_can_be_created_on() {
        let mut new = event();
        new.calendar = Some("primary".to_owned());
        assert!(create_event_arguments(&new).is_ok());
        new.calendar = Some("work@group.calendar.google.com".to_owned());
        assert!(matches!(
            create_event_arguments(&new),
            Err(Error::DuplicateCheckUnavailable { .. })
        ));
    }

    #[test]
    fn ids_and_addresses_are_checked() {
        assert!(valid_calendar_id("primary"));
        assert!(valid_calendar_id("a.b+c@group.calendar.google.com"));
        assert!(!valid_calendar_id("a b"));
        assert!(!valid_calendar_id(""));
        assert!(valid_event_id("abc_20261205T100000Z"));
        assert!(!valid_event_id("a/b"));
        assert!(valid_email("a@example.com"));
        assert!(!valid_email("a@@b"));
        assert!(!valid_email("a b@c"));
    }
}
