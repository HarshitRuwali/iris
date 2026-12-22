//! A heads-up before each calendar event, from `iris-mail calendar upcoming` for the
//! personal account only.

use super::{inner, text, today};
use crate::config::Config;
use crate::core::{log, Notice, State};
use crate::deps::Deps;
use iris_core::text::trim;
use iris_pyjson::py::{loads, Py};
use serde_json::{json, Map, Value};

const NOT_SIGNED_IN: [&str; 5] = [
    "not authorised yet",
    "is not configured",
    "no google account is signed in",
    "invalid choice: 'calendar'",
    "calendar is not granted",
];
const KEEP_S: f64 = 86400.0;
const TITLE_MAX: usize = 80;

fn to_event(item: &Py) -> Option<Value> {
    if !matches!(item, Py::Dict(_)) || item.get("all_day").is_some_and(Py::truthy) {
        return None;
    }
    let start = item.get("start")?.as_str()?;
    let epoch = iris_host::isodate::timestamp(start)?;
    let account = item.get("account").map_or_else(String::new, Py::to_str);
    let key = format!("{account}/{}/{start}", item.get("id")?.to_str());
    let title = match item.get("title").filter(|t| t.truthy()) {
        Some(title) => {
            let cut: String = trim(title.as_str()?).chars().take(TITLE_MAX).collect();
            (!cut.is_empty()).then_some(cut)
        }
        None => None,
    };
    Some(json!({"key": key, "start": epoch, "title": title}))
}

/// ("ok", events), ("not_signed_in", []) or ("error", []) for one iris-mail run.
fn classify(code: i32, out: &str, err: &str) -> (&'static str, Vec<Value>) {
    if code != 0 {
        let said = format!("{out}\n{err}").to_lowercase();
        let unsigned = NOT_SIGNED_IN.iter().any(|mark| said.contains(mark));
        let status = if unsigned { "not_signed_in" } else { "error" };
        return (status, Vec::new());
    }
    let data = loads(out);
    match data.as_ref().and_then(|d| d.get("events")) {
        Some(Py::List(raw)) => ("ok", raw.iter().filter_map(to_event).collect()),
        Some(_) => ("ok", Vec::new()),
        None => ("error", Vec::new()),
    }
}

/// Fetch the next two hours unless the cache is fresh.
fn refresh(cfg: &Config, deps: &dyn Deps, st: &mut Map<String, Value>, now: f64) {
    let fetched = st.get("fetched").and_then(Value::as_f64).unwrap_or(0.0);
    if now - fetched < cfg.calendar_refresh_s as f64 {
        return;
    }
    let args = [
        "calendar",
        "upcoming",
        "--hours",
        "2",
        "--json",
        "--account",
        &cfg.calendar_account,
    ];
    let (code, out, err) = deps.mail(&args);
    let (status, events) = classify(code, &out, &err);
    st.insert("fetched".into(), now.into());
    st.insert("status".into(), status.into());
    if status != "error" {
        st.insert("events".into(), events.into());
    }
    if status == "ok" {
        return;
    }
    let day = today(deps);
    let logged = inner(st, "logged");
    if text(logged, status) != day {
        logged.insert(status.into(), day.into());
        log(if status == "not_signed_in" {
            "the calendar account is not signed in: no meeting heads-ups"
        } else {
            "iris-mail calendar upcoming failed: no new meeting heads-ups"
        });
    }
}

/// The sentence for an event `away` seconds from now; minutes are rounded up.
fn heads_up(title: &str, away: f64) -> String {
    let minutes = (away / 60.0).ceil() as i64;
    let unit = if minutes == 1 { "minute" } else { "minutes" };
    format!("{title} starts in {minutes} {unit}.")
}

pub(super) fn collect(cfg: &Config, deps: &dyn Deps, state: &mut State) -> Vec<Notice> {
    let st = state.section("meetings");
    let now = deps.now();
    refresh(cfg, deps, st, now);
    let events = st
        .get("events")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let announced = inner(st, "announced");
    announced.retain(|_, at| at.as_f64().is_some_and(|at| now - at <= KEEP_S));
    let mut notices = Vec::new();
    for event in events {
        let (Some(key), Some(start)) = (
            event.get("key").and_then(Value::as_str),
            event.get("start").and_then(Value::as_f64),
        ) else {
            continue;
        };
        let away = start - now;
        if away <= 0.0 || away > (cfg.meeting_lead_min as f64) * 60.0 || announced.contains_key(key)
        {
            continue;
        }
        announced.insert(key.to_owned(), now.into());
        let title = event
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("A meeting");
        let said = heads_up(title, away);
        notices.push(Notice::keyed("meeting", said, key));
    }
    notices
}

#[cfg(test)]
mod tests {
    use super::heads_up;

    #[test]
    fn minutes_are_rounded_up() {
        assert_eq!(heads_up("Sync", 1.0), "Sync starts in 1 minute.");
        assert_eq!(heads_up("Sync", 60.0), "Sync starts in 1 minute.");
        assert_eq!(heads_up("Sync", 541.0), "Sync starts in 10 minutes.");
    }
}
