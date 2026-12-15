//! Google Tasks through the hosted MCP server: list task lists and tasks, fetch one task,
//! create a timed task, and mark a task done or not done.
//!
//! Reads call `list_task_lists`, `list_tasks` and `get_task` with the read token. Writes call
//! `create_task`, `complete_task` and `uncomplete_task` with the write token, and `create_task`
//! first calls `list_tasks` to look for a duplicate. Nothing else is ever sent: `update_task`,
//! `delete_task` and `undelete_task` are refused by the allowlist ([`crate::mcp`]).
//!
//! # Creating a task
//!
//! [`create_task_arguments`] builds the one request that is ever sent, and `--dry-run` prints
//! exactly that. The caller gives one RFC 3339 instant with an offset, and the tool takes a date,
//! a time of day and an IANA time zone, so there are two honest mappings:
//!
//! - **No time zone given** ([`NewTask::time_zone`] is `None`): the instant is converted to UTC
//!   and sent as `scheduledDate` and `scheduledTime` with `timeZone` `UTC`. The moment is
//!   exact. The task's own zone is UTC, so the date a Tasks app shows next to a late-night time
//!   depends on how that app converts it; this was not observed against a real account. The
//!   `iris-google` command only takes this path when it finds no system zone.
//! - **A time zone given**: the date and time are sent as written in the value, with that
//!   zone. This module cannot check that the zone has the offset in the value; the command
//!   does, with [`crate::zone`], before it builds the task, and refuses a pair that differs.
//!
//! Only a scheduled date and time are sent. A deadline (date only), a recurrence and attachments
//! are never set: the tool refuses a deadline on a recurring task, and none of them is needed
//! for a reminder.
//!
//! # The duplicate check, and what it cannot do
//!
//! `create_task` has no client-chosen id, so a retry would create the task twice.
//! [`Tasks::create`] therefore first runs `list_tasks` for open tasks of the list scheduled in
//! the window of days around the new one, and returns the existing task, without creating one,
//! when it finds one with the same title and the same scheduled moment. The limits:
//!
//! - Only the first [`DUPLICATE_PAGES`] pages of the window are read.
//! - A task the server reports in another zone than the one sent is compared by instant, with
//!   the zone's offset read from the zone files ([`crate::zone`]). When that offset cannot be
//!   read, only the same date and time of day as the ones sent is a match.
//! - Two runs at the same moment can both see no task and both create one.
//! - A completed or deleted task, or one whose title was edited, is not a match.

use crate::error::Error;
use crate::fields::{each_page, items, text};
use crate::mcp::{is_allowed, Auth, McpClient};
use crate::time::{is_date, parse_rfc3339, utc_date_time, wall_clock};
use crate::zone::{offset_at, DEFAULT_ZONEINFO};
use serde_json::{json, Value};
use std::path::PathBuf;

/// The list that is meant when none is named: the user's default list.
pub const DEFAULT_LIST: &str = "~default";
/// Tasks asked for per page: the server's maximum.
pub const TASK_PAGE_SIZE: usize = 100;
/// The most pages of tasks read.
pub const MAX_PAGES: usize = 20;
/// Pages of `list_tasks` read for the duplicate check.
pub const DUPLICATE_PAGES: usize = 5;

/// A task list.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TaskList {
    /// The list id (`~default` for the default list).
    pub id: String,
    /// Its title.
    pub title: Option<String>,
}

/// The task lists of an account.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TaskLists {
    /// The lists the server returned (at most 100).
    pub lists: Vec<TaskList>,
    /// The server said there are more lists than it returned, and the tool has no page token.
    pub has_more: bool,
}

/// The tasks a listing returned.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TaskListing {
    /// The tasks read, at most [`MAX_PAGES`] pages of [`TASK_PAGE_SIZE`].
    pub tasks: Vec<Task>,
    /// The listing stopped at the page cap while the server still had a next page.
    pub has_more: bool,
}

/// A task.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Task {
    /// The task id.
    pub id: String,
    /// The title.
    pub title: Option<String>,
    /// The notes.
    pub description: Option<String>,
    /// Whether it is ticked.
    pub completed: bool,
    /// Whether it is deleted.
    pub deleted: bool,
    /// `yyyy-mm-dd`.
    pub scheduled_date: Option<String>,
    /// `hh:mm:ss`.
    pub scheduled_time: Option<String>,
    /// The IANA zone of the schedule.
    pub time_zone: Option<String>,
    /// `yyyy-mm-dd`.
    pub deadline_date: Option<String>,
    /// The list it is in.
    pub task_list_id: Option<String>,
    /// The link to the task in the Tasks web app.
    pub link: Option<String>,
    /// Whether it repeats.
    pub recurring: bool,
}

