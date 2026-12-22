//! A T3 thread that was running has finished, failed or needs an answer. Matrix only; a
//! thread of a work environment or with a work term is a work notice.

use super::{inner, text, today};
use crate::config::Config;
use crate::core::{Notice, State};
use crate::deps::Deps;
use iris_core::text::norm_words;
use iris_core::text::trim;
use iris_host::work::Terms;
use iris_pyjson::py::Py;
use serde_json::{json, Map, Value};

const KEEP_DAYS: usize = 8;

fn words_of(state: &str) -> Option<&'static str> {
    match state {
        "done" => Some("finished"),
        "error" => Some("failed"),
        "waiting" => Some("needs an answer"),
        _ => None,
    }
}

/// The value under `key` as text when Python would call it true.
fn said(value: &Py, key: &str) -> Option<String> {
    value.get(key).filter(|v| v.truthy()).map(Py::to_str)
}

fn list<'a>(value: &'a Py, key: &str) -> &'a [Py] {
    match value.get(key) {
        Some(Py::List(items)) => items,
        _ => &[],
    }
}

/// (key, info) of every thread in the digest, in its order; a repeated key keeps its place.
fn snapshot(digest: &Py, terms: &Terms) -> Vec<(String, Value)> {
    let mut found: Vec<(String, Value)> = Vec::new();
    for env in list(digest, "environments") {
        let label = said(env, "label").unwrap_or_else(|| "environment".into());
        for project in list(env, "projects") {
            let title = said(project, "title").unwrap_or_default();
            let shown = if title.is_empty() || norm_words(&title) == "no project" {
                &label
            } else {
                &title
            };
            for thread in list(project, "threads") {
                let Some(id) = said(thread, "id") else {
                    continue;
                };
                let name = said(thread, "title");
                let work = env.get("work").is_some_and(Py::truthy)
                    || [Some(&title), name.as_ref()]
                        .into_iter()
                        .flatten()
                        .any(|t| !t.is_empty() && terms.matches(t));
                let info = json!({
                    "state": thread.get("state").map(Py::to_str),
                    "title": trim(name.as_deref().unwrap_or("a thread")),
                    "project": shown,
                    "updated": said(thread, "updated_at").unwrap_or_default(),
                    "work": work,
                });
                let key = format!("{label}/{id}");
                match found.iter_mut().find(|(k, _)| *k == key) {
                    Some(slot) => slot.1 = info,
                    None => found.push((key, info)),
                }
            }
        }
    }
    found
}

/// Today's count of finished and failed threads for the wrap. Work threads are not counted.
fn count_finished(st: &mut Map<String, Value>, day: &str, state: &str, work: bool) {
    if work || (state != "done" && state != "error") {
        return;
    }
    let days = inner(st, "finished");
    let entry = days
        .entry(day)
        .or_insert_with(|| json!({"done": 0, "error": 0}));
    let count = entry.get(state).and_then(Value::as_i64).unwrap_or(0);
    entry[state] = (count + 1).into();
    let extra = days.len().saturating_sub(KEEP_DAYS);
    let old: Vec<String> = days.keys().take(extra).cloned().collect();
    for day in old {
        days.remove(&day);
    }
}

pub(super) fn collect(_cfg: &Config, deps: &dyn Deps, state: &mut State) -> Vec<Notice> {
    let Some(digest) = deps.digest() else {
        return Vec::new();
    };
    let day = today(deps);
    let st = state.section("t3");
    let now = snapshot(&Py::from(&digest), &deps.work_terms());
    // The threads already watched come first, in the order of the file, then the new ones.
    let mut order: Vec<String> = inner(st, "running").keys().cloned().collect();
    for (key, info) in &now {
        if info["state"] == "running" {
            if !order.contains(key) {
                order.push(key.clone());
            }
            inner(st, "running").insert(key.clone(), info.clone());
        }
    }
    inner(st, "notified");
    let mut notices = Vec::new();
    for key in order {
        let Some((_, info)) = now.iter().find(|(k, _)| *k == key) else {
            inner(st, "running").remove(&key); // left the digest window: not news
            continue;
        };
        let Some(fields) = info.as_object() else {
            continue;
        };
        let (status, updated) = (text(fields, "state"), text(fields, "updated"));
        let work = info["work"] == true;
        if let Some(words) = words_of(status) {
            let notified = inner(st, "notified");
            if notified.get(&key).and_then(Value::as_str) != Some(updated) {
                notified.insert(key.clone(), updated.into());
                count_finished(st, &day, status, work);
                let said = format!(
                    "{}: {} {words}",
                    text(fields, "project"),
                    text(fields, "title")
                );
                let mut notice = Notice::keyed("t3", said, &key);
                notice.work = work;
                notices.push(notice);
            }
        }
        if status != "running" {
            inner(st, "running").remove(&key);
        }
    }
    inner(st, "notified").retain(|k, _| now.iter().any(|(n, _)| n == k));
    notices
}