/// A task to create.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct NewTask {
    /// The title. Required.
    pub title: String,
    /// The notes.
    pub notes: Option<String>,
    /// When it is due: RFC 3339 with an offset. Required.
    pub due: String,
    /// The list; the default list when `None`.
    pub list: Option<String>,
    /// An IANA time zone for the schedule; see the module notes. UTC when `None`.
    pub time_zone: Option<String>,
    /// The directory of zone files the duplicate check reads to compare a task the server
    /// returns in another zone; [`crate::zone::DEFAULT_ZONEINFO`] when `None`.
    pub zoneinfo: Option<PathBuf>,
}

/// What [`Tasks::create`] did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Created {
    /// The task that was created, or the one that was already there.
    pub task: Task,
    /// `true` when an open task with this title and moment was found and nothing was created.
    pub existed: bool,
}

fn task_from(value: &Value) -> Option<Task> {
    let flag = |key: &str| value.get(key).and_then(Value::as_bool).unwrap_or(false);
    Some(Task {
        id: text(value, "id")?,
        title: text(value, "title"),
        description: text(value, "description"),
        completed: flag("completed"),
        deleted: flag("deleted"),
        scheduled_date: text(value, "scheduledDate"),
        scheduled_time: text(value, "scheduledTime"),
        time_zone: text(value, "timeZone"),
        deadline_date: text(value, "deadlineDate"),
        task_list_id: text(value, "taskListId"),
        link: text(value, "link"),
        recurring: value.get("recurrenceRule").is_some_and(Value::is_object),
    })
}

/// The length the server counts: UTF-16 code units, so an emoji is two.
fn units(text: &str) -> usize {
    text.encode_utf16().count()
}

fn valid_id(id: &str) -> bool {
    (1..=256).contains(&id.len()) && !id.chars().any(|c| c.is_whitespace() || c.is_control())
}

fn checked_list(list: Option<&str>) -> Result<Option<&str>, Error> {
    match list {
        Some(id) if !valid_id(id) => Err(Error::Input(
            "a task list id is 1 to 256 characters without spaces".to_owned(),
        )),
        other => Ok(other),
    }
}

fn checked_task_id(id: &str) -> Result<(), Error> {
    if valid_id(id) {
        Ok(())
    } else {
        Err(Error::Input(
            "a task id is 1 to 256 characters without spaces".to_owned(),
        ))
    }
}

/// Whether `zone` is shaped like an IANA name: `UTC`, or `Area/Place` with letters, digits and
/// `_ + -` only. No empty part, so it can never name a path outside the zone directory.
pub(crate) fn valid_zone(zone: &str) -> bool {
    let shape = zone
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '+' | '-' | '/'));
    let parts = zone.split('/').all(|part| !part.is_empty());
    shape && parts && zone.len() <= 64 && (zone == "UTC" || zone.contains('/'))
}

/// Where a new task lands: the date and time sent, the zone, the instant, and the window of days
/// the duplicate check reads.
#[derive(Debug, Clone, PartialEq, Eq)]
struct Placement {
    date: String,
    time: String,
    zone: String,
    instant: i64,
    window: (String, String),
    zoneinfo: PathBuf,
}

/// The instant of a Placement as `yyyy-mm-ddThh:mm:ssZ`, for output.
pub fn due_utc(new: &NewTask) -> Result<String, Error> {
    let (date, time) = utc_date_time(validate(new)?.instant);
    Ok(format!("{date}T{time}Z"))
}

pub(crate) fn utc_name(zone: &str) -> bool {
    matches!(zone, "UTC" | "Etc/UTC" | "Etc/Zulu" | "Zulu")
}

/// Check `new` and work out where it lands.
fn validate(new: &NewTask) -> Result<Placement, Error> {
    let bad = |what: &str| Err(Error::Input(what.to_owned()));
    let title = new.title.trim();
    if title.is_empty() || units(title) > 1024 || title.chars().any(char::is_control) {
        return bad("the title must be 1 to 1024 characters without control characters");
    }
    let due = new.due.trim();
    let (Some(instant), Some((wall_date, wall_time))) = (parse_rfc3339(due), wall_clock(due))
    else {
        return bad("the due time must be RFC 3339 with an offset, like 2026-12-05T13:00:00+05:30");
    };
    if new.notes.as_ref().is_some_and(|n| units(n) > 8192) {
        return bad("the notes are limited to 8192 characters");
    }
    checked_list(new.list.as_deref())?;
    let (utc_date, utc_time) = utc_date_time(instant);
    let (date, time, zone) = match new.time_zone.as_deref() {
        None => (utc_date.clone(), utc_time, "UTC".to_owned()),
        Some(zone) if valid_zone(zone) => (wall_date.clone(), wall_time, zone.to_owned()),
        Some(_) => {
            return bad("the time zone must be an IANA name like Asia/Kolkata (or UTC)");
        }
    };
    let window = if utc_date <= wall_date {
        (utc_date, wall_date)
    } else {
        (wall_date, utc_date)
    };
    Ok(Placement {
        date,
        time,
        zone,
        instant,
        window,
        zoneinfo: new
            .zoneinfo
            .clone()
            .unwrap_or_else(|| PathBuf::from(DEFAULT_ZONEINFO)),
    })
}

/// The arguments of the one `create_task` request for `new`, after validating it. This is what
/// `--dry-run` prints; nothing is sent.
pub fn create_task_arguments(new: &NewTask) -> Result<Value, Error> {
    let place = validate(new)?;
    let mut args = json!({
        "title": new.title.trim(),
        "scheduledDate": place.date,
        "scheduledTime": place.time,
        "timeZone": place.zone,
    });
    if let Some(notes) = &new.notes {
        args["description"] = json!(notes);
    }
    if let Some(list) = &new.list {
        args["taskListId"] = json!(list);
    }
    Ok(args)
}

/// The arguments of `list_tasks` (without a page token). `due_by` is a plain date,
/// `YYYY-MM-DD`; the tool's window ends on that day, inclusive, in the zone each task was saved
/// with (the tool ignores a time zone for scheduled times).
pub fn list_tasks_arguments(
    list: Option<&str>,
    due_by: Option<&str>,
    show_completed: bool,
) -> Result<Value, Error> {
    let mut filter = json!({});
    if let Some(list) = checked_list(list)? {
        filter["taskListId"] = json!(list);
    }
    if show_completed {
        filter["state"] = json!("ALL");
    }
    if let Some(date) = due_by {
        if !is_date(date) {
            return Err(Error::Input(
                "the due-by date must be YYYY-MM-DD, like 2026-12-05".to_owned(),
            ));
        }
        filter["timeFilter"] = json!({ "property": "SCHEDULED_TIME", "endDate": date });
    }
    let mut args = json!({ "pageSize": TASK_PAGE_SIZE });
    if filter.as_object().is_some_and(|f| !f.is_empty()) {
        args["filter"] = filter;
    }
    Ok(args)
}

/// Tasks over one MCP connection.
#[derive(Debug)]
pub struct Tasks<A> {
    mcp: McpClient<A>,
}

impl<A: Auth> Tasks<A> {
    /// Wrap a client for the Tasks endpoint.
    pub fn new(mcp: McpClient<A>) -> Tasks<A> {
        Tasks { mcp }
    }

    /// The underlying client, for `tools/list`.
    pub fn mcp_mut(&mut self) -> &mut McpClient<A> {
        &mut self.mcp
    }

    /// The task lists of the account. `list_task_lists` has no page token, so a server that has
    /// more than it returned is reported in [`TaskLists::has_more`].
    pub fn lists(&mut self) -> Result<TaskLists, Error> {
        let reply = self
            .mcp
            .call_tool("list_task_lists", json!({ "pageSize": TASK_PAGE_SIZE }))?;
        let lists = items(&reply, "taskLists")
            .iter()
            .filter_map(|l| {
                Some(TaskList {
                    id: text(l, "id")?,
                    title: text(l, "title"),
                })
            })
            .collect();
        Ok(TaskLists {
            lists,
            has_more: reply
                .get("hasMoreItems")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        })
    }

    /// Tasks of `list` (every list when `None`): the open ones, or all with `show_completed`;
    /// with `due_by` (`YYYY-MM-DD`), only those scheduled on or before that day, inclusive.
    /// [`TaskListing::has_more`] is set when the [`MAX_PAGES`] cap ended the listing.
    pub fn list(
        &mut self,
        list: Option<&str>,
        due_by: Option<&str>,
        show_completed: bool,
    ) -> Result<TaskListing, Error> {
        let args = list_tasks_arguments(list, due_by, show_completed)?;
        let mut tasks = Vec::new();
        let (mut pages, mut more) = (0, false);
        each_page(&mut self.mcp, "list_tasks", MAX_PAGES, |page| {
            if let Some(page) = page {
                pages += 1;
                more = text(page, "nextPageToken").is_some();
            }
            tasks.extend(
                page.map_or(&[][..], |p| items(p, "tasks"))
                    .iter()
                    .filter_map(task_from),
            );
            Some(args.clone())
        })?;
        Ok(TaskListing {
            tasks,
            has_more: pages >= MAX_PAGES && more,
        })
    }

    /// One task by id, completed and deleted ones included.
    pub fn task(&mut self, id: &str) -> Result<Task, Error> {
        checked_task_id(id)?;
        let reply = self.mcp.call_tool("get_task", json!({ "taskId": id }))?;
        task_from(&reply).ok_or_else(|| Error::Protocol("the task reply has no id".to_owned()))
    }

    /// Create `new`, unless an open task with the same title and moment is already in the list
    /// (see the module notes for what that check can and cannot catch). Needs the write token:
    /// with the read token the call is refused before anything is sent, and a write token
    /// signed in without the `tasks` scope is refused before the search.
    pub fn create(&mut self, new: &NewTask) -> Result<Created, Error> {
        let kind = self.mcp.auth().kind();
        if !is_allowed(kind, "create_task") {
            return Err(Error::Refused {
                tool: "create_task".to_owned(),
                kind,
            });
        }
        let place = validate(new)?;
        let args = create_task_arguments(new)?;
        self.mcp.check_scope("create_task")?;
        if let Some(task) = self.find_existing(new, &place)? {
            return Ok(Created {
                task,
                existed: true,
            });
        }
        let reply = self.mcp.call_tool("create_task", args)?;
        let task = task_from(&reply)
            .ok_or_else(|| Error::Protocol("the create_task reply has no task id".to_owned()))?;
        Ok(Created {
            task,
            existed: false,
        })
    }

    /// Tick the task `id`. Needs the write token.
    pub fn complete(&mut self, id: &str) -> Result<Task, Error> {
        self.set_done("complete_task", id)
    }

    /// Untick the task `id`. Needs the write token.
    pub fn uncomplete(&mut self, id: &str) -> Result<Task, Error> {
        self.set_done("uncomplete_task", id)
    }

    fn set_done(&mut self, tool: &str, id: &str) -> Result<Task, Error> {
        checked_task_id(id)?;
        let reply = self.mcp.call_tool(tool, json!({ "taskId": id }))?;
        task_from(&reply).ok_or_else(|| Error::Protocol(format!("the {tool} reply has no task id")))
    }

    /// An open task with exactly this title and moment from the first [`DUPLICATE_PAGES`] pages
    /// of `list_tasks` over the days around the new task.
    fn find_existing(&mut self, new: &NewTask, place: &Placement) -> Result<Option<Task>, Error> {
        let list = new.list.as_deref().unwrap_or(DEFAULT_LIST);
        let args = json!({
            "pageSize": TASK_PAGE_SIZE,
            "filter": {
                "taskListId": list,
                "state": "UNCOMPLETED",
                "timeFilter": {
                    "property": "SCHEDULED_TIME",
                    "startDate": place.window.0,
                    "endDate": place.window.1,
                },
            },
        });
        let title = new.title.trim();
        let mut same: Option<Task> = None;
        each_page(&mut self.mcp, "list_tasks", DUPLICATE_PAGES, |page| {
            if let Some(page) = page {
                same = items(page, "tasks")
                    .iter()
                    .filter_map(task_from)
                    .find(|task| is_same(task, title, place));
                if same.is_some() {
                    return None;
                }
            }
            Some(args.clone())
        })?;
        Ok(same)
    }
}

/// Whether `task` is open, has exactly this title, and is scheduled at this moment: the same
/// instant, whatever zone the server reports it in.
fn is_same(task: &Task, title: &str, place: &Placement) -> bool {
    if task.completed || task.deleted || task.title.as_deref() != Some(title) {
        return false;
    }
    let (Some(date), Some(time)) = (&task.scheduled_date, &task.scheduled_time) else {
        return false;
    };
    let time = if time.len() == 5 {
        format!("{time}:00")
    } else {
        time.clone()
    };
    let zone = task.time_zone.as_deref().unwrap_or("UTC");
    if utc_name(zone) {
        return parse_rfc3339(&format!("{date}T{time}Z")) == Some(place.instant);
    }
    if zone == place.zone {
        return *date == place.date && time == place.time;
    }
    // The server may report the task in another zone (the account's own). Compare the instant:
    // the task's wall clock less its zone's offset. When this machine cannot tell that offset,
    // the same wall clock as the one sent is the best evidence there is.
    let Some(wall) = parse_rfc3339(&format!("{date}T{time}Z")) else {
        return false;
    };
    match offset_at(&place.zoneinfo, zone, place.instant) {
        Ok(offset) => wall - offset == place.instant,
        Err(_) => *date == place.date && time == place.time,
    }
}

#[cfg(test)]
mod tests {
    use super::{
        create_task_arguments, is_same, list_tasks_arguments, task_from, valid_zone, validate,
        NewTask, Task,
    };
    use serde_json::json;

    fn new_task() -> NewTask {
        NewTask {
            title: "  Call the plumber  ".to_owned(),
            due: "2026-12-12T13:00:00+05:30".to_owned(),
            ..NewTask::default()
        }
    }

    fn task(title: &str, date: &str, time: &str, zone: Option<&str>) -> Task {
        task_from(&json!({
            "id": "t1", "title": title, "scheduledDate": date, "scheduledTime": time,
            "timeZone": zone,
        }))
        .unwrap()
    }

    #[test]
    fn a_task_without_a_zone_is_sent_as_the_utc_instant() {
        let args = create_task_arguments(&new_task()).unwrap();
        assert_eq!(
            args,
            json!({
                "title": "Call the plumber",
                "scheduledDate": "2026-12-12",
                "scheduledTime": "07:30:00",
                "timeZone": "UTC",
            })
        );
    }

    #[test]
    fn a_zone_makes_the_wall_clock_go_out_as_written() {
        let mut new = new_task();
        new.time_zone = Some("Asia/Kolkata".to_owned());
        new.notes = Some("the leak".to_owned());
        new.list = Some("list-1".to_owned());
        let args = create_task_arguments(&new).unwrap();
        assert_eq!(args["scheduledDate"], "2026-12-12");
        assert_eq!(args["scheduledTime"], "13:00:00");
        assert_eq!(args["timeZone"], "Asia/Kolkata");
        assert_eq!(args["description"], "the leak");
        assert_eq!(args["taskListId"], "list-1");
        for never in ["deadlineDate", "recurrenceRule", "attachments"] {
            assert!(args.get(never).is_none(), "{never}");
        }
    }

    #[test]
    fn the_utc_date_can_differ_from_the_written_date() {
        let mut new = new_task();
        new.due = "2026-12-12T01:00:00+05:30".to_owned();
        let args = create_task_arguments(&new).unwrap();
        assert_eq!(args["scheduledDate"], "2026-12-11");
        assert_eq!(args["scheduledTime"], "19:30:00");
        let place = validate(&new).unwrap();
        assert_eq!(
            place.window,
            ("2026-12-11".to_owned(), "2026-12-12".to_owned())
        );
    }

    #[test]
    fn a_bad_task_is_refused_before_anything_is_built() {
        let case = |edit: &dyn Fn(&mut NewTask)| {
            let mut new = new_task();
            edit(&mut new);
            create_task_arguments(&new).unwrap_err().class()
        };
        assert_eq!(case(&|t| t.title = "  ".to_owned()), "input");
        assert_eq!(case(&|t| t.title = "a\nb".to_owned()), "input");
        assert_eq!(case(&|t| t.title = "x".repeat(1025)), "input");
        assert_eq!(case(&|t| t.title = "\u{1f600}".repeat(513)), "input");
        assert_eq!(case(&|t| t.due = "2026-12-12T13:00:00".to_owned()), "input");
        assert_eq!(case(&|t| t.due = "Saturday".to_owned()), "input");
        assert_eq!(case(&|t| t.notes = Some("x".repeat(8193))), "input");
        assert_eq!(case(&|t| t.list = Some("a b".to_owned())), "input");
        assert_eq!(case(&|t| t.time_zone = Some("Kolkata".to_owned())), "input");
        assert_eq!(case(&|t| t.time_zone = Some("A/B C".to_owned())), "input");
    }

    #[test]
    fn zone_names_are_checked_by_shape() {
        for ok in [
            "UTC",
            "Asia/Kolkata",
            "America/Argentina/Buenos_Aires",
            "Etc/GMT+5",
        ] {
            assert!(valid_zone(ok), "{ok}");
        }
        for bad in ["", "IST", "Asia/Kolkata;", "Asia Kolkata"] {
            assert!(!valid_zone(bad), "{bad}");
        }
    }

    #[test]
    fn the_listing_filter_carries_only_what_was_asked() {
        assert_eq!(
            list_tasks_arguments(None, None, false).unwrap(),
            json!({"pageSize": 100})
        );
        assert_eq!(
            list_tasks_arguments(Some("L1"), Some("2026-12-12"), true).unwrap(),
            json!({"pageSize": 100, "filter": {
                "taskListId": "L1", "state": "ALL",
                "timeFilter": {"property": "SCHEDULED_TIME", "endDate": "2026-12-12"}}})
        );
        assert_eq!(
            list_tasks_arguments(None, Some("2026-12-12T23:00:00+05:30"), false)
                .unwrap_err()
                .class(),
            "input"
        );
        for bad in ["tomorrow", "2026-12-32", "2026-02-29", "2026-1-5", ""] {
            assert!(
                list_tasks_arguments(None, Some(bad), false).is_err(),
                "{bad}"
            );
        }
        assert_eq!(
            list_tasks_arguments(Some("a b"), None, false)
                .unwrap_err()
                .class(),
            "input"
        );
    }

    #[test]
    fn a_task_is_read_with_absent_fields_as_none() {
        let t = task_from(
            &json!({"id": "t9", "completed": true, "recurrenceRule": {"dailySchedule": {}}}),
        )
        .unwrap();
        assert!(t.completed && t.recurring && !t.deleted);
        assert_eq!(t.title, None);
        assert!(task_from(&json!({"title": "no id"})).is_none());
    }

    #[test]
    fn a_match_needs_title_openness_and_the_same_moment() {
        let place = validate(&new_task()).unwrap();
        let title = "Call the plumber";
        assert!(is_same(
            &task(title, "2026-12-12", "07:30:00", Some("UTC")),
            title,
            &place
        ));
        assert!(is_same(
            &task(title, "2026-12-12", "07:30", None),
            title,
            &place
        ));
        assert!(is_same(
            &task(title, "2026-12-12", "13:00:00", Some("Asia/Kolkata")),
            title,
            &{
                let mut new = new_task();
                new.time_zone = Some("Asia/Kolkata".to_owned());
                validate(&new).unwrap()
            }
        ));
        // the server reports the task in the account's zone: the same instant is a match
        let root = iris_core::scratch::Scratch::new("iris-google-is-same").unwrap();
        std::fs::create_dir_all(root.join("Asia")).unwrap();
        std::fs::write(
            root.join("Asia/Kolkata"),
            crate::testkit::tzif(&[(0, 0)], &[19_800], "IST-5:30"),
        )
        .unwrap();
        let mut utc_new = new_task();
        utc_new.zoneinfo = Some(root.path().to_path_buf());
        let utc_place = validate(&utc_new).unwrap();
        assert!(is_same(
            &task(title, "2026-12-12", "13:00:00", Some("Asia/Kolkata")),
            title,
            &utc_place
        ));
        assert!(!is_same(
            &task(title, "2026-12-12", "13:30:00", Some("Asia/Kolkata")),
            title,
            &utc_place
        ));
        // a zone with no file here: only the wall clock that was sent counts
        assert!(is_same(
            &task(title, "2026-12-12", "07:30:00", Some("Asia/Nowhere")),
            title,
            &utc_place
        ));
        assert!(!is_same(
            &task(title, "2026-12-12", "13:00:00", Some("Asia/Nowhere")),
            title,
            &utc_place
        ));
        assert!(!is_same(
            &task(title, "2026-12-12", "07:31:00", Some("UTC")),
            title,
            &place
        ));
        assert!(!is_same(
            &task("Call the plumber!", "2026-12-12", "07:30:00", None),
            title,
            &place
        ));
        let mut done = task(title, "2026-12-12", "07:30:00", None);
        done.completed = true;
        assert!(!is_same(&done, title, &place));
        let mut gone = task(title, "2026-12-12", "07:30:00", None);
        gone.deleted = true;
        assert!(!is_same(&gone, title, &place));
        let unscheduled = task_from(&json!({"id": "t", "title": title})).unwrap();
        assert!(!is_same(&unscheduled, title, &place));
    }
}
